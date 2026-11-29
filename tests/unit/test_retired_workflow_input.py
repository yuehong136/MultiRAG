import asyncio
import json

from agent.canvas import Canvas
from agent.persondata_input import PERSONDATA_REDACTED_VALUE


def _make_begin_only_dsl() -> str:
    return json.dumps(
        {
            "components": {
                "begin": {
                    "obj": {"component_name": "Begin", "params": {}},
                    "downstream": [],
                    "upstream": [],
                },
            },
            "path": [],
            "retrieval": [],
            "history": [],
            "globals": {
                "sys.query": "",
                "sys.user_id": "",
                "sys.conversation_turns": 0,
                "sys.files": [],
            },
        },
        ensure_ascii=False,
    )


async def _collect_events(canvas: Canvas, inputs: dict) -> list[dict]:
    return [event async for event in canvas.run(query="run", inputs=inputs)]


def test_retired_persondata_input_stops_before_use_and_redacts_events() -> None:
    canvas = Canvas(_make_begin_only_dsl())
    value = "legacy private selection"
    events = asyncio.run(_collect_events(canvas, {"person": {"type": "persondata", "value": value}}))
    finished = next(event for event in events if event["event"] == "node_finished")
    assert "Unsupported workflow input type: person_data" in finished["data"]["error"]
    assert not any(event["event"] == "workflow_finished" for event in events)
    assert value not in json.dumps(events) and PERSONDATA_REDACTED_VALUE in json.dumps(events)
