"""A zero history window classifies only the current query."""

import json
from typing import Any

import pytest

from agent.canvas import Canvas
from agent.component.categorize import Categorize, CategorizeParam
from tests.support.canvas_path_reset import paused_dsl


@pytest.mark.parametrize("window", [0, 1, 13])
def test_categorize_accepts_nonnegative_history_window(window: int) -> None:
    param = CategorizeParam()
    param.category_description = {"Other": {"to": ["Message:answer"]}}
    param.message_history_window_size = window
    param.check()


@pytest.mark.parametrize("window", [-1, 0.0, "0", None, False, True])
def test_categorize_rejects_invalid_history_window(window: Any) -> None:
    param = CategorizeParam()
    param.message_history_window_size = window
    with pytest.raises(ValueError, match="non-negative integer"):
        param.check()


async def test_zero_window_omits_saved_history_and_uses_current_query(monkeypatch: pytest.MonkeyPatch) -> None:
    dsl = paused_dsl()
    dsl["history"] = [["user", "private old question"], ["assistant", {"content": "private old answer"}]]
    dsl["globals"] = {"sys.history": ["private saved history"], "sys.query": "current question"}
    canvas = Canvas(json.dumps(dsl), tenant_id="unit-owner")
    prompts: list[str] = []

    class Model:
        async def async_chat(self, system: str, history: list[dict[str, str]], config: dict[str, Any]) -> str:
            prompts.append(history[0]["content"])
            return "Other"

    model = Model()
    monkeypatch.setattr("agent.component.categorize.Categorize._load_chat_model", lambda self: (model, None))
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    param = CategorizeParam()
    param.message_history_window_size = 0
    param.category_description = {"Other": {"to": ["Message:answer"]}}
    component = Categorize(canvas, "Categorize:test", param)
    try:
        assert canvas.get_history(0) == []
        assert canvas.get_history(1) == [{"role": "user", "content": "private old question"}, {"role": "assistant", "content": "private old answer"}]
        await component._invoke_async()
        assert len(prompts) == 1 and "current question" in prompts[0]
        assert "private" not in prompts[0]
        assert canvas.history == dsl["history"] and canvas.globals["sys.history"] == ["private saved history"]
        assert component.output("category_name") == "Other"
    finally:
        canvas._thread_pool.shutdown(wait=True)


@pytest.mark.parametrize(
    ("window", "prior"),
    [
        (None, ["again", "earlier answer"]),
        (0, []),
        (1, ["earlier answer"]),
        (12, ["again", "earlier answer"]),
    ],
)
def test_agent_uses_prior_history_and_current_prompt_once(monkeypatch: pytest.MonkeyPatch, window: int | None, prior: list[str]) -> None:
    from agent.component.agent_with_tools import Agent

    params: dict[str, Any] = {"llm_id": "fixture", "sys_prompt": "system", "prompts": [{"role": "user", "content": "new {sys.query}"}]}
    if window is not None:
        params["message_history_window_size"] = window
    dsl = {
        "history": [["user", "again"], ["assistant", {"content": "earlier answer"}], ["user", "again"]],
        "retrieval": [],
        "components": {"Agent:test": {"obj": {"component_name": "Agent", "params": params}, "downstream": [], "upstream": []}},
        "globals": {"sys.query": "again"},
    }
    monkeypatch.setattr(Agent, "_load_chat_model", lambda self: (None, None))
    canvas = Canvas(json.dumps(dsl), tenant_id="unit-owner")
    try:
        agent = canvas.get_component_obj("Agent:test")
        assert isinstance(agent, Agent) and agent._param.message_history_window_size == (13 if window is None else window)
        system, messages, _ = agent._prepare_prompt_variables()
        assert system == "system"
        assert [m["content"] for m in messages] == [*prior, "new again"]
        assert canvas.history == dsl["history"]
        canvas.history = [["user", "unanswered"], ["user", "again"]]
        assert agent._prepare_prompt_variables()[1] == [{"role": "user", "content": "new again"}]
    finally:
        canvas._thread_pool.shutdown(wait=True)
