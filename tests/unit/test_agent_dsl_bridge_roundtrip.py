import json
import os
import subprocess
import sys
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


def test_importing_retrieval_before_canvas_registers_agent_in_fresh_process() -> None:
    # The module cache in this process already contains a fully loaded canvas.
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
from agent.tools import retrieval
from agent.component import component_class
from agent.component.agent_with_tools import Agent, AgentParam

assert component_class("Agent") is Agent
assert component_class("AgentParam") is AgentParam
assert component_class("Retrieval") is retrieval.Retrieval
assert component_class("RetrievalParam") is retrieval.RetrievalParam
""",
        ],
        cwd=Path(__file__).resolve().parents[2],
        check=True,
        timeout=180,
    )


def test_canvas_tool_classes_keep_distinct_model_names() -> None:
    from agent.component import component_class
    from agent.tools.base import ToolBase

    names = {"CodeExec", "GoogleScholar", "KeenableSearch", "QueritSearch", "TavilyExtract", "TavilySearch", "YahooFinance"}
    model_names = set()
    for name in names:
        implementation = component_class(name)
        param = component_class(name + "Param")()
        assert issubclass(implementation, ToolBase)
        assert implementation.component_name == name
        metadata = param.get_meta()["function"]
        assert metadata["name"] and metadata["name"] not in model_names
        assert metadata["parameters"]["type"] == "object"
        model_names.add(metadata["name"])
    assert len(model_names) == len(names)
