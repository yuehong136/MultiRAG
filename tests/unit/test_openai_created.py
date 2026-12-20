import pytest

from api.utils import api_utils


def test_openai_created_defaults_to_epoch_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_utils.time, "time", lambda: 1234567890.9)
    assert api_utils.get_data_openai()["created"] == 1234567890
    for created in (0, 321):
        assert api_utils.get_data_openai(created=created)["created"] == created
    assert api_utils.get_data_openai(id="id", content="part", stream=True) == {
        "id": "id",
        "object": "chat.completion.chunk",
        "model": None,
        "choices": [{"delta": {"content": "part"}, "finish_reason": None, "index": 0}],
    }
