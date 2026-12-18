"""A05/A06. Генерация вымышленного аудио и проверка без записи расшифровки."""

import io
import json
import re
import subprocess
import wave

import numpy as np

from audio.ai.engine import Engine, SAMPLE_RATE
from audio.ai.redaction import redact

# Синтетическая фраза. Имя выбрано для испытания, оно не связано с пациентом.
PHRASE = "Добрый день. Меня зовут Анна."
IDENTIFIER = re.compile(r"\bанна\b", re.IGNORECASE)
IDENTIFIER_PART = IDENTIFIER
CONTROL = re.compile(r"\bдень\b", re.IGNORECASE)


def synthetic_pcm() -> bytes:
    process = subprocess.run(
        ["espeak-ng", "--stdout", "-D", "-v", "ru+f2", "-s", "150", PHRASE],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=True,
    )
    with wave.open(io.BytesIO(process.stdout), "rb") as wav:
        if wav.getsampwidth() != 2 or wav.getnchannels() != 1:
            raise ValueError("Unexpected synthetic WAV format")
        rate = wav.getframerate()
        pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
    output_count = round(len(pcm) * SAMPLE_RATE / rate)
    samples = np.interp(np.arange(output_count) * rate / SAMPLE_RATE, np.arange(len(pcm)), pcm)
    output = samples.astype("<i2").tobytes()
    # Передача в WebSocket кадрами по 20 мс без усечения последнего звука.
    return output + bytes((-len(output)) % 640)


def proof(engine: Engine, pcm: bytes) -> dict[str, bool]:
    raw = engine._recognize(pcm)
    cleaned = redact(raw)
    return {
        "russian_control_word_recognized": bool(CONTROL.search(raw)),
        "synthetic_name_recognized_before_redaction": bool(IDENTIFIER.search(raw)),
        "name_mask_present_after_redaction": "[ФИО]" in cleaned,
        "synthetic_name_absent_after_redaction": not IDENTIFIER_PART.search(cleaned),
    }


if __name__ == "__main__":
    recognizer = Engine()
    recognizer.load()
    observed = proof(recognizer, synthetic_pcm())
    print(json.dumps(observed), flush=True)
    raise SystemExit(0 if all(observed.values()) else 1)
