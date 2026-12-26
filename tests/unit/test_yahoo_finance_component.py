"""Exercise the registered workflow node with the market provider under local control."""

import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

from agent.canvas import Canvas
from agent.tools import yahoofinance
from core.utils.redis_conn import REDIS_CONN


async def test_yahoo_finance_canvas_node(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def ticker(code: str) -> SimpleNamespace:
        calls.append(code)
        return SimpleNamespace(info={"symbol": code, "regularMarketPrice": 177})

    def search(query: str, **kwargs: Any) -> SimpleNamespace:
        assert query == "AAPL"
        return SimpleNamespace(quotes=[], news=[])

    monkeypatch.setattr(yahoofinance.yf, "Search", search)
    monkeypatch.setattr(yahoofinance.yf, "Ticker", ticker)
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    component = "YahooFinance:quote"
    nodes = {
        "begin": {"obj": {"component_name": "Begin", "params": {"prologue": ""}}, "upstream": [], "downstream": [component]},
        component: {"obj": {"component_name": "YahooFinance", "params": {"stock_code": "sys.query", "news": False, "max_retries": 0}}, "upstream": ["begin"], "downstream": []},
    }
    canvas = Canvas(json.dumps({"components": nodes, "path": [], "history": [], "retrieval": []}), tenant_id="unit-owner")
    try:
        assert canvas.get_component_input_form(component) == {"stock_code": {"type": "line", "name": "Stock code/Company name"}}
        events = [event async for event in canvas.run(query=" AAPL ")]
        assert events[-1]["event"] == "workflow_finished" and not canvas.error
        node = canvas.get_component_obj(component)
        assert calls == ["AAPL"] and "AAPL" in node.output("report")
        await node.invoke_async(stock_code=" ")
        assert node.output("_ERROR") == "stock_code is required" and node.output("report") == ""
        assert calls == ["AAPL"]
    finally:
        canvas._thread_pool.shutdown(wait=True)


@pytest.fixture
def finance(monkeypatch: pytest.MonkeyPatch) -> Iterator[yahoofinance.YahooFinance]:
    def no_provider(*args: Any, **kwargs: Any) -> None:
        pytest.fail("unexpected provider access")

    monkeypatch.setattr(yahoofinance.yf, "Ticker", no_provider)
    monkeypatch.setattr(yahoofinance.yf, "Search", no_provider)
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    nodes = {"begin": {"obj": {"component_name": "Begin", "params": {}}, "upstream": [], "downstream": []}}
    canvas = Canvas(json.dumps({"components": nodes, "path": [], "history": [], "retrieval": []}), tenant_id="unit-owner")
    try:
        yield yahoofinance.YahooFinance(canvas, "YahooFinance:quote", yahoofinance.YahooFinanceParam())
    finally:
        canvas._thread_pool.shutdown(wait=True)


async def test_yahoo_finance_complete_report_and_explicit_false(monkeypatch: pytest.MonkeyPatch, finance: yahoofinance.YahooFinance) -> None:
    calls = []
    switches = {"info", "history", "count", "financials", "income_stmt", "balance_sheet", "cash_flow_statement", "news"}
    schema = finance.get_meta()["function"]["parameters"]
    assert schema["required"] == ["stock_code"]
    assert schema["properties"].keys() == switches | {"stock_code"}
    assert all(schema["properties"][switch]["type"] == "boolean" for switch in switches)

    def search(query: str, **kwargs: Any) -> SimpleNamespace:
        assert kwargs == {"max_results": 1, "news_count": 10, "lists_count": 0}
        calls.append(("search", query))
        return SimpleNamespace(quotes=[{"symbol": "AAPL"}], news=[{"title": "Market update"}])

    def history(**kwargs: Any) -> pd.DataFrame:
        assert kwargs == {"period": "1mo", "interval": "1d"}
        return pd.DataFrame([{"close": 178}])

    def ticker(code: str) -> SimpleNamespace:
        calls.append(("ticker", code))
        statements = {key: pd.DataFrame([{"label": key}]) for key in ("income_stmt", "quarterly_income_stmt", "balance_sheet", "quarterly_balance_sheet", "cashflow", "quarterly_cashflow")}
        return SimpleNamespace(
            info={"symbol": code, "sharesOutstanding": 1000, "floatShares": 850},
            calendar={"Earnings Date": ["2026-01-01", "2026-02-01"], "EPS": 2.4},
            history=history,
            **statements,
        )

    monkeypatch.setattr(yahoofinance.yf, "Search", search)
    monkeypatch.setattr(yahoofinance.yf, "Ticker", ticker)
    report = await finance.invoke_async(query=" Apple ", **dict.fromkeys(switches, True))
    assert calls == [("search", "Apple"), ("ticker", "AAPL")]
    assert report == finance.output("report")
    for heading in ("Information", "History", "News", "Count", "Calendar", "Income statement", "Balance sheet", "Cash flow statement"):
        assert f"# {heading}:" in report
    for value in ("AAPL", "Market update", "sharesOutstanding", "1000", "178", "EPS", "quarterly_income_stmt", "quarterly_balance_sheet", "quarterly_cashflow"):
        assert value in report
    finance._param.count = True
    short = await finance.invoke_async(stock_code="Apple", query="other", info=False, news=False, income_stmt=True, count=False)
    assert calls[2:] == [("search", "Apple"), ("ticker", "AAPL")]
    assert "# Income statement:" in short and "# Quarterly income statement:" in short
    assert not any(label in short for label in ("# Information", "# Count", "# News", "# History", "# Calendar"))
    assert finance._param.count is True and finance._param.info is True


async def test_yahoo_finance_disabled_and_invalid_inputs_skip_provider(finance: yahoofinance.YahooFinance) -> None:
    assert await finance.invoke_async(stock_code="Apple", info=False, news=False) == ""
    for kwargs in ({}, {"query": " "}, {"stock_code": 8}):
        assert await finance.invoke_async(**kwargs) == "stock_code is required"
    for field in ("income_stmt", "news", "count"):
        assert await finance.invoke_async(stock_code="AAPL", **{field: "true"}) == f"{field} must be a boolean"
        assert finance.output("report") == ""
    param = yahoofinance.YahooFinanceParam()
    param.income_stmt = 1
    with pytest.raises(ValueError, match="income_stmt"):
        param.check()


async def test_yahoo_finance_retry_and_cancel(monkeypatch: pytest.MonkeyPatch, finance: yahoofinance.YahooFinance, caplog: pytest.LogCaptureFixture) -> None:
    calls = 0

    def fail(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        raise ValueError("provider-private-detail")

    finance._param.max_retries = 1
    finance._param.delay_after_error = 0
    monkeypatch.setattr(yahoofinance.yf, "Search", fail)
    report = await finance.invoke_async(stock_code="AAPL")
    assert calls == 2 and finance.output("report") == ""
    assert report == finance.output("_ERROR") == "Yahoo Finance request failed"
    assert "provider-private-detail" not in caplog.text

    def cancel(*args: Any, **kwargs: Any) -> SimpleNamespace:
        monkeypatch.setattr(Canvas, "is_canceled", lambda self: True)
        return SimpleNamespace(quotes=[{"symbol": "AAPL"}], news=[])

    monkeypatch.setattr(yahoofinance.yf, "Search", cancel)
    assert await finance.invoke_async(stock_code="Apple") is None
    assert finance.output("report") == ""
    assert finance.output("_ERROR") == "Task has been canceled"
