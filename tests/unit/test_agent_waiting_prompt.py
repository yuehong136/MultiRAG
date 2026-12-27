"""Pause prompts are rendered against the active form, never prior output."""

import json
from typing import Any

import pytest

from agent.canvas import Canvas
from core.utils.redis_conn import REDIS_CONN
from tests.support.canvas_path_reset import paused_dsl


@pytest.mark.parametrize("enabled", [True, False])
async def test_waiting_prompt_is_fresh_literal_and_missing_values_are_empty(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    dsl = paused_dsl()
    name = "UserFillUp:first"
    params = dsl["components"][name]["obj"]["params"]
    template = "Check {{ Message:draft@content }} / {sys.query}"
    params.update(tips=template, enable_tips=enabled, outputs={"tips": {"type": "string", "value": "stale"}})
    source = json.dumps(dsl)
    first = Canvas(source, tenant_id="owner")
    literal = r"path\one\1 {sys.query}"
    try:
        events = [event async for event in first.run(query=literal)]
        assert events[-1]["event"] == "user_inputs"
        assert events[-1]["data"]["tips"] == (f"Check Draft:{literal} / {literal}" if enabled else "")
        form = first.get_component_obj(name)
        assert form.output("tips") == events[-1]["data"]["tips"]
        first.get_component_obj("Message:draft").set_output("content", None)
        form.prepare_form()
        assert form.output("tips") == (f"Check  / {literal}" if enabled else "")
        saved = str(first)
    finally:
        first._thread_pool.shutdown(wait=True)

    restored = Canvas(saved, tenant_id="owner")
    try:
        draft = restored.get_component_obj("Message:draft")
        form = restored.get_component_obj(name)
        for content in ["second", "third"]:
            draft.set_output("content", content)
            form.prepare_form()
            assert form.output("tips") == (f"Check {content} / {literal}" if enabled else "")
            assert form.get_param("tips") == template
    finally:
        restored._thread_pool.shutdown(wait=True)


async def test_restored_agent_form_waits_for_the_next_saved_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    dsl = paused_dsl()
    dsl["components"]["UserFillUp:second"]["obj"]["params"]["tips"] = "Deliver {{ UserFillUp:first@approval }} for {Message:draft@content}"
    source = json.dumps(dsl)
    for query, inputs, expected in [
        ("initial", {}, "Approve Draft:initial"),
        ("resume", {"approval": {"value": "approved"}}, "Deliver approved for Draft:initial"),
    ]:
        canvas = Canvas(source, tenant_id="owner")
        try:
            events: list[dict[str, Any]] = [event async for event in canvas.run(query=query, inputs=inputs)]
            assert events[-1]["event"] == "user_inputs"
            assert events[-1]["data"]["tips"] == expected
            source = str(canvas)
        finally:
            canvas._thread_pool.shutdown(wait=True)
