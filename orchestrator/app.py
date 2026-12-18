"""HTTP API комнат TeleMed."""

import asyncio
import hmac
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

import httpx
from fastapi import FastAPI, Header, Request

from common.config import integer, secret
from orchestrator.registry import RoomRegistry


async def sweep_rooms(registry: RoomRegistry) -> None:
    while True:
        registry.sweep()
        await asyncio.sleep(0.25)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    token_secret = secret()
    room_ttl = integer("ROOM_TTL_SECONDS", 1800, 1, 86_400)
    finalize_timeout = integer("FINALIZE_TIMEOUT_SECONDS", 20, 1, 300)
    transcript_ttl = integer("TRANSCRIPT_TTL_SECONDS", 300, finalize_timeout + 1, 86_400)
    max_rooms = integer("ROOM_MAX_ACTIVE_AND_RETAINED", 128, 1, 2048)
    async with httpx.AsyncClient(
        base_url=os.getenv("AUDIO_URL", "http://audio:8000"), timeout=1.0, trust_env=False
    ) as audio_client:
        registry = RoomRegistry(
            token_secret=token_secret,
            room_ttl=room_ttl,
            transcript_ttl=transcript_ttl,
            finalize_timeout=finalize_timeout,
            max_rooms=max_rooms,
            audio_client=audio_client,
        )
        app.state.registry = registry
        sweep_task = asyncio.create_task(sweep_rooms(registry))
        try:
            yield
        finally:
            sweep_task.cancel()
            await asyncio.gather(sweep_task, return_exceptions=True)
            await registry.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
AuthHeader = Annotated[str | None, Header()]


@app.middleware("http")
async def prevent_caching(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith(("/api/", "/internal/")):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/healthz")
async def health() -> dict:
    return {"status": "ok"}


@app.post("/api/rooms", status_code=201)
async def create_room(request: Request) -> dict:
    return request.app.state.registry.create()


@app.get("/api/rooms/{room_id}")
async def room_state(request: Request, room_id: str, authorization: AuthHeader = None) -> dict:
    registry: RoomRegistry = request.app.state.registry
    return registry.get(room_id, authorization).snapshot()


@app.post("/api/rooms/{room_id}/end")
async def end_room(request: Request, room_id: str, authorization: AuthHeader = None) -> dict:
    registry: RoomRegistry = request.app.state.registry
    room = registry.get(room_id, authorization)
    return registry.end(room)


@app.get("/internal/rooms/{room_id}")
async def internal_room_state(
    request: Request,
    room_id: str,
    authorization: AuthHeader = None,
    x_internal_token: AuthHeader = None,
) -> dict:
    registry: RoomRegistry = request.app.state.registry
    internal = hmac.compare_digest(
        (x_internal_token or "").encode(), registry.token_secret.encode()
    )
    return registry.get(room_id, authorization, internal=internal).snapshot()
