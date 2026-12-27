"""Wiki planner batching, model budgets, verified updates and cache boundaries."""

import asyncio
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from core.advanced_rag.knowlege_compile import wiki
from core.utils.compilation_store import CompilationStore

Row = dict[str, Any]


def _page(slug: str, **overrides: Any) -> Row:
    return {"slug": slug, "page_type": slug.partition("/")[0], "title": slug, "topic": "Science", "action": "CREATE", **overrides}


async def _plan(count: int, *, concepts: int = 0, model: Any = None, target: int = 60) -> Row:
    return await wiki._wiki_planning_call(
        [{"name": f"E{i}", "mention_count": count - i} for i in reversed(range(count))],
        [{"term": f"C{i}", "mention_count": concepts - i} for i in range(concepts)],
        ["Stars"],
        {"E0": {"action": "UPDATE", "page_slug": "entity/existing"}, "outside": {"action": "UPDATE", "page_slug": "entity/other"}},
        model or SimpleNamespace(),
        "Atlas",
        "Planets",
        target,
        5,
    )


@pytest.mark.parametrize(("entities", "concepts"), [(40, 0), (41, 0), (201, 204)])
async def test_bounded_sorted_batches_filter_matches_and_merge_in_order(monkeypatch: pytest.MonkeyPatch, entities: int, concepts: int) -> None:
    active = peak = 0
    prompts: list[list[str]] = []
    resume = asyncio.Event()

    async def call(system: str, prompt: str, model: Any, *, gen_conf: Row) -> Row:
        nonlocal active, peak
        assert system == wiki.WIKI_PLAN_PLANNING_SYSTEM
        assert "entity/other" not in prompt and "Stars" in prompt
        names = re.findall(r"^  - ([CE]\d+) \(", prompt, re.M)
        first = names[0]
        assert ("entity/existing" in prompt) == (first == "E0")
        prompts.append(names)
        active += 1
        peak = max(peak, active)
        try:
            if len(prompts) == (entities + concepts + 39) // 40:
                resume.set()
            if first == "E0":
                await resume.wait()
            await asyncio.sleep(0)
            return {
                "pages": [
                    _page("entity/existing", action="UPDATE", title=first),
                    _page("topic/shared", title=first),
                    _page("concept/" + first.lower()),
                ]
            }
        finally:
            active -= 1

    monkeypatch.setattr(wiki, "gen_json", call)
    plan = await _plan(entities, concepts=concepts)
    names = [f"E{i}" for i in range(entities)] + [f"C{i}" for i in range(concepts)]
    assert prompts == [names[i : i + 40] for i in range(0, len(names), 40)]
    assert peak == min(4, len(prompts)) and active == 0
    assert [p["slug"] for p in plan["pages"]] == ["entity/existing", "topic/shared", *("concept/" + n.lower() for n in names[::40])]
    assert plan["pages"][1]["title"] == "E0"
    assert plan["estimated_page_count"] == 2 + len(prompts)


@pytest.mark.parametrize(("length", "name", "tokens", "expected"), [(1024, "qwen3", 1024, 16), (None, "deepseek-v4", 3276, 62), (65536, "other", 4096, 80)])
async def test_model_budget_is_enforced_in_prompt_and_returned_pages(monkeypatch: pytest.MonkeyPatch, length: int | None, name: str, tokens: int, expected: int) -> None:
    model = SimpleNamespace(model_config={"llm_name": name})
    if length is not None:
        model.max_length = length
    call = AsyncMock(return_value={"pages": [_page(f"entity/e{i}") for i in range(100)], "estimated_page_count": 1000})
    monkeypatch.setattr(wiki, "gen_json", call)
    plan = await _plan(40, model=model)
    assert len(plan["pages"]) == plan["estimated_page_count"] == expected
    assert f"no more than {expected} page objects" in call.await_args.args[1]
    options = call.await_args.kwargs["gen_conf"]
    assert options["max_tokens"] == tokens and options["temperature"] == 0.1
    if name == "qwen3":
        assert options["enable_thinking"] is False
    if name == "deepseek-v4":
        assert options["extra_body"] == {"thinking": {"type": "disabled"}}
    assert model.model_config == {"llm_name": name}


async def test_unsupported_or_incomplete_pages_are_never_approved(monkeypatch: pytest.MonkeyPatch) -> None:
    good = _page("concept/blue-planet")
    pages = [None, 1, "abc", {}, _page("entity/other", action="UPDATE"), _page("entity/existing", action="UPDATE")]
    for key, value in [
        ("action", "delete"),
        ("action", []),
        ("title", 1),
        ("title", " "),
        ("slug", "topic/double--dash"),
        ("slug", "concept/../planet"),
        ("slug", ["bad"]),
        ("slug", "concept/Camel"),
        ("page_type", "entity"),
        ("page_type", []),
        ("page_type", "other"),
        ("topic", None),
        ("topic", " "),
    ]:
        pages.append({**good, key: value})
    pages += [good, good]
    monkeypatch.setattr(wiki, "gen_json", AsyncMock(return_value={"pages": pages}))
    plan = await _plan(1, target=1)
    assert plan["pages"] == [_page("entity/existing", action="UPDATE"), good]
    assert plan["estimated_page_count"] == 2


@pytest.mark.parametrize("case", ["timeout", "malformed", "cancelled"])
async def test_failed_batch_drains_sibling_without_approving_partial_plan(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    finished = asyncio.Event()

    async def fail(system: str, prompt: str, *_: Any, **__: Any) -> Any:
        if "E0 (" in prompt:
            try:
                await asyncio.Event().wait()
            finally:
                finished.set()
        if case == "timeout":
            raise TimeoutError
        if case == "cancelled":
            raise asyncio.CancelledError
        return ["bad"]

    monkeypatch.setattr(wiki, "gen_json", fail)
    with pytest.raises({"timeout": TimeoutError, "malformed": ValueError, "cancelled": asyncio.CancelledError}[case]):
        await _plan(41)
    assert finished.is_set()


async def test_reuse_revalidates_old_plans_and_preserves_correct_count() -> None:
    good = _page("entity/blue")
    store = CompilationStore("t", "kb", [], [])
    with store.activate():
        for pages in [[{**good, "topic": ""}], [{**good, "action": "UPDATE"}], [good, good], [good, None]]:
            await wiki._wiki_persist_plan({"pages": pages}, "t", "kb", input_hash="same")
            assert await wiki._wiki_load_plan_resume("t", "kb") is None
        old = {"pages": [good], "_entities": [{}] * 201, "estimated_page_count": 40}
        await wiki._wiki_persist_plan(old, "t", "kb", input_hash="same")
        assert await wiki._wiki_load_plan_resume("t", "kb") is None
        await wiki._wiki_persist_plan({**old, "_batch_size": 40}, "t", "kb", input_hash="same")
        cached = await wiki._wiki_load_plan_resume("t", "kb")
        assert cached and cached[1] == "same" and cached[0]["estimated_page_count"] == 1
