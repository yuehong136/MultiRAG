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
        "created": 1234567890,
        "system_fingerprint": "",
        "usage": None,
        "choices": [{"delta": {"content": "part", "role": "assistant", "function_call": None, "tool_calls": None}, "logprobs": None, "finish_reason": None, "index": 0}],
    }
    assert api_utils.get_data_openai(created=0, stream=True)["created"] == 0
    terminal = api_utils.get_data_openai(prompt_tokens=3, completion_tokens=5, finish_reason="stop", stream=True)
    assert terminal["usage"] == {
        "prompt_tokens": 3,
        "completion_tokens": 5,
        "total_tokens": 8,
        "completion_tokens_details": {"reasoning_tokens": 0, "accepted_prediction_tokens": 0, "rejected_prediction_tokens": 0},
    }
    assert terminal["choices"][0]["finish_reason"] == "stop"
