import json
import os
from pathlib import Path
from typing import Any

from agent.canvas import Canvas


def test_go_editor_dsl_preserves_executable_components_and_layout() -> None:
    payload: dict[str, Any] = {
        "components": {
            "begin": {
                "obj": {"component_name": "Begin", "params": {"prologue": "Ready"}},
                "upstream": [],
                "downstream": ["message"],
            },
            "message": {
                "obj": {"component_name": "Message", "params": {"content": ["Hello"]}},
                "upstream": ["begin"],
                "downstream": [],
            },
        },
        "graph": {
            "nodes": [
                {"id": "begin", "type": "beginNode", "position": {"x": 37, "y": 91}},
                {"id": "message", "type": "messageNode", "position": {"x": 539, "y": -11}},
            ],
            "edges": [{"id": "edge", "source": "begin", "target": "message", "sourceHandle": "start", "targetHandle": "end"}],
        },
        "path": ["begin"],
        "retrieval": {},
    }
    if artifact := os.environ.get("MULTIRAG_CANVAS_BRIDGE_ARTIFACT"):
        migrated = json.loads(Path(artifact).read_text(encoding="utf-8"))
        assert migrated["graph"] == payload["graph"]
        assert migrated["components"] == payload["components"]
        payload = migrated

    canvas = Canvas(json.dumps(payload))
    restored = json.loads(str(canvas))

    assert restored["graph"] == payload["graph"]
    assert restored["components"]["message"]["upstream"] == ["begin"]
    assert restored["components"]["begin"]["obj"]["component_name"] == "Begin"
    assert restored["components"]["message"]["obj"]["params"]["content"] == ["Hello"]
