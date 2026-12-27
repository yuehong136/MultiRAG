"""User-entered values must survive an Agent pause and resolve in downstream templates."""

import json
import re

import pytest

from agent.canvas import Canvas
from agent.component.base import ComponentBase
from core.utils.redis_conn import REDIS_CONN
from tests.support.canvas_path_reset import paused_dsl


async def test_user_fill_up_underscored_id_survives_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    dsl = json.dumps(paused_dsl()).replace("UserFillUp:first", "userfillup_abc")
    first = Canvas(dsl, tenant_id="owner")
    try:
        events = [event async for event in first.run(query="request")]
        assert events[-1]["event"] == "user_inputs"
        assert first.path == ["userfillup_abc"]
        saved = str(first)
    finally:
        first._thread_pool.shutdown(wait=True)

    resumed = Canvas(saved, tenant_id="owner")
    try:
        message = resumed.get_component_obj("Message:approved")
        assert list(message.iter_variable_references()) == ["Message:draft@content", "userfillup_abc@approval"]
        events = [event async for event in resumed.run(query="confirm", inputs={"approval": {"value": "yes"}})]
        assert "".join(event["data"]["content"] for event in events if event["event"] == "message") == "Draft:request/yes"
        assert events[-1]["event"] == "user_inputs"
        assert events[-1]["data"]["tips"] == "Deliver Draft:request/yes"
        assert resumed.get_value_with_variable("Choice: {userfillup_abc@approval} {line}") == "Choice: yes {line}"
        assert resumed.get_value_with_variable("Choice: {{ userfillup_abc@approval }} {line}") == "Choice: yes {line}"
    finally:
        resumed._thread_pool.shutdown(wait=True)


def test_reference_forms_preserve_literal_text_and_substitute_only_once() -> None:
    template = "Repeat: {userfillup_abc@line} {{Retrieval:KB_search@content@text}} {sys.query} {env.lang} {line} {userfillup_abc@line}"
    values = {"userfillup_abc@line": "answer", "Retrieval:KB_search@content@text": "source", "sys.query": "query", "env.lang": "en"}
    pattern = ComponentBase.variable_ref_patt_re
    assert pattern.pattern == ComponentBase.variable_ref_patt
    assert pattern.flags & (re.IGNORECASE | re.DOTALL) == re.IGNORECASE | re.DOTALL
    assert pattern.findall(template) == [*values, "userfillup_abc@line"]
    assert ComponentBase.string_format(template, values) == "Repeat: answer source query en {line} answer"
    assert ComponentBase.string_format(" { {userfillup_abc@line} } {item} {index} {result} ", {"userfillup_abc@line": "{item}", "item": "x", "index": 0, "result": None}) == " {item} x 0  "
    assert ComponentBase.string_format("{env.lang} {{env.other}}", values) == "en {{env.other}}"
    assert ComponentBase.string_format("{{ Retrieval:KB_search@content@text }} {{ item }}", {**values, "item": "{sys.query}"}) == "source {sys.query}"


@pytest.mark.parametrize(
    ("prompt", "override", "expected"),
    [
        (None, "", "{sys.query}"),
        (None, "Order", "Order"),
        ("This is the order you need to send to the agent.", "", "{sys.query}"),
        ("", "", "Current form {UserFillUp:age@years}"),
        ("Ask {sys.query}", "ignored", "Ask {sys.query}"),
    ],
)
@pytest.mark.parametrize("window", [None, 0, 7])
def test_agent_editor_prompts_keep_defaults_and_explicit_values(prompt: str | None, override: str, expected: str, window: int | None) -> None:
    from agent.component.agent_with_tools import AgentParam

    params = AgentParam()
    params.update(
        {
            "llm_id": "fixture",
            "sys_prompt": "Current form {UserFillUp:age@years}",
            "user_prompt": override,
            "prompts": [] if prompt is None else [{"role": "user", "content": prompt}],
            **({"message_history_window_size": window} if window is not None else {}),
        }
    )
    params.check()
    assert params.prompts == [{"role": "user", "content": expected}]
    assert params.message_history_window_size == (13 if window is None else window)
    assert params.max_rounds == 5
