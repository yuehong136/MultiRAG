import pytest

from core.utils.redis_conn import REDIS_CONN


def test_zcard_returns_cardinality(monkeypatch):
    class FakeRedis:
        def zcard(self, key: str) -> int:
            assert key == "queue"
            return 3

    monkeypatch.setattr(REDIS_CONN, "REDIS", FakeRedis())

    assert REDIS_CONN.zcard("queue") == 3


def test_zcard_reconnects_and_returns_zero_on_error(monkeypatch):
    class FailingRedis:
        def zcard(self, key: str) -> int:
            raise RuntimeError(key)

    reopened: list[bool] = []
    monkeypatch.setattr(REDIS_CONN, "REDIS", FailingRedis())
    monkeypatch.setattr(REDIS_CONN, "__open__", lambda: reopened.append(True))

    assert REDIS_CONN.zcard("queue") == 0
    assert reopened == [True]


def test_failed_read_does_not_log_key_or_driver_message(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    class Unavailable:
        def get(self, key: str) -> None:
            raise RuntimeError(f"backend message {key}")

    monkeypatch.setattr(REDIS_CONN, "REDIS", Unavailable())
    monkeypatch.setattr(REDIS_CONN, "__open__", lambda: None)
    assert REDIS_CONN.get("private-session") is None
    assert "RedisDB.get failed (RuntimeError)" in caplog.text
    assert "private-session" not in caplog.text and "backend message" not in caplog.text
