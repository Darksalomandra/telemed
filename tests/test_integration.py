"""Интеграция HTTP и WebSocket через gateway с рабочими службами Compose."""

import asyncio
import io
import json
import os
import struct
import time
from contextlib import AsyncExitStack
from pathlib import Path

import httpx
import pytest
import websockets
from PIL import Image
from websockets.exceptions import ConnectionClosed, InvalidStatus

from audio.ai.smoke import IDENTIFIER_PART, synthetic_pcm
from common.auth import issue_token


FORMATS = ("audio", "video")
ROLES = ("doctor", "patient")
FIXTURES = Path(__file__).with_name("fixtures")


def credentials(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def create_room(client: httpx.AsyncClient) -> dict:
    response = await client.post("/api/rooms")
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    room = response.json()
    assert set(room["tokens"]) == set(ROLES)
    distinct = room["tokens"]["doctor"] != room["tokens"]["patient"]
    assert distinct
    assert room["created_at_ms"] < room["active_until_ms"] < room["expires_at_ms"]
    return room


def socket(base_url, kind, *, origin=True):
    ws_url = base_url.replace("http", "ws", 1) + "/ws/" + kind
    return websockets.connect(
        ws_url, origin=base_url if origin is True else origin, open_timeout=5, close_timeout=1
    )


async def event(ws, timeout=3) -> dict:
    payload = await asyncio.wait_for(ws.recv(), timeout)
    assert isinstance(payload, str)
    return json.loads(payload)


async def authenticate(ws, token) -> dict:
    await ws.send(json.dumps({"type": "auth", "token": token}))
    return await event(ws)


async def join(stack, base_url, kind, room, role):
    ws = await stack.enter_async_context(socket(base_url, kind))
    response = await authenticate(ws, room["tokens"][role])
    assert response == {"type": "ready", "room_id": room["room_id"], "role": role}
    return ws


async def expect_denial(base_url, kind, token, reason):
    async with socket(base_url, kind) as ws:
        result = await authenticate(ws, token)
        assert result == {"type": "error", "code": reason}
        await expect_close(ws, 1008)


async def expect_close(ws, code, timeout=3):
    with pytest.raises(ConnectionClosed) as error:
        await asyncio.wait_for(ws.recv(), timeout)
    assert error.value.rcvd.code == code


async def no_message(ws):
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(ws.recv(), 0.3)


@pytest.mark.asyncio
async def test_roles_invalid_expired_foreign_and_rejoin(base_url):
    async with httpx.AsyncClient(base_url=base_url) as client:
        room = await create_room(client)
        foreign = await create_room(client)
        path = f"/api/rooms/{room['room_id']}"
        expired = issue_token(os.environ["TELEMED_SECRET"], room["room_id"], "doctor", int(time.time()) - 2)
        for token, status in (
            ("invalid-token", 401), (expired, 401), (foreign["tokens"]["doctor"], 403),
        ):
            assert (await client.get(path, headers=credentials(token))).status_code == status
        for role in ROLES:
            response = await client.get(path, headers=credentials(room["tokens"][role]))
            assert response.status_code == 200 and response.json()["state"] == "active"

        for kind in FORMATS:
            async with AsyncExitStack() as stack:
                doctor = await join(stack, base_url, kind, room, "doctor")
                await join(stack, base_url, kind, room, "patient")
                await expect_denial(base_url, kind, room["tokens"]["doctor"], "role_busy")
                await expect_denial(base_url, kind, expired, "invalid_token")
                await expect_denial(base_url, kind, "invalid-token", "invalid_token")
                await doctor.close()
                await join(stack, base_url, kind, room, "doctor")


@pytest.mark.asyncio
async def test_pcm_both_directions_and_room_isolation(base_url):
    async with httpx.AsyncClient(base_url=base_url) as client, AsyncExitStack() as stack:
        first = await create_room(client)
        second = await create_room(client)
        for room, marker in ((first, 120), (second, 390)):
            doctor = await join(stack, base_url, "audio", room, "doctor")
            patient = await join(stack, base_url, "audio", room, "patient")
            if room is first:
                first_doctor, first_patient = doctor, patient
            sent_doctor = struct.pack("<h", marker) * 320
            sent_patient = struct.pack("<h", -marker) * 320
            await doctor.send(sent_doctor)
            await patient.send(sent_patient)
            patient_received = await asyncio.wait_for(patient.recv(), 2) == sent_doctor
            doctor_received = await asyncio.wait_for(doctor.recv(), 2) == sent_patient
            assert patient_received and doctor_received
            await asyncio.gather(no_message(doctor), no_message(patient))
        await asyncio.gather(no_message(first_doctor), no_message(first_patient))
        await first_doctor.send(struct.pack("<h", -900) * 320)
        relayed = await asyncio.wait_for(first_patient.recv(), 2) == struct.pack("<h", -900) * 320
        assert relayed
        await asyncio.gather(no_message(doctor), no_message(patient))


def encode_jpeg(image):
    file = io.BytesIO()
    image.save(file, format="JPEG", quality=86)
    return file.getvalue()


def green_pixels(image) -> int:
    return sum(g > 150 and g > r + 65 and g > b + 65 for r, g, b in image.convert("RGB").getdata())


@pytest.mark.asyncio
async def test_jpeg_is_analyzed_only_for_doctor(base_url):
    with Image.open(FIXTURES / "astronaut.png") as original:
        original = original.resize((480, 480)).convert("RGB")
    blank = Image.new("RGB", original.size, (85, 85, 85))
    portrait_region = (128, 12, 294, 190)
    async with httpx.AsyncClient(base_url=base_url) as client, AsyncExitStack() as stack:
        room = await create_room(client)
        other = await create_room(client)
        doctor = await join(stack, base_url, "video", room, "doctor")
        patient = await join(stack, base_url, "video", room, "patient")
        observer = await join(stack, base_url, "video", other, "patient")
        portrait = encode_jpeg(original)
        await doctor.send(portrait)
        assert await event(patient) == {"type": "video_meta", "faces": None}
        assert await asyncio.wait_for(patient.recv(), 3) == portrait

        await patient.send(portrait)
        metadata = await event(doctor)
        assert metadata["type"] == "video_meta"
        assert metadata["faces"] >= 1
        reply = await asyncio.wait_for(doctor.recv(), 3)
        with Image.open(io.BytesIO(reply)) as annotated:
            assert annotated.size == original.size
            assert green_pixels(annotated.crop(portrait_region)) >= (
                green_pixels(original.crop(portrait_region)) + 35
            )

        await patient.send(encode_jpeg(blank))
        assert await event(doctor) == {"type": "video_meta", "faces": 0}
        reply = await asyncio.wait_for(doctor.recv(), 3)
        with Image.open(io.BytesIO(reply)) as processed:
            assert processed.size == blank.size and green_pixels(processed) == 0
        await no_message(observer)


async def final_transcript(client, path, headers, timeout=24):
    async with asyncio.timeout(timeout):
        while True:
            result = await client.get(path + "/transcript", headers=headers)
            assert result.status_code == 200
            observed = result.json()
            if observed["status"] in {"complete", "incomplete"}:
                return observed
            await asyncio.sleep(0.2)


@pytest.mark.asyncio
async def test_real_stt_transcript_redaction_roles_and_concurrent_end(base_url):
    audio = synthetic_pcm()
    async with httpx.AsyncClient(base_url=base_url) as client, AsyncExitStack() as stack:
        room = await create_room(client)
        other = await create_room(client)
        path = f"/api/rooms/{room['room_id']}"
        doctor_headers, patient_headers = (credentials(room["tokens"][role]) for role in ROLES)
        invalid_headers = credentials(other["tokens"]["doctor"])
        for suffix in ("/transcript", "/transcript.txt"):
            assert (await client.get(path + suffix, headers=invalid_headers)).status_code == 403
        assert (await client.post(path + "/end", headers=invalid_headers)).status_code == 403
        assert (await client.get(path + "/transcript.txt", headers=doctor_headers)).status_code == 409

        doctor = await join(stack, base_url, "audio", room, "doctor")
        patient = await join(stack, base_url, "audio", room, "patient")
        # Читаем каждый переданный кадр для независимой проверки relay без перегрузки
        # ограниченного буфера сокета и подаём образец в реальном времени.
        for offset in range(0, len(audio), 640):
            frame = audio[offset:offset + 640]
            await asyncio.gather(doctor.send(frame), patient.send(frame))
            first, second = await asyncio.gather(doctor.recv(), patient.recv())
            both_received = first == frame and second == frame
            assert both_received
            await asyncio.sleep(0.02)
        results = await asyncio.gather(*(client.post(path + "/end", headers=h)
                                         for h in (doctor_headers, patient_headers)))
        assert all(result.status_code == 200 for result in results)
        assert results[0].json()["ended_at_ms"] == results[1].json()["ended_at_ms"]
        assert await event(doctor) == {"type": "ended"}
        assert await event(patient) == {"type": "ended"}
        for kind in FORMATS:
            await expect_denial(base_url, kind, room["tokens"]["doctor"], "room_closed")

        observed = await final_transcript(client, path, patient_headers)
        assert observed["status"] == "complete"
        entries = observed["entries"]
        assert {entry["role"] for entry in entries} == set(ROLES)
        timestamps = [entry["timestamp_ms"] for entry in entries]
        assert timestamps == sorted(timestamps) and min(timestamps) >= 0
        assert all(any(entry["role"] == role and "[ФИО]" in entry["text"] for entry in entries)
                   for role in ROLES)
        all_clean = not any(IDENTIFIER_PART.search(entry["text"]) for entry in entries)
        assert all_clean

        txt = await client.get(path + "/transcript.txt", headers=doctor_headers)
        assert txt.status_code == 200
        assert txt.headers["content-type"].startswith("text/plain")
        assert "attachment" in txt.headers["content-disposition"]
        safe_export = all(mark in txt.text for mark in ("Врач", "Пациент", "[ФИО]"))
        raw_identifier_absent = not IDENTIFIER_PART.search(txt.text)
        assert safe_export and raw_identifier_absent


@pytest.mark.asyncio
async def test_gateway_origin_private_routes_and_message_limits(base_url):
    async with httpx.AsyncClient(base_url=base_url) as client:
        assert (await client.get("/healthz")).status_code == 200
        denied_origins = ("https://invalid.example", "https://invalid.example|")
        for origin in denied_origins:
            assert (await client.post("/api/rooms", headers={"Origin": origin})).status_code == 403
        assert (await client.post("/api/rooms", headers={"Host": "invalid.example"})).status_code == 403
        assert (await client.options("/api/rooms", headers={"Origin": "https://invalid.example"})).status_code == 403
        room = await create_room(client)
        assert (await client.get(f"/internal/rooms/{room['room_id']}",
                                 headers={"X-Internal-Token": os.environ["TELEMED_SECRET"]})).status_code == 404

        for kind, maximum in (("audio", 3200), ("video", 256 * 1024)):
            for origin in (None, *denied_origins):
                with pytest.raises(InvalidStatus) as error:
                    async with socket(base_url, kind, origin=origin):
                        pytest.fail("Gateway accepted a denied WebSocket Origin")
                assert error.value.response.status_code == 403
            async with AsyncExitStack() as stack:
                ws = await join(stack, base_url, kind, room, "doctor")
                await ws.send(bytes(maximum + 1))
                await expect_close(ws, 1009)
            async with AsyncExitStack() as stack:
                malformed_room = await create_room(client)
                ws = await join(stack, base_url, kind, malformed_room, "doctor")
                invalid_frame = bytes(641) if kind == "audio" else b"incomplete-jpeg"
                await ws.send(invalid_frame)
                assert await event(ws) == {"type": "error", "code": "bad_frame"}
                await expect_close(ws, 1008)


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("TEST_SHORT_TTL") != "1", reason="требуется отдельный проект Compose с коротким TTL")
async def test_natural_expiry_and_transcript_cleanup(base_url):
    async with httpx.AsyncClient(base_url=base_url) as client, AsyncExitStack() as stack:
        room = await create_room(client)
        path = f"/api/rooms/{room['room_id']}"
        headers = credentials(room["tokens"]["doctor"])
        assert 1000 <= room["active_until_ms"] - room["created_at_ms"] <= 5000
        audio = await join(stack, base_url, "audio", room, "doctor")
        video = await join(stack, base_url, "video", room, "doctor")
        ended = await asyncio.gather(event(audio, 7), event(video, 7))
        assert ended == [{"type": "ended"}, {"type": "ended"}]
        observed = await final_transcript(client, path, headers, timeout=6)
        assert observed["status"] == "complete"
        assert (await client.get(path + "/transcript.txt", headers=headers)).status_code == 200
        for kind in FORMATS:
            await expect_denial(base_url, kind, room["tokens"]["doctor"], "room_closed")
        async with httpx.AsyncClient(base_url="http://orchestrator:8000") as internal:
            internal_headers = {"X-Internal-Token": os.environ["TELEMED_SECRET"]}
            route = f"/internal/rooms/{room['room_id']}"
            async with asyncio.timeout(13):
                while (await internal.get(route, headers=internal_headers)).status_code != 404:
                    await asyncio.sleep(0.2)
        assert (await client.get(path + "/transcript.txt", headers=headers)).status_code in {401, 404}
