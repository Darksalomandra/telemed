"""Unit-проверки оркестратора через ASGI с управляемым ответом audio."""

import asyncio
import time
import unittest

import httpx

from common.auth import issue_token, verify_token
from orchestrator.app import app
from orchestrator.registry import RoomRegistry

TEST_SECRET = "test-only-orchestrator-secret-value"


class RegistryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.audio_calls = 0
        self.audio_status = "processing"
        self.audio_unavailable = False
        self.audio_requested = asyncio.Event()
        self.audio = httpx.AsyncClient(
            base_url="http://audio:8000", transport=httpx.MockTransport(self.process_audio)
        )
        self.registry = RoomRegistry(
            token_secret=TEST_SECRET,
            room_ttl=90,
            transcript_ttl=3,
            finalize_timeout=1,
            max_rooms=4,
            audio_client=self.audio,
        )
        app.state.registry = self.registry
        self.client = httpx.AsyncClient(
            base_url="http://orchestrator:8000", transport=httpx.ASGITransport(app=app)
        )
        self.addAsyncCleanup(self.audio.aclose)
        self.addAsyncCleanup(self.client.aclose)
        self.addAsyncCleanup(self.registry.close)

    async def process_audio(self, request: httpx.Request) -> httpx.Response:
        self.assertTrue(request.headers.get("X-Internal-Token") == TEST_SECRET)
        self.assertTrue(request.url.path.startswith("/internal/rooms/"))
        self.assertTrue(request.url.path.endswith("/finalize"))
        self.assertEqual(request.method, "POST")
        self.audio_calls += 1
        self.audio_requested.set()
        if self.audio_unavailable:
            return httpx.Response(503)
        return httpx.Response(200, json={"finalization": self.audio_status})

    async def create_room(self) -> dict:
        response = await self.client.post("/api/rooms")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        return response.json()

    async def await_finalization(self, room_id: str) -> None:
        async with asyncio.timeout(2):
            while self.registry.rooms[room_id].state != "ended":
                await asyncio.sleep(0.01)

    async def test_roles_signature_room_and_registered_token_id(self) -> None:
        room_a, room_b = await self.create_room(), await self.create_room()
        room_id, tokens = room_a["room_id"], room_a["tokens"]
        self.assertTrue(tokens["doctor"] != tokens["patient"])
        for role, token in tokens.items():
            claims = verify_token(TEST_SECRET, token)
            self.assertEqual(claims["role"], role)
            self.assertEqual(claims["room_id"], room_id)

        private_path = f"/internal/rooms/{room_id}"
        public_path = f"/api/rooms/{room_id}"
        successful = await self.client.get(private_path, headers=bearer(tokens["doctor"]))
        self.assertEqual(successful.status_code, 200)
        for token, status in (
            ("invalid", 401),
            (room_b["tokens"]["doctor"], 403),
            (issue_token(TEST_SECRET, room_id, "doctor", int(time.time()) - 1), 401),
            (issue_token(TEST_SECRET, room_id, "doctor", int(time.time()) + 60), 401),
        ):
            response = await self.client.get(public_path, headers=bearer(token))
            self.assertEqual(response.status_code, status)
        self.assertEqual((await self.client.get(private_path)).status_code, 401)

    async def test_end_idempotent_while_audio_processes(self) -> None:
        create = await self.create_room()
        room_id, tokens = create["room_id"], create["tokens"]
        path = f"/api/rooms/{room_id}/end"
        first, second = await asyncio.gather(
            self.client.post(path, headers=bearer(tokens["doctor"])),
            self.client.post(path, headers=bearer(tokens["patient"])),
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json(), second.json())
        self.assertEqual(first.json()["state"], "ending")
        self.assertEqual(first.json()["finalization"], "processing")
        self.assertLess(first.json()["expires_at_ms"], create["expires_at_ms"])
        await asyncio.wait_for(self.audio_requested.wait(), 1)
        self.assertEqual(self.audio_calls, 1)
        self.audio_status = "complete"
        await self.await_finalization(room_id)
        result = await self.client.post(path, headers=bearer(tokens["patient"]))
        self.assertEqual(result.json()["finalization"], "complete")
        self.assertEqual(result.json()["ended_at_ms"], first.json()["ended_at_ms"])

    async def test_natural_expiry_and_failed_audio_then_removal(self) -> None:
        create = await self.create_room()
        room_id, token = create["room_id"], create["tokens"]["doctor"]
        room = self.registry.rooms[room_id]
        room.active_deadline = time.monotonic() - 0.1
        room.active_until_ms = int(time.time() * 1000) - 100
        self.audio_unavailable = True
        self.registry.sweep()
        self.assertEqual(room.state, "ending")
        await self.await_finalization(room_id)
        self.assertGreater(self.audio_calls, 1)
        self.assertEqual(room.finalization, "incomplete")
        room.expiry_deadline = time.monotonic() - 0.1
        self.registry.sweep()
        self.assertEqual((await self.client.get(f"/api/rooms/{room_id}", headers=bearer(token))).status_code, 404)
        self.assertEqual(self.registry.rooms, {})

    async def test_registry_capacity(self) -> None:
        self.registry.max_rooms = 1
        await self.create_room()
        self.assertEqual((await self.client.post("/api/rooms")).status_code, 503)


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
