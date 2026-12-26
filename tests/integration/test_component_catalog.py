from typing import Any

from tests.support.agent_update_release import release_api as release_api


def test_runtime_component_catalog(release_api: dict[str, Any]) -> None:
    from agent.component import component_class

    client = release_api["client"]
    url = release_api["base"] + "/api/v1/components"
    anonymous = client.get(url, headers={"Authorization": None}, timeout=20)
    assert anonymous.status_code == 401, anonymous.text
    bad = client.get(url, params={"category": "Agent, UNKNOWN,invalid"}, timeout=20)
    assert bad.status_code == 400 and bad.json() == {"code": 400, "message": "unknown category: unknown", "data": None}

    def query(*filters: str) -> list[dict[str, Any]]:
        res = client.get(url, params=[("category", item) for item in filters], timeout=20)
        assert res.status_code == 200 and res.json()["code"] == 0, res.text
        return res.json()["data"]

    nodes = query()
    names = [item["name"] for item in nodes]
    assert names == sorted(set(names)) and {"Begin", "Agent", "LLM", "Message"} <= set(names)
    assert "PipelineChunker" not in names
    for node in nodes:
        assert component_class(node["name"]).component_name == node["name"]
        assert isinstance(node["inputs"], dict) and isinstance(node["outputs"], dict)
    assert query(" ,") == query(" AGENT,ingestion,agent", "Shared") == nodes
    assert query("shared") == []
    ingestion = {item["name"]: item for item in query("INGESTION, ingestion")}
    chunkers = {"TokenChunker", "TitleChunker", "OneChunker", "QAChunker", "TagChunker", "TableChunker", "PresentationChunker"}
    assert set(ingestion) == {"File", "Parser", "Extractor", "Compiler", "Tokenizer"} | chunkers
    assert all(item["category"] == "ingestion" for item in ingestion.values())
    assert "file" in ingestion["Parser"]["inputs"] and "json" in ingestion["Parser"]["outputs"]
    assert "json" in ingestion["Tokenizer"]["inputs"] and "json_result" not in ingestion["Tokenizer"]["inputs"]
    assert "chunks" in ingestion["TitleChunker"]["outputs"]
    assert query("agent") == [item for item in nodes if item["category"] == "agent"]
