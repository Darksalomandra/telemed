"""Общие проверки конфигурации служб."""

import os


def integer(name: str, default: int, minimum: int, maximum: int) -> int:
    value = int(os.getenv(name, str(default)))
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be in [{minimum}, {maximum}]")
    return value


def secret(name: str = "TELEMED_SECRET") -> str:
    value = os.getenv(name, "")
    if len(value.encode()) < 32 or value.startswith("change-me"):
        raise ValueError(f"{name} must be a random secret of at least 32 bytes")
    return value
