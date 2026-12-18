"""Видеопоток для двух авторизованных ролей комнаты."""

from __future__ import annotations

import asyncio
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field

import httpx
from fastapi import FastAPI, WebSocket, WebSocketDisconnect

from common.auth import verify_token
from common.config import integer, secret
from video.frames import MAX_JPEG_BYTES, MAX_JPEG_HEIGHT, MAX_JPEG_WIDTH, FaceDetector, jpeg_dimensions


@dataclass(frozen=True)
class Close:
    code: int
    message: dict


INVALID_TOKEN = Close(1008, {"type": "error", "code": "invalid_token"})
ROOM_CLOSED = Close(1008, {"type": "error", "code": "room_closed"})
ROLE_BUSY = Close(1008, {"type": "error", "code": "role_busy"})
BAD_FRAME = Close(1008, {"type": "error", "code": "bad_frame"})
FRAME_TOO_LARGE = Close(1009, BAD_FRAME.message)
ERROR = Close(1011, {"type": "error", "code": "internal_error"})
OVERLOADED = Close(1013, ERROR.message)
ENDED = Close(1000, {"type": "ended"})


@dataclass
class Session:
    websocket: WebSocket
    room_id: str
    role: str
    active_until_ms: int
    ready: bool = False
    pending: Frame | None = None
    available: asyncio.Event = field(default_factory=asyncio.Event)
    outgoing: asyncio.Queue[OutgoingFrame] = field(default_factory=lambda: asyncio.Queue(maxsize=1))

    @property
    def key(self) -> tuple[str, str]:
        return self.room_id, self.role

    @property
    def expired(self) -> bool:
        return time.time_ns() // 1_000_000 >= self.active_until_ms


@dataclass(frozen=True)
class Frame:
    data: bytes
    width: int
    height: int
    received: float
    target: Session


@dataclass(frozen=True)
class OutgoingFrame:
    jpeg: bytes
    faces: int | None
    received: float
    sender: Session


@dataclass
class Runtime:
    client: httpx.AsyncClient
    secret: str
    detector: FaceDetector
    executor: ThreadPoolExecutor
    slots: asyncio.Semaphore
    capacity: int
    width: int
    height: int
    frame_interval: float
    max_age: float
    open_connections: int = 0
    sessions: dict[tuple[str, str], Session] = field(default_factory=dict)

    def is_active(self, session: Session) -> bool:
        return session.ready and self.sessions.get(session.key) is session and not session.expired

    async def room(self, room_id: str, headers: dict[str, str]) -> httpx.Response:
        async with asyncio.timeout(0.65):
            return await self.client.get(f"/internal/rooms/{room_id}", headers=headers)


@asynccontextmanager
async def lifespan(app: FastAPI):
    configured_secret = secret()
    workers = integer("VIDEO_WORKERS", 2, 1, 4)
    detector = FaceDetector()
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="video") as executor:
        async with httpx.AsyncClient(
            base_url=os.getenv("ORCHESTRATOR_URL", "http://orchestrator:8000"),
            timeout=0.6,
            trust_env=False,
        ) as client:
            app.state.runtime = Runtime(
                client,
                configured_secret,
                detector,
                executor,
                asyncio.Semaphore(workers),
                integer("VIDEO_MAX_CONNECTIONS", 64, 2, 256),
                integer("VIDEO_MAX_WIDTH", MAX_JPEG_WIDTH, 32, MAX_JPEG_WIDTH),
                integer("VIDEO_MAX_HEIGHT", MAX_JPEG_HEIGHT, 32, MAX_JPEG_HEIGHT),
                1 / integer("VIDEO_MAX_FPS", 8, 1, 10),
                integer("VIDEO_MAX_FRAME_AGE_MS", 1200, 100, 5000) / 1000,
            )
            yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/healthz")
async def health():
    return {"status": "ok"}


async def terminate(websocket: WebSocket, close: Close) -> None:
    with suppress(WebSocketDisconnect, RuntimeError, OSError, TimeoutError):
        async with asyncio.timeout(1):
            await websocket.send_json(close.message)
            await websocket.close(code=close.code)


async def authenticate(websocket: WebSocket, runtime: Runtime) -> Session | Close:
    try:
        async with asyncio.timeout(3):
            event = await websocket.receive()
        if event["type"] == "websocket.disconnect":
            raise WebSocketDisconnect
        message = event.get("text")
        if not message or len(message) > 2048:
            return INVALID_TOKEN
        document = json.loads(message)
        if not isinstance(document, dict) or document.get("type") != "auth":
            return INVALID_TOKEN
        token = document.get("token")
        claims = verify_token(runtime.secret, token)
    except (TimeoutError, ValueError, RecursionError):
        return INVALID_TOKEN

    room_id = claims["room_id"]
    try:
        response = await runtime.room(room_id, {"Authorization": f"Bearer {token}"})
        if response.status_code in (401, 403):
            return INVALID_TOKEN
        if response.status_code == 404:
            return ROOM_CLOSED
        response.raise_for_status()
        room = response.json()
        session = Session(websocket, room_id, claims["role"], int(room["active_until_ms"]))
        if room["state"] != "active" or session.expired:
            return ROOM_CLOSED
    except (TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError):
        return ERROR

    if session.key in runtime.sessions:
        return ROLE_BUSY
    runtime.sessions[session.key] = session
    return session


async def receive_frames(session: Session, runtime: Runtime) -> Close | None:
    partner_role = "patient" if session.role == "doctor" else "doctor"
    loop = asyncio.get_running_loop()
    while True:
        event = await session.websocket.receive()
        if event["type"] == "websocket.disconnect":
            return None
        if session.expired:
            return ENDED
        data = event.get("bytes")
        if data is None:
            return BAD_FRAME
        if len(data) > MAX_JPEG_BYTES:
            return FRAME_TOO_LARGE
        try:
            width, height = jpeg_dimensions(data, runtime.width, runtime.height)
        except ValueError:
            return BAD_FRAME
        target = runtime.sessions.get((session.room_id, partner_role))
        if target is not None and runtime.is_active(target):
            session.pending = Frame(data, width, height, loop.time(), target)
            session.available.set()


async def room_watch(session: Session, runtime: Runtime) -> Close:
    while not session.expired:
        try:
            response = await runtime.room(
                session.room_id, {"X-Internal-Token": runtime.secret}
            )
            if response.status_code == 404:
                return ENDED
            response.raise_for_status()
            if response.json()["state"] != "active":
                return ENDED
        except (TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError):
            return ERROR
        await asyncio.sleep(0.35)
    return ENDED


async def transmit_frames(session: Session, runtime: Runtime) -> Close:
    loop = asyncio.get_running_loop()
    while not session.expired:
        frame = await session.outgoing.get()
        if not runtime.is_active(frame.sender) or loop.time() - frame.received > runtime.max_age:
            continue
        try:
            async with asyncio.timeout(1):
                await session.websocket.send_json({"type": "video_meta", "faces": frame.faces})
                await session.websocket.send_bytes(frame.jpeg)
        except TimeoutError:
            return ERROR
    return ENDED


async def process_frames(session: Session, runtime: Runtime) -> Close:
    loop = asyncio.get_running_loop()
    next_frame_at = loop.time()
    analyze = session.role == "patient"

    def release_slot(future: asyncio.Future) -> None:
        runtime.slots.release()
        if not future.cancelled():
            future.exception()

    while not session.expired:
        await session.available.wait()
        delay = next_frame_at - loop.time()
        if delay > 0:
            await asyncio.sleep(delay)
        if analyze:
            await runtime.slots.acquire()
        frame, session.pending = session.pending, None
        session.available.clear()
        if (
            frame is None
            or session.expired
            or loop.time() - frame.received > runtime.max_age
            or not runtime.is_active(frame.target)
        ):
            if analyze:
                runtime.slots.release()
            continue

        next_frame_at = loop.time() + runtime.frame_interval
        faces, jpeg = None, frame.data
        if analyze:
            job = loop.run_in_executor(
                runtime.executor, runtime.detector.process, frame.data, frame.width, frame.height
            )
            job.add_done_callback(release_slot)
            try:
                faces, jpeg = await asyncio.shield(job)
            except ValueError:
                return BAD_FRAME
            except RuntimeError:
                return ERROR

        if (
            runtime.is_active(session)
            and runtime.is_active(frame.target)
            and loop.time() - frame.received <= runtime.max_age
        ):
            outgoing = frame.target.outgoing
            if outgoing.full():
                outgoing.get_nowait()
            outgoing.put_nowait(OutgoingFrame(jpeg, faces, frame.received, session))
    return ENDED


async def serve_session(session: Session, runtime: Runtime) -> Close | None:
    async with asyncio.timeout(1):
        await session.websocket.send_json(
            {"type": "ready", "room_id": session.room_id, "role": session.role}
        )
    session.ready = True
    tasks = [
        asyncio.create_task(room_watch(session, runtime)),
        asyncio.create_task(receive_frames(session, runtime)),
        asyncio.create_task(process_frames(session, runtime)),
        asyncio.create_task(transmit_frames(session, runtime)),
    ]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in tasks:
            if task in done:
                return task.result()
    finally:
        session.ready = False
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@app.websocket("/ws/video")
async def video_socket(websocket: WebSocket):
    runtime: Runtime = websocket.app.state.runtime
    await websocket.accept()
    if runtime.open_connections >= runtime.capacity:
        await terminate(websocket, OVERLOADED)
        return
    runtime.open_connections += 1
    try:
        verified = await authenticate(websocket, runtime)
        if isinstance(verified, Close):
            await terminate(websocket, verified)
            return
        try:
            close = await serve_session(verified, runtime)
        finally:
            if runtime.sessions.get(verified.key) is verified:
                del runtime.sessions[verified.key]
            verified.pending = None
        if close is not None:
            await terminate(websocket, close)
    except (WebSocketDisconnect, OSError, TimeoutError):
        return
    finally:
        runtime.open_connections -= 1
