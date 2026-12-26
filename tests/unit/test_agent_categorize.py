"""Categorize separates instructions from current and bounded conversation data."""

import json
from typing import Any

import pytest

from agent.canvas import Canvas
from agent.component.categorize import Categorize, CategorizeParam
from tests.support.canvas_path_reset import paused_dsl


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ("CAT", "Cat"),
        ("Category: Catalogue", "Catalogue"),
        ('{"category_name":"Cat"}', "Cat"),
        ('{"category":"Catalogue"}', "Catalogue"),
        ("A category containing Cat", "Fallback"),
        ("{broken", "Fallback"),
        ('{"category":"unknown"}', "Fallback"),
    ],
)
def test_category_selection_only_accepts_a_configured_label(response: str, expected: str) -> None:
    params = CategorizeParam()
    params.category_description = {name: {"to": [name]} for name in ("Cat", "Catalogue", "Fallback")}
    params.update_prompt()
    assert 'Use "Other"' not in params.sys_prompt
    assert params.select_category(response) == expected
    params.default_category = "Cat"
    assert params.select_category("unrelated") == "Cat"
    params.default_category = "unknown"
    with pytest.raises(ValueError, match="Default category"):
        params.check()


@pytest.mark.parametrize("window", [0, 1, 2, 3])
async def test_classification_debug_and_history_are_isolated(window: int, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    dsl = paused_dsl()
    dsl["history"] = [["user", "old"], ["assistant", {"content": "prior answer"}], ["user", "stale"]]
    canvas = Canvas(json.dumps(dsl), tenant_id="test")
    requests: list[tuple[str, str]] = []

    class Model:
        async def async_chat(self, system: str, history: list[dict[str, str]], config: dict[str, Any]) -> str:
            requests.append((system, history[-1]["content"]))
            return "Support"

    model = Model()
    monkeypatch.setattr(Categorize, "_load_chat_model", lambda self: (model, None))
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    params = CategorizeParam()
    params.query = "source@question"
    params.message_history_window_size = window
    params.category_description = {"Support": {"to": ["first", "second"], "description": "customer service", "examples": ["help\nme", ""]}, "Other": {"to": ["fallback"]}}
    component = Categorize(canvas, "Categorize:test", params)
    try:
        assert component.get_input_form() == {"query": {"type": "line", "name": "Query"}}
        with caplog.at_level("INFO"):
            await component._invoke_async(query="private\nvalue")
        system, user = requests.pop()
        assert "customer service" in system and 'USER: "help    me" -> Support' in system and 'Use "Other"' in system
        assert 'USER: "privatevalue"' in user and "stale" not in user and "Support" not in user
        assert ('ASSISTANT: "prior answer"' in user) == (window >= 2)
        assert ('USER: "old"' in user) == (window >= 3)
        assert "privatevalue" not in caplog.text and canvas.history == dsl["history"]
        assert component.output("category_name") == "Support"
        assert component.output("_next") == ["first", "second"]
        component.output("_next").clear()
        assert params.category_description["Support"]["to"] == ["first", "second"]
    finally:
        canvas._thread_pool.shutdown(wait=True)
