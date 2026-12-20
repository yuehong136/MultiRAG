"""Exercise the registered workflow node with the market provider under local control."""

import json
from types import SimpleNamespace

import pytest

from agent.canvas import Canvas
from agent.tools import yahoofinance
from core.utils.redis_conn import REDIS_CONN


async def test_yahoo_finance_canvas_node(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def ticker(code: str) -> SimpleNamespace:
        calls.append(code)
        return SimpleNamespace(info={"symbol": code, "regularMarketPrice": 177})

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
