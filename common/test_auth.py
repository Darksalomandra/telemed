import pytest

from common.auth import bearer_token, issue_token, verify_token
from common.config import integer, secret


def test_distinct_roles_and_expiration():
    key = "test-only" * 5
    room = "synthetic-room-0001"
    doctor = issue_token(key, room, "doctor", 100)
    patient = issue_token(key, room, "patient", 100)
    assert doctor != patient
    first = verify_token(key, doctor, now=99.99)
    second = verify_token(key, patient, now=99.99)
    assert first["room_id"] == second["room_id"] == room
    assert (first["role"], second["role"]) == ("doctor", "patient")
    assert first["jti"] != second["jti"]
    with pytest.raises(ValueError):
        verify_token(key, doctor, now=100)
    with pytest.raises(ValueError):
        verify_token("different" * 5, doctor, now=99)


@pytest.mark.parametrize("header", [None, "Basic fake", "Bearer", "Bearer fake extra"])
def test_invalid_bearer(header):
    with pytest.raises(ValueError):
        bearer_token(header)


def test_config_rejects_bad_values(monkeypatch):
    monkeypatch.setenv("TELEMED_SECRET", "change-me" * 5)
    monkeypatch.setenv("TEST_BOUND", "0")
    with pytest.raises(ValueError):
        secret()
    with pytest.raises(ValueError):
        integer("TEST_BOUND", 1, 1, 10)
