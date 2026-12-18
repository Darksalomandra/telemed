"""Подключение к стенду Compose через общий сетевой интерфейс gateway."""

import os

import pytest


@pytest.fixture
def base_url() -> str:
    return os.environ.get("TELEMED_BASE_URL", "http://localhost:8080")
