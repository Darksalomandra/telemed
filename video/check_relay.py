"""Целевой тест Orchestrator ↔ Video во внутренней сети Compose."""

import json
import os
from contextlib import ExitStack

import cv2
import httpx
import numpy as np
from websockets.sync.client import ClientConnection, connect

from video.test_frames import encode


def auth(stack: ExitStack, token: str, expected: str) -> ClientConnection:
    socket = stack.enter_context(connect("ws://video:8000/ws/video", proxy=None))
    socket.send(json.dumps({"type": "auth", "token": token}))
    event = json.loads(socket.recv(timeout=3))
    if expected in {"doctor", "patient"}:
        assert event["type"] == "ready" and event["role"] == expected
    else:
        assert event == {"type": "error", "code": expected}
    return socket


def check_frame(
    sender: ClientConnection, receiver: ClientConnection, level: int, expected_faces: int | None
) -> None:
    jpeg = encode(np.full((120, 160, 3), level, dtype=np.uint8))
    sender.send(jpeg)
    event = json.loads(receiver.recv(timeout=3))
    assert event == {"type": "video_meta", "faces": expected_faces}
    data = receiver.recv(timeout=3)
    if expected_faces is None:
        assert data == jpeg
    output = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert output.shape == (120, 160, 3)
    assert np.max(np.abs(output.astype(np.int16) - level)) <= 3


def check_no_frame(socket: ClientConnection) -> None:
    try:
        socket.recv(timeout=0.25)
    except TimeoutError:
        return
    raise AssertionError("Unexpected video message in another room")


def main():
    orchestrator = os.getenv("ORCHESTRATOR_URL", "http://orchestrator:8000")
    with httpx.Client(base_url=orchestrator, trust_env=False) as client, ExitStack() as stack:
        created = client.post("/api/rooms").raise_for_status().json()
        another = client.post("/api/rooms").raise_for_status().json()
        tokens = created["tokens"]
        doctor = auth(stack, tokens["doctor"], "doctor")
        patient = auth(stack, tokens["patient"], "patient")
        observer = auth(stack, another["tokens"]["patient"], "patient")
        auth(stack, tokens["doctor"], "role_busy")
        auth(stack, "invalid", "invalid_token")

        check_frame(doctor, patient, 96, None)
        check_frame(patient, doctor, 160, 0)
        check_no_frame(observer)

        patient.close()
        patient = auth(stack, tokens["patient"], "patient")
        check_frame(doctor, patient, 128, None)
        response = client.post(
            f"/api/rooms/{created['room_id']}/end",
            headers={"Authorization": f"Bearer {tokens['doctor']}"},
        )
        response.raise_for_status()
        assert json.loads(doctor.recv(timeout=3)) == {"type": "ended"}
        assert json.loads(patient.recv(timeout=3)) == {"type": "ended"}
        auth(stack, tokens["doctor"], "room_closed")

    print("Video OK: authorized roles, duplicate/invalid denial, isolation, two directions, rejoin, end")


if __name__ == "__main__":
    main()
