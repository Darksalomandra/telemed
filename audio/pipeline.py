"""Буферы STT и очищенный протокол. Все изменения очереди делает один event loop."""

import asyncio
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Protocol

from common.auth import ROLES

PCM_BYTES_PER_SECOND = 32000
MIN_FRAME_BYTES = 640
MAX_FRAME_BYTES = 3200
MAX_ENTRIES = 1000
MAX_ENTRY_CHARS = 4096


class Engine(Protocol):
    def load(self) -> None: ...

    def transcribe(self, pcm: bytes) -> str: ...


def wall_ms() -> int:
    return time.time_ns() // 1_000_000


def deadline_at(timestamp_ms: int) -> float:
    return time.monotonic() + (timestamp_ms - wall_ms()) / 1000


@dataclass
class Buffer:
    pcm: bytearray = field(default_factory=bytearray, repr=False)
    timestamp_ms: int = 0


@dataclass(frozen=True)
class Segment:
    role: str
    timestamp_ms: int
    pcm: bytes = field(repr=False)
    queued_at: float = field(default_factory=time.monotonic)


@dataclass
class Room:
    room_id: str
    created_at_ms: int
    active_deadline: float
    expiry_deadline: float
    buffers: dict[str, Buffer] = field(default_factory=lambda: {role: Buffer() for role in ROLES})
    status: str = "live"
    cutoff: float | None = None
    blocked: bool = False
    inflight: int = 0
    queued: int = 0
    max_queue_depth: int = 0
    max_queue_wait_ms: int = 0
    dropped: int = 0
    failed: int = 0
    entries: list[dict] = field(default_factory=list, repr=False)

    @property
    def accepting(self) -> bool:
        return not self.blocked and self.status == "live" and time.monotonic() < self.active_deadline

    def snapshot(self) -> dict:
        return {
            "room_id": self.room_id,
            "status": self.status,
            "entries": sorted(self.entries, key=lambda entry: (entry["timestamp_ms"], entry["role"])),
            "dropped_segments": self.dropped,
            "failed_segments": self.failed,
            "queued_segments": self.queued,
            "max_queue_depth": self.max_queue_depth,
            "max_queue_wait_ms": self.max_queue_wait_ms,
        }


@dataclass(frozen=True)
class Limits:
    rooms: int
    queue: int
    per_room: int
    segment_seconds: int
    finalize_seconds: int


class Pipeline:
    def __init__(self, engine_factory: Callable[[], Engine], limits: Limits):
        self.engine_factory = engine_factory
        self.limits = limits
        self.segment_size = limits.segment_seconds * PCM_BYTES_PER_SECOND
        self.rooms: dict[str, Room] = {}
        self.pending: OrderedDict[str, deque[Segment]] = OrderedDict()
        self.pending_count = 0
        self.available = asyncio.Event()
        self.ready = False
        self.load_failed = False
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stt")
        self.tasks: list[asyncio.Task] = []

    def start(self) -> None:
        self.tasks = [asyncio.create_task(self.run()), asyncio.create_task(self.sweep())]

    async def close(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.executor.shutdown(wait=False, cancel_futures=True)

    def sync_room(self, snapshot: dict, *, materialize: bool = True) -> Room | None:
        key = snapshot["room_id"]
        # Сокращающийся срок удержания результата нельзя продлить устаревшим ответом.
        active = deadline_at(snapshot["active_until_ms"])
        expiry = deadline_at(snapshot["expires_at_ms"])
        room = self.rooms.get(key)
        if room is None:
            if not materialize:
                return None
            self.prune()
            if len(self.rooms) >= self.limits.rooms:
                return None
            room = Room(key, snapshot["created_at_ms"], active, expiry)
            self.rooms[key] = room
        else:
            room.active_deadline = min(room.active_deadline, active)
            room.expiry_deadline = min(room.expiry_deadline, expiry)
        if snapshot["state"] != "active":
            ended = snapshot["ended_at_ms"]
            if ended is None:
                ended = snapshot["active_until_ms"]
            self.finalize(room, deadline_at(ended + 1000 * self.limits.finalize_seconds))
        return room

    def push(self, room: Room, role: str, message: bytes) -> None:
        if not room.accepting:
            return
        buffer = room.buffers[role]
        stamp = max(0, wall_ms() - room.created_at_ms)
        if not buffer.pcm:
            buffer.timestamp_ms = stamp
        remaining = self.segment_size - len(buffer.pcm)
        buffer.pcm.extend(message[:remaining])
        if len(buffer.pcm) == self.segment_size:
            self.flush(room, role)
            if extra := message[remaining:]:
                buffer.timestamp_ms = stamp + remaining * 1000 // PCM_BYTES_PER_SECOND
                buffer.pcm.extend(extra)

    def flush(self, room: Room, role: str) -> None:
        buffer = room.buffers[role]
        if not buffer.pcm:
            return
        queue = self.pending.get(room.room_id)
        if self.load_failed:
            room.failed += 1
        elif self.pending_count >= self.limits.queue or room.queued + room.inflight >= self.limits.per_room:
            room.dropped += 1
        else:
            if queue is None:
                queue = deque()
                self.pending[room.room_id] = queue
            queue.append(Segment(role, buffer.timestamp_ms, bytes(buffer.pcm)))
            self.pending_count += 1
            room.queued += 1
            room.max_queue_depth = max(room.max_queue_depth, room.queued)
            self.available.set()
        buffer.pcm.clear()

    def finalize(self, room: Room, cutoff: float) -> None:
        if room.status != "live":
            return
        room.blocked = True
        room.status = "processing"
        room.cutoff = min(cutoff, room.expiry_deadline)
        for role in ROLES:
            self.flush(room, role)
        self.finish(room)

    def discard_queue(self, room: Room) -> None:
        if queue := self.pending.pop(room.room_id, None):
            count = len(queue)
            self.pending_count -= count
            room.queued -= count
            room.dropped += count

    def finish(self, room: Room) -> None:
        if room.status != "processing":
            return
        outstanding = room.inflight or room.room_id in self.pending
        if outstanding and room.cutoff is not None and time.monotonic() < room.cutoff:
            return
        if outstanding:
            self.discard_queue(room)
            room.dropped += room.inflight
        room.status = "incomplete" if room.dropped or room.failed else "complete"

    def prune(self) -> None:
        now = time.monotonic()
        for room in tuple(self.rooms.values()):
            if now >= room.expiry_deadline:
                room.blocked = True
                self.discard_queue(room)
                del self.rooms[room.room_id]
                continue
            if now >= room.active_deadline and not room.blocked:
                self.finalize(room, room.active_deadline + self.limits.finalize_seconds)
            self.finish(room)

    async def sweep(self) -> None:
        while True:
            self.prune()
            await asyncio.sleep(0.1)

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            engine = await loop.run_in_executor(self.executor, self.load_engine)
        except Exception:
            self.load_failed = True
            return
        self.ready = True
        last_room = None
        while True:
            if not self.pending:
                self.available.clear()
                await self.available.wait()
                continue
            if len(self.pending) > 1 and next(iter(self.pending)) == last_room:
                self.pending.move_to_end(last_room)
            room_id, queue = self.pending.popitem(last=False)
            last_room = room_id
            segment = queue.popleft()
            self.pending_count -= 1
            if queue:
                self.pending[room_id] = queue
            room = self.rooms[room_id]
            room.queued -= 1
            wait_ms = round((time.monotonic() - segment.queued_at) * 1000)
            room.max_queue_wait_ms = max(room.max_queue_wait_ms, wait_ms)
            room.inflight += 1
            try:
                output = await loop.run_in_executor(self.executor, engine.transcribe, segment.pcm)
                self.save(room, segment, output)
            except Exception:
                if room.status in ("live", "processing") and self.rooms.get(room_id) is room:
                    room.failed += 1
            finally:
                room.inflight -= 1
                self.finish(room)
            del segment

    def load_engine(self) -> Engine:
        engine = self.engine_factory()
        engine.load()
        return engine

    def save(self, room: Room, segment: Segment, output: str) -> None:
        # Инференс может завершиться уже после дедлайна или очистки комнаты.
        self.finish(room)
        if self.rooms.get(room.room_id) is not room or room.status not in ("live", "processing"):
            return
        text = " ".join(output.split())
        if not text:
            return
        if len(text) > MAX_ENTRY_CHARS or len(room.entries) >= MAX_ENTRIES:
            room.failed += 1
            return
        room.entries.append({"role": segment.role, "timestamp_ms": segment.timestamp_ms, "text": text})
