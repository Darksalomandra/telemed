"""Нагрузочный сценарий TeleMed. Запускается в тестовом контейнере."""

import argparse
import asyncio
import io
import json
import os
import statistics
import struct
import time

import httpx
import websockets
from PIL import Image


ROLES = ("doctor", "patient")


async def connect(stack, base, path, token, role):
    url = base.replace("http", "ws", 1) + "/ws/" + path
    conn = await stack.enter_async_context(websockets.connect(url, origin=base))
    await conn.send(json.dumps({"type": "auth", "token": token}))
    ready = json.loads(await asyncio.wait_for(conn.recv(), 3))
    assert ready["type"] == "ready" and ready["role"] == role
    return conn


def jpeg(marker):
    file = io.BytesIO()
    Image.new("RGB", (640, 480), (marker,) * 3).save(file, format="JPEG")
    return file.getvalue()


async def stream(audio, video, role, local_id, peer_id, frames, sent_at, duration):
    start = time.monotonic()
    delays = []
    video_count = 0

    async def send_audio():
        for seq, frame in enumerate(frames[local_id]):
            await asyncio.sleep(max(0, start + seq / 20 - time.monotonic()))
            sent_at[local_id].append(time.monotonic())
            await audio.send(frame)

    async def send_video():
        payload = jpeg(16 * local_id)
        for seq in range(duration * 5):
            await asyncio.sleep(max(0, start + seq / 5 - time.monotonic()))
            await video.send(payload)

    async def recv_audio():
        for seq, expected in enumerate(frames[peer_id]):
            message = await audio.recv()
            assert message == expected, "Unexpected PCM content or order"
            delays.append((time.monotonic() - sent_at[peer_id][seq]) * 1000)

    async def recv_video():
        nonlocal video_count
        expected_meta = {"type": "video_meta", "faces": 0 if role == "doctor" else None}
        while True:
            try:
                meta = await asyncio.wait_for(video.recv(), duration + 2 - (time.monotonic() - start))
            except TimeoutError:
                break
            assert isinstance(meta, str) and json.loads(meta) == expected_meta
            data = await asyncio.wait_for(video.recv(), 2)
            assert isinstance(data, bytes)
            with Image.open(io.BytesIO(data)) as decoded:
                actual = decoded.convert("RGB").getpixel((320, 240))[0]
            assert abs(actual - 16 * peer_id) < 3, "Video from another participant or room"
            video_count += 1
        assert video_count >= duration * 2, "Less than 2 received video frames per second"

    async with asyncio.TaskGroup() as tasks:
        for coroutine in (send_audio(), send_video(), recv_audio(), recv_video()):
            tasks.create_task(coroutine)
    return delays, video_count


def authorization(token):
    return {"Authorization": f"Bearer {token}"}


async def finish(http, room):
    root_path = "/api/rooms/" + room["room_id"]
    headers = authorization(room["tokens"]["doctor"])
    response = await http.post(root_path + "/end", headers=headers)
    response.raise_for_status()
    async with asyncio.timeout(35):
        while True:
            response = await http.get(root_path + "/transcript", headers=headers)
            response.raise_for_status()
            result = response.json()
            if result["status"] in {"complete", "incomplete"}:
                stats = {
                    key: result[key]
                    for key in ("status", "dropped_segments", "failed_segments",
                                "max_queue_depth", "max_queue_wait_ms")
                    if key in result
                }
                stats["entries"] = len(result["entries"])
                return stats
            await asyncio.sleep(0.5)


async def measure(base, n_rooms, duration):
    from contextlib import AsyncExitStack

    frame_count = duration * 20
    frames = {}
    sent_at = {identifier: [] for identifier in range(1, n_rooms * 2 + 1)}
    if n_rooms == 1:
        from audio.ai.smoke import synthetic_pcm

        speech = synthetic_pcm().ljust(frame_count * 1600, b"\0")
        for identifier in sent_at:
            frames[identifier] = [speech[offset:offset + 1600] for offset in range(0, len(speech), 1600)]
    else:
        for identifier in sent_at:
            frames[identifier] = [
                struct.pack("<hH", identifier, index) * 400 for index in range(frame_count)
            ]

    async with asyncio.timeout(duration + 55), httpx.AsyncClient(base_url=base) as http:
        rooms = []
        async with AsyncExitStack() as stack:
            peers = []
            for index in range(n_rooms):
                result = await http.post("/api/rooms")
                result.raise_for_status()
                room = result.json()
                rooms.append(room)
                for side, role in enumerate(ROLES):
                    token = room["tokens"][role]
                    audio = await connect(stack, base, "audio", token, role)
                    video = await connect(stack, base, "video", token, role)
                    identifier = index * 2 + side + 1
                    peer = index * 2 + (1 - side) + 1
                    peers.append((audio, video, role, identifier, peer))
            measurements = await asyncio.gather(*(stream(*peer, frames, sent_at, duration) for peer in peers))
            finalizations = await asyncio.gather(*(finish(http, room) for room in rooms))
        if n_rooms == 1:
            assert finalizations[0]["status"] == "complete" and finalizations[0]["entries"] >= 2
        delays = sorted(delay for values, _ in measurements for delay in values)
        print(json.dumps({
            "rooms": n_rooms,
            "clients": 2 * n_rooms,
            "sockets": 4 * n_rooms,
            "input_seconds": duration,
            "audio_received": len(delays),
            "pcm_latency_ms_median": round(statistics.median(delays), 2),
            "pcm_latency_ms_p95": round(delays[int((len(delays) - 1) * 0.95)], 2),
            "video_received": sum(count for _, count in measurements),
            "video_fps_by_client": [round(count / duration, 2) for _, count in measurements],
            "cross_room_messages": 0,
            "stt": "enabled; synthetic Russian speech" if n_rooms == 1 else "enabled; synthetic marker PCM",
            "finalizations": finalizations,
        }, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--rooms", type=int, choices=(1, 5), required=True)
    parser.add_argument("--seconds", type=int, choices=range(15, 31), default=15)
    options = parser.parse_args()
    asyncio.run(measure(os.getenv("TELEMED_BASE_URL", "http://localhost:8080"), options.rooms, options.seconds))
