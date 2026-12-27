"""Server-owned dialog dates are bound only in system instructions."""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.orm import Session

from api.db.services import dialog_service


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("mode", ["chat", "image2text"])
async def test_solo_date_is_server_time_and_leaves_content_untouched(db: Session, monkeypatch: pytest.MonkeyPatch, stream: bool, mode: str) -> None:
    records: list[str] = []

    def check(system: str, messages: list[dict[str, Any]], **opts: Any) -> None:
        assert messages[-1]["content"] == "Ask {date}file {date}"
        assert bool(opts.get("images")) == (mode == "image2text")
        stamp = system[4:23]
        assert system == "Now " + stamp + " / " + stamp + " {other}"
        assert abs((datetime.now(UTC) - datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)).total_seconds()) < 10
        records.append(system)

    class Chat:
        def chat(self, system: str, messages: list[dict[str, Any]], config: dict[str, Any], **opts: Any) -> str:
            check(system, messages, **opts)
            return "answer"

        def chat_streamly(self, *args: Any, **kwargs: Any) -> Iterator[str]:
            yield self.chat(*args, **kwargs)

        async def async_chat(self, *args: Any, **kwargs: Any) -> str:
            return self.chat(*args, **kwargs)

        async def async_chat_streamly_delta(self, *args: Any, **kwargs: Any) -> AsyncIterator[str]:
            yield self.chat(*args, **kwargs)

    monkeypatch.setattr(dialog_service, "_resolve_dialog_primary_model_config", lambda *_: {"mdl_type": mode})
    monkeypatch.setattr(dialog_service, "LLMBundle", lambda *a, **kw: Chat())
    monkeypatch.setattr(dialog_service, "split_file_attachments", lambda files, raw=False: (["file {date}"], ["image"] if raw else []))
    prompt = "Now {date} / {date} {other}"
    dialog = SimpleNamespace(tenant_id="tenant", llm_setting={}, prompt_config={"system": prompt})
    messages = [{"role": "user", "content": "Ask {date}", "files": [{}]}]
    assert list(dialog_service.chat_solo(db, dialog, messages, stream))
    assert [row async for row in dialog_service.async_chat_solo(db, dialog, messages, stream)]
    assert len(records) == 2 and dialog.prompt_config["system"] == prompt
    assert messages[0]["content"] == "Ask {date}"
