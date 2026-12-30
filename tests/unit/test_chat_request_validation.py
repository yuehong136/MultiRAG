import pytest

from api.utils.chat_request_validation import validate_chat_messages


def test_validate_chat_messages_accepts_valid_messages():
    messages = [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "你好"},
    ]

    assert validate_chat_messages(messages) == messages


def test_validate_chat_messages_rejects_missing_content():
    with pytest.raises(ValueError, match=r"messages\[0\] is missing required field 'content'"):
        validate_chat_messages([{"role": "user"}])


def test_validate_chat_messages_rejects_non_string_content():
    with pytest.raises(ValueError, match=r"messages\[0\]\.content must be a string"):
        validate_chat_messages([{"role": "user", "content": {"text": "你好"}}])


@pytest.mark.parametrize("mode", ["enabled", "disabled", "default"])
def test_session_thinking_is_explicit_only_on_request(mode: str) -> None:
    from api.apps.restful_apis.chat_api import SessionCompletionRequest

    options = SessionCompletionRequest(question="Hello", thinking=mode, reasoning=0)
    assert options.model_dump(exclude_unset=True) == {"question": "Hello", "thinking": mode, "reasoning": 0}
    assert "thinking" not in SessionCompletionRequest(question="Hello").model_dump(exclude_unset=True)


@pytest.mark.parametrize("value", [True, False, 0, 1, None, "", "enable", "DEFAULT", " enabled", {"type": "enabled"}])
def test_session_thinking_rejects_non_modes(value: object) -> None:
    from pydantic import ValidationError

    from api.apps.restful_apis.chat_api import SessionCompletionRequest

    with pytest.raises(ValidationError, match="thinking"):
        SessionCompletionRequest.model_validate({"question": "Hello", "thinking": value})
