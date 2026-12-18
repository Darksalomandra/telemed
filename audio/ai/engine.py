"""Однопоточный интерфейс pipeline к локальному faster-whisper."""

import logging
import os
import re
from pathlib import Path

import numpy as np
from faster_whisper import WhisperModel
from huggingface_hub import snapshot_download
from huggingface_hub.errors import LocalEntryNotFoundError

from audio.ai.redaction import default_redactor, redact
from common.config import integer

TINY_REVISION = "d90ca5fe260221311c53c58e660288d3deb8d356"
SAMPLE_RATE = 16000
SUPPORTED_MODELS = {"tiny", "base", "small", "medium", "large-v2", "large-v3"}
REQUIRED_FILES = ("config.json", "model.bin", "tokenizer.json")
VOCABULARIES = ("vocabulary.txt", "vocabulary.json")


def _model_snapshot(name: str, revision: str) -> str:
    options = {
        "repo_id": f"Systran/faster-whisper-{name}",
        "revision": revision,
        "allow_patterns": [*REQUIRED_FILES, *VOCABULARIES, "preprocessor_config.json"],
        "token": False,
    }
    try:
        local = Path(snapshot_download(local_files_only=True, **options))
    except LocalEntryNotFoundError:
        pass
    else:
        complete = all((local / entry).is_file() for entry in REQUIRED_FILES)
        if complete and any((local / entry).is_file() for entry in VOCABULARIES):
            return str(local)
    return snapshot_download(**options)


class Engine:
    """Вызывать load и transcribe последовательно в рабочем потоке STT."""

    def __init__(self) -> None:
        self._model: WhisperModel | None = None

    def load(self) -> None:
        if self._model is not None:
            return

        name = os.getenv("WHISPER_MODEL", "tiny")
        revision = os.getenv("WHISPER_MODEL_REVISION", TINY_REVISION if name == "tiny" else "")
        if name not in SUPPORTED_MODELS or not re.fullmatch(r"[a-f0-9]{40}", revision):
            raise ValueError("Invalid Whisper model or revision")
        threads = integer("WHISPER_CPU_THREADS", 2, 1, 8)
        path = _model_snapshot(name, revision)
        default_redactor()
        logging.getLogger("faster_whisper").setLevel(logging.WARNING)
        self._model = WhisperModel(
            path,
            device="cpu",
            compute_type="int8",
            cpu_threads=threads,
            num_workers=1,
            local_files_only=True,
        )

    def transcribe(self, pcm: bytes) -> str:
        return redact(self._recognize(pcm))

    def _recognize(self, pcm: bytes) -> str:
        if self._model is None:
            raise RuntimeError("Whisper is unavailable")
        if len(pcm) % 2:
            raise ValueError("Expected little-endian PCM16")
        if not pcm:
            return ""
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
        segments, _ = self._model.transcribe(
            samples,
            language="ru",
            beam_size=3,
            temperature=0,
            condition_on_previous_text=False,
            without_timestamps=True,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 500, "min_speech_duration_ms": 160},
        )
        return " ".join(segment.text.strip() for segment in segments if segment.text.strip())
