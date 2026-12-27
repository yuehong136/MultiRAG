from typing import Any

import pytest

from core.flow.checkpoint import FlowCheckpoint


class MemoryStore:
    def __init__(self) -> None:
        self.REDIS = self
        self.data: dict[str, str] = {}

    def set(self, key: str, value: str, ttl: int) -> bool:
        assert 0 < ttl <= 86400
        self.data[key] = value
        return True

    def get(self, key: str) -> str | None:
        return self.data.get(key)

    def delete(self, key: str) -> bool:
        self.data.pop(key, None)
        return True


def test_only_lossless_outputs_and_matching_prefix_can_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    store = MemoryStore()
    monkeypatch.setattr("core.flow.checkpoint.REDIS_CONN", store)
    chain = ["File", "Parser", "Tokenizer"]
    scope: list[Any] = ["owner", "kb", "doc", "flow"]
    cp = FlowCheckpoint("task", scope, False)
    cp.save(chain[:1], [{"name": "a.txt"}], {})
    cp.save(chain[:2], [{"name": "a.txt"}, {"image": b"bytes"}], {})
    assert cp.load(chain) == ([{"name": "a.txt"}], {})
    cp.save(chain[:2], [{}, {"text": "a"}], {"template": {"id": "template"}})
    assert cp.load(chain)[1] == {"template": {"id": "template"}}
    assert cp.load(["File", "Compiler", "Tokenizer"]) == ([], {})
    assert not store.data
    cp.save(chain[:1], [{"name": "a.txt"}], {})
    assert FlowCheckpoint("task", ["another", *scope[1:]], False).load(chain) == ([], {})
    assert not store.data


def test_resume_required_fails_closed_without_store(monkeypatch: pytest.MonkeyPatch) -> None:
    store = MemoryStore()
    monkeypatch.setattr("core.flow.checkpoint.REDIS_CONN", store)
    monkeypatch.setattr(store, "REDIS", None)
    with pytest.raises(ConnectionError, match="unavailable"):
        FlowCheckpoint("task", ["owner"], True).load(["File"])
    assert FlowCheckpoint("task", ["owner"], False).load(["File"]) == ([], {})


@pytest.mark.parametrize("required", [True, False])
def test_read_failure_preserves_previous_boundary(monkeypatch: pytest.MonkeyPatch, required: bool) -> None:
    store = MemoryStore()
    monkeypatch.setattr("core.flow.checkpoint.REDIS_CONN", store)
    checkpoint = FlowCheckpoint("task", ["owner"], required)
    chain = ["File", "Parser"]
    checkpoint.save(["File"], [{"name": "first"}], {})

    def unavailable(key: str) -> str | None:
        raise TimeoutError("unavailable")

    with monkeypatch.context() as fault:
        fault.setattr(store, "get", unavailable)
        if required:
            with pytest.raises(ConnectionError, match="unavailable"):
                checkpoint.load(chain)
        else:
            assert checkpoint.load(chain) == ([], {})
    # A recovered connection during the same delivery may not clobber
    # the unread boundary, on either save or terminal cleanup.
    checkpoint.save(["File"], [{"name": "second"}], {})
    checkpoint.clear()
    assert FlowCheckpoint("task", ["owner"], required).load(chain) == ([{"name": "first"}], {})
