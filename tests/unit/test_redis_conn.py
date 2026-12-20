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


def test_bulk_read_preserves_misses_and_claim_is_atomic(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    client = Mock()
    client.mget.return_value = [b"one", None, b"one"]
    client.set.side_effect = [True, None]
    monkeypatch.setattr(REDIS_CONN, "REDIS", client)
    assert REDIS_CONN.mget(["one", "two", "one"]) == [b"one", None, b"one"]
    client.mget.assert_called_once_with(["one", "two", "one"])
    assert REDIS_CONN.set_if_absent("job", "worker", exp=120)
    assert not REDIS_CONN.set_if_absent("job", "other", exp=120)
    assert client.set.call_args.kwargs["nx"] is True


def test_repeated_canvas_cancel_keeps_existing_nonce(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock

    from agent.canvas import Canvas

    client = Mock()
    client.set.return_value = None
    client.exists.return_value = 1
    monkeypatch.setattr(REDIS_CONN, "REDIS", client)
    assert Canvas.cancel_task(SimpleNamespace(task_id="attempt"))
    client.set.assert_called_once_with("attempt-cancel", "x", ex=3600, nx=True)
    client.exists.assert_called_once_with("attempt-cancel")
