"""Реестр комнат и ограниченная по времени координация финализации."""

import asyncio
import math
import secrets
import time
from dataclasses import dataclass, field

import httpx
from fastapi import HTTPException

from common.auth import ROLES, bearer_token, issue_token, verify_token


@dataclass(slots=True)
class Room:
    room_id: str
    created_at_ms: int
    active_until_ms: int
    expires_at_ms: int
    active_deadline: float
    expiry_deadline: float
    token_ids: dict[str, str] = field(repr=False)
    state: str = "active"
    ended_at_ms: int | None = None
    finalization: str | None = None

    def snapshot(self) -> dict:
        return {
            "room_id": self.room_id,
            "state": self.state,
            "created_at_ms": self.created_at_ms,
            "active_until_ms": self.active_until_ms,
            "expires_at_ms": self.expires_at_ms,
            "ended_at_ms": self.ended_at_ms,
        }


class RoomRegistry:
    def __init__(
        self,
        *,
        token_secret: str,
        room_ttl: int,
        transcript_ttl: int,
        finalize_timeout: int,
        max_rooms: int,
        audio_client: httpx.AsyncClient,
    ):
        self.token_secret = token_secret
        self.room_ttl = room_ttl
        self.transcript_ttl = transcript_ttl
        self.finalize_timeout = finalize_timeout
        self.max_rooms = max_rooms
        self.audio_client = audio_client
        self.rooms: dict[str, Room] = {}
        self.finalization_tasks: set[asyncio.Task] = set()

    def create(self) -> dict:
        self.sweep()
        if len(self.rooms) >= self.max_rooms:
            raise HTTPException(503, "room_capacity_reached")
        room_id = secrets.token_urlsafe(16)
        while room_id in self.rooms:
            room_id = secrets.token_urlsafe(16)
        wall_time, monotonic = time.time(), time.monotonic()
        created_at_ms = int(wall_time * 1000)
        active_until_ms = created_at_ms + self.room_ttl * 1000
        exp = math.ceil(wall_time + self.room_ttl + self.transcript_ttl)
        tokens = {role: issue_token(self.token_secret, room_id, role, exp) for role in ROLES}
        room = Room(
            room_id=room_id,
            created_at_ms=created_at_ms,
            active_until_ms=active_until_ms,
            expires_at_ms=exp * 1000,
            active_deadline=monotonic + self.room_ttl,
            expiry_deadline=monotonic + exp - wall_time,
            token_ids={
                role: verify_token(self.token_secret, token, now=wall_time)["jti"]
                for role, token in tokens.items()
            },
        )
        self.rooms[room_id] = room
        return {
            "room_id": room_id,
            "tokens": tokens,
            "created_at_ms": room.created_at_ms,
            "active_until_ms": room.active_until_ms,
            "expires_at_ms": room.expires_at_ms,
        }

    def get(self, room_id: str, authorization: str | None, *, internal: bool = False) -> Room:
        claims = None
        if not internal:
            try:
                claims = verify_token(self.token_secret, bearer_token(authorization))
            except ValueError:
                raise HTTPException(401, "invalid_token") from None
            if claims["room_id"] != room_id:
                raise HTTPException(403, "wrong_room")
        room = self.rooms.get(room_id)
        now = time.monotonic()
        if room is None or now >= room.expiry_deadline:
            self.rooms.pop(room_id, None)
            raise HTTPException(404, "room_not_found")
        if claims is not None and room.token_ids.get(claims["role"]) != claims["jti"]:
            raise HTTPException(401, "invalid_token")
        if room.state == "active" and now >= room.active_deadline:
            self._begin_end(room, room.active_until_ms, room.active_deadline)
        return room

    def end(self, room: Room) -> dict:
        self._begin_end(room, int(time.time() * 1000), time.monotonic())
        return {**room.snapshot(), "finalization": room.finalization}

    def sweep(self) -> None:
        now = time.monotonic()
        for room_id, room in list(self.rooms.items()):
            if now >= room.expiry_deadline:
                del self.rooms[room_id]
            elif room.state == "active" and now >= room.active_deadline:
                self._begin_end(room, room.active_until_ms, room.active_deadline)

    def _begin_end(self, room: Room, ended_at_ms: int, ended_at: float) -> None:
        if room.state != "active":
            return
        room.state = "ending"
        room.ended_at_ms = ended_at_ms
        room.expires_at_ms = min(room.expires_at_ms, ended_at_ms + self.transcript_ttl * 1000)
        room.expiry_deadline = min(room.expiry_deadline, ended_at + self.transcript_ttl)
        room.finalization = "processing"
        task = asyncio.create_task(self._finalize(room, ended_at + self.finalize_timeout))
        self.finalization_tasks.add(task)
        task.add_done_callback(self.finalization_tasks.discard)

    async def _finalize(self, room: Room, deadline: float) -> None:
        remaining = max(0, deadline - time.monotonic())
        try:
            async with asyncio.timeout(remaining):
                room.finalization = await self._poll_audio(room.room_id)
        except TimeoutError:
            room.finalization = "incomplete"
        room.state = "ended"

    async def _poll_audio(self, room_id: str) -> str:
        path = f"/internal/rooms/{room_id}/finalize"
        while True:
            try:
                response = await self.audio_client.post(
                    path, headers={"X-Internal-Token": self.token_secret}
                )
                response.raise_for_status()
                payload = response.json()
                if isinstance(payload, dict):
                    status = payload.get("finalization")
                    if status in ("complete", "incomplete"):
                        return status
            except (httpx.HTTPError, ValueError):
                # Состояние комнаты остаётся закрытым при временном отказе audio.
                pass
            await asyncio.sleep(0.25)

    async def close(self) -> None:
        tasks = list(self.finalization_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
