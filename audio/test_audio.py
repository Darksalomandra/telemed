"""Компонентная проверка STT и PCM с управляемой задержкой в тестовом процессе."""

import os
import threading
import time
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from audio.app import create_app
from audio.pipeline import wall_ms
from common.auth import issue_token

SYNTHETIC_SECRET = "audio-component-synthetic-token-secret"
ROOM = "synthetic-room-a07"
PCM = b"\x00\x01" * 1600
MARKER = "Вымышленная тестовая реплика"


class SlowEngine:
    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()

    def load(self):
        pass

    def transcribe(self, pcm):
        assert len(pcm) <= 6 * 32000
        self.started.set()
        try:
            if not self.release.wait(timeout=10):
                raise TimeoutError
            return MARKER
        finally:
            self.finished.set()


class AudioTests(unittest.TestCase):
    @patch.dict(os.environ, {
        "TELEMED_SECRET": SYNTHETIC_SECRET,
        "AUDIO_SEGMENT_SECONDS": "6",
        "AUDIO_STT_QUEUE": "1",
        "AUDIO_STT_ROOM_QUEUE": "2",
        "FINALIZE_TIMEOUT_SECONDS": "1",
    })
    def test_slow_stt_relay_and_deadline(self):
        slow_stt_relay_and_deadline()


def slow_stt_relay_and_deadline():
    current = {
        "room_id": ROOM,
        "state": "active",
        "created_at_ms": wall_ms(),
        "active_until_ms": wall_ms() + 60_000,
        "expires_at_ms": wall_ms() + 70_000,
        "ended_at_ms": None,
    }
    engine = SlowEngine()
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=dict(current)))
    app = create_app(lambda: engine, transport)
    doctor_token = issue_token(SYNTHETIC_SECRET, ROOM, "doctor", int(time.time()) + 70)
    patient_token = issue_token(SYNTHETIC_SECRET, ROOM, "patient", int(time.time()) + 70)
    auth = {"Authorization": f"Bearer {doctor_token}"}
    transcript = f"/api/rooms/{ROOM}/transcript"
    internal = {"X-Internal-Token": SYNTHETIC_SECRET}

    try:
        with TestClient(app) as client:
            for _ in range(50):
                if client.get("/readyz").status_code == 200:
                    break
                time.sleep(0.01)
            else:
                raise AssertionError("Test engine did not become ready")
            with client.websocket_connect("/ws/audio") as doctor:
                doctor.send_json({"type": "auth", "token": doctor_token})
                assert doctor.receive_json()["role"] == "doctor"
                with client.websocket_connect("/ws/audio") as patient:
                    patient.send_json({"type": "auth", "token": patient_token})
                    assert patient.receive_json()["role"] == "patient"
                    for _ in range(60):
                        doctor.send_bytes(PCM)
                        assert patient.receive_bytes() == PCM
                    assert engine.started.wait(timeout=2)
                    assert not engine.finished.is_set()
                    # Исчерпываем покомнатный и общий лимиты, пока сегмент висит в STT.
                    for _ in range(125):
                        doctor.send_bytes(PCM)
                        assert patient.receive_bytes() == PCM
                    patient.send_bytes(PCM)
                    assert doctor.receive_bytes() == PCM
                    assert not engine.finished.is_set()
                    status = client.get(transcript, headers=auth).json()
                    assert status["queued_segments"] == status["max_queue_depth"] == 1
                    assert status["dropped_segments"] == 1
                    current.update(state="ending", ended_at_ms=wall_ms())
                    endpoint = f"/internal/rooms/{ROOM}/finalize"
                    result = client.post(endpoint, headers=internal)
                    assert result.json() == {"finalization": "processing"}
                    assert doctor.receive_json() == patient.receive_json() == {"type": "ended"}
                    assert client.get(transcript + ".txt", headers=auth).status_code == 409
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        result = client.post(endpoint, headers=internal).json()
                        if result["finalization"] == "incomplete":
                            break
                        time.sleep(0.02)
                    else:
                        raise AssertionError("Finalization did not stop at deadline")
                    assert not engine.finished.is_set()
                    engine.release.set()
                    assert engine.finished.wait(timeout=2)
                    status = client.get(transcript, headers=auth).json()
                    assert status["status"] == "incomplete"
                    assert status["dropped_segments"] >= 3
                    assert status["queued_segments"] == 0
                    assert status["entries"] == []
                    document = client.get(transcript + ".txt", headers=auth)
                    assert document.status_code == 200
                    assert MARKER not in document.text
    finally:
        engine.release.set()
