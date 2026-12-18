"""Двусторонний PCM WebSocket и авторизованная выдача очищенного протокола."""

import asyncio
import hmac
import json
import os
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field

import httpx
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect

from audio.pipeline import MAX_FRAME_BYTES, MIN_FRAME_BYTES, Engine, Limits, Pipeline, Room
from common.auth import bearer_token, verify_token
from common.config import integer, secret


@dataclass(frozen=True)
class Close:
    code: int
    message: dict


INVALID = Close(1008, {"type": "error", "code": "invalid_token"})
BUSY = Close(1008, {"type": "error", "code": "role_busy"})
CLOSED = Close(1008, {"type": "error", "code": "room_closed"})
BAD_FRAME = Close(1008, {"type": "error", "code": "bad_frame"})
LARGE_FRAME = Close(1009, BAD_FRAME.message)
ERROR = Close(1011, {"type": "error", "code": "internal_error"})
OVERLOADED = Close(1013, ERROR.message)
ENDED = Close(1000, {"type": "ended"})


@dataclass
class Session:
    websocket: WebSocket
    room: Room
    role: str
    ready: bool = False
    outgoing: asyncio.Queue[tuple["Session", bytes]] = field(
        default_factory=lambda: asyncio.Queue(maxsize=12)
    )

    @property
    def key(self) -> tuple[str, str]:
        return self.room.room_id, self.role

    @property
    def active(self) -> bool:
        return self.ready and self.room.accepting


@dataclass
class Runtime:
    client: httpx.AsyncClient
    secret: str
    pipeline: Pipeline
    capacity: int
    open_connections: int = 0
    sessions: dict[tuple[str, str], Session] = field(default_factory=dict)

    @property
    def internal_headers(self) -> dict[str, str]:
        return {"X-Internal-Token": self.secret}

    async def room(self, room_id: str, headers: dict[str, str]) -> dict:
        try:
            async with asyncio.timeout(0.65):
                response = await self.client.get(f"/internal/rooms/{room_id}", headers=headers)
            if response.status_code in (401, 403, 404):
                raise HTTPException(response.status_code, "room_access_denied")
            response.raise_for_status()
            snapshot = response.json()
            if (
                snapshot["room_id"] != room_id
                or snapshot["state"] not in ("active", "ending", "ended")
                or any(type(snapshot[field]) is not int for field in (
                    "created_at_ms", "active_until_ms", "expires_at_ms"
                ))
                or type(snapshot["ended_at_ms"]) not in (int, type(None))
            ):
                raise ValueError("Invalid snapshot")
            return snapshot
        except (TimeoutError, httpx.HTTPError, ValueError, TypeError, KeyError):
            raise HTTPException(503, "registry_unavailable") from None

    async def participant_room(self, room_id: str, header: str | None) -> dict:
        try:
            token = bearer_token(header)
            claims = verify_token(self.secret, token)
        except ValueError:
            raise HTTPException(401, "invalid_token") from None
        if claims["room_id"] != room_id:
            raise HTTPException(403, "wrong_room")
        return await self.room(room_id, {"Authorization": f"Bearer {token}"})


def default_engine() -> Engine:
    from audio.ai.engine import Engine as WhisperEngine

    return WhisperEngine()


def create_app(
    engine_factory: Callable[[], Engine] = default_engine,
    registry_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        configured_secret = secret()
        limits = Limits(
            rooms=integer("AUDIO_MAX_ROOMS", 128, 1, 2048),
            queue=integer("AUDIO_STT_QUEUE", 32, 1, 128),
            per_room=integer("AUDIO_STT_ROOM_QUEUE", 4, 1, 32),
            segment_seconds=integer("AUDIO_SEGMENT_SECONDS", 6, 5, 8),
            finalize_seconds=integer("FINALIZE_TIMEOUT_SECONDS", 20, 1, 300),
        )
        capacity = integer("AUDIO_MAX_CONNECTIONS", 64, 2, 256)
        pipeline = Pipeline(engine_factory, limits)
        async with httpx.AsyncClient(
            base_url=os.getenv("ORCHESTRATOR_URL", "http://orchestrator:8000"),
            timeout=0.6,
            trust_env=False,
            transport=registry_transport,
        ) as client:
            app.state.runtime = Runtime(client, configured_secret, pipeline, capacity)
            pipeline.start()
            try:
                yield
            finally:
                await pipeline.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.middleware("http")(prevent_caching)
    app.add_api_route("/healthz", health, methods=["GET"])
    app.add_api_route("/readyz", readiness, methods=["GET"])
    app.add_api_route("/api/rooms/{room_id}/transcript", transcript, methods=["GET"])
    app.add_api_route("/api/rooms/{room_id}/transcript.txt", download, methods=["GET"])
    app.add_api_route("/internal/rooms/{room_id}/finalize", finalize, methods=["POST"])
    app.add_api_websocket_route("/ws/audio", socket)
    return app


async def prevent_caching(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith(("/api/", "/internal/")):
        response.headers["Cache-Control"] = "no-store"
    return response


async def health() -> dict:
    return {"status": "ok"}


async def readiness(request: Request) -> dict:
    pipeline = request.app.state.runtime.pipeline
    if not pipeline.ready:
        detail = "model_load_failed" if pipeline.load_failed else "model_loading"
        raise HTTPException(503, detail)
    return {"status": "ready"}


async def snapshot_for(request: Request, room_id: str) -> dict:
    runtime: Runtime = request.app.state.runtime
    current = await runtime.participant_room(room_id, request.headers.get("authorization"))
    room = runtime.pipeline.sync_room(current, materialize=False)
    if room is not None:
        return room.snapshot()
    return {
        "room_id": room_id,
        "status": {"active": "live", "ending": "processing", "ended": "incomplete"}[current["state"]],
        "entries": [],
        "dropped_segments": 0,
        "failed_segments": 0,
        "queued_segments": 0,
        "max_queue_depth": 0,
        "max_queue_wait_ms": 0,
    }


async def transcript(request: Request, room_id: str) -> dict:
    return await snapshot_for(request, room_id)


def timestamp_label(timestamp: int) -> str:
    minutes, rest = divmod(timestamp, 60_000)
    seconds, millis = divmod(rest, 1000)
    return f"{minutes:02d}:{seconds:02d}.{millis:03d}"


async def download(request: Request, room_id: str) -> Response:
    result = await snapshot_for(request, room_id)
    if result["status"] in ("live", "processing"):
        raise HTTPException(409, "transcript_not_finalized")
    labels = {"doctor": "Врач", "patient": "Пациент"}
    status = "Завершён" if result["status"] == "complete" else "Неполный"
    lines = ["Учебный протокол TeleMed", f"Статус — {status}", ""]
    lines.extend(
        f"[{timestamp_label(entry['timestamp_ms'])}] {labels[entry['role']]} — {entry['text']}"
        for entry in result["entries"]
    )
    return Response(
        "\n".join(lines) + "\n",
        media_type="text/plain",
        headers={"Content-Disposition": 'attachment; filename="telemed-transcript.txt"'},
    )


async def finalize(request: Request, room_id: str) -> dict:
    runtime: Runtime = request.app.state.runtime
    candidate = request.headers.get("x-internal-token", "")
    if not hmac.compare_digest(candidate.encode(), runtime.secret.encode()):
        raise HTTPException(401, "invalid_internal_token")
    if existing := runtime.pipeline.rooms.get(room_id):
        # Останавливаем приём при первом доверенном запросе, до следующего await.
        existing.blocked = True
    current = await runtime.room(room_id, runtime.internal_headers)
    if current["state"] == "active":
        raise HTTPException(409, "room_active")
    room = runtime.pipeline.sync_room(current)
    return {"finalization": room.status if room is not None else "incomplete"}


async def authenticate(websocket: WebSocket, runtime: Runtime) -> Session | Close:
    try:
        async with asyncio.timeout(3):
            event = await websocket.receive()
        if event["type"] == "websocket.disconnect":
            raise WebSocketDisconnect
        message = event.get("text")
        if not message or len(message) > 2048:
            return INVALID
        document = json.loads(message)
        if not isinstance(document, dict) or document.get("type") != "auth":
            return INVALID
        token = document.get("token")
        claims = verify_token(runtime.secret, token)
    except (TimeoutError, ValueError, RecursionError):
        return INVALID

    try:
        current = await runtime.room(claims["room_id"], {"Authorization": f"Bearer {token}"})
    except HTTPException as error:
        return {401: INVALID, 403: INVALID, 404: CLOSED}.get(error.status_code, ERROR)
    if current["state"] != "active":
        runtime.pipeline.sync_room(current, materialize=False)
        return CLOSED
    room = runtime.pipeline.sync_room(current)
    if room is None:
        return OVERLOADED
    if not room.accepting:
        return CLOSED
    session = Session(websocket, room, claims["role"])
    if session.key in runtime.sessions:
        return BUSY
    runtime.sessions[session.key] = session
    return session


async def receive_frames(session: Session, runtime: Runtime) -> Close | None:
    partner = "patient" if session.role == "doctor" else "doctor"
    while True:
        event = await session.websocket.receive()
        if event["type"] == "websocket.disconnect":
            return None
        if not session.active:
            return ENDED
        message = event.get("bytes")
        if message is None:
            return BAD_FRAME
        if len(message) > MAX_FRAME_BYTES:
            return LARGE_FRAME
        if len(message) < MIN_FRAME_BYTES or len(message) % 2:
            return BAD_FRAME
        target = runtime.sessions.get((session.room.room_id, partner))
        if target is not None and target.active:
            if target.outgoing.full():
                target.outgoing.get_nowait()
            target.outgoing.put_nowait((session, message))
        runtime.pipeline.push(session.room, session.role, message)


async def transmit_frames(session: Session) -> Close:
    while session.active:
        source, message = await session.outgoing.get()
        if not session.active:
            return ENDED
        if source.active:
            try:
                async with asyncio.timeout(0.6):
                    await session.websocket.send_bytes(message)
            except TimeoutError:
                return ERROR
    return ENDED


async def room_watch(session: Session, runtime: Runtime) -> Close:
    while session.active:
        try:
            snapshot = await runtime.room(session.room.room_id, runtime.internal_headers)
        except HTTPException as error:
            return ENDED if error.status_code == 404 else ERROR
        runtime.pipeline.sync_room(snapshot, materialize=False)
        if not session.active:
            return ENDED
        await asyncio.sleep(0.25)
    return ENDED


async def serve_session(session: Session, runtime: Runtime) -> Close | None:
    async with asyncio.timeout(1):
        await session.websocket.send_json(
            {"type": "ready", "room_id": session.room.room_id, "role": session.role}
        )
    session.ready = True
    tasks = [
        asyncio.create_task(room_watch(session, runtime)),
        asyncio.create_task(receive_frames(session, runtime)),
        asyncio.create_task(transmit_frames(session)),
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


async def terminate(websocket: WebSocket, close: Close) -> None:
    with suppress(WebSocketDisconnect, RuntimeError, OSError, TimeoutError):
        async with asyncio.timeout(1):
            await websocket.send_json(close.message)
            await websocket.close(code=close.code)


async def socket(websocket: WebSocket) -> None:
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
        if close is not None:
            await terminate(websocket, close)
    except (WebSocketDisconnect, OSError, TimeoutError):
        return
    finally:
        runtime.open_connections -= 1


app = create_app()
