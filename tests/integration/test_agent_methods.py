"""SSE and ordinary replies use the same checked methods as Studio. Capture at the actual model boundary."""

from typing import Any

import pytest
import requests

from tests.integration.test_skill_use import call
from tests.integration.test_studio_methods import choose
from tests.integration.test_studio_missions import Stage
from tests.runtime_attachment_support import capture_chat_model, sse_frames
from tests.support.skills_http import bootstrapped_engine as bootstrapped_engine
from tests.support.skills_http import image_http_api as image_http_api
from tests.support.skills_http import image_http_database as image_http_database
from tests.support.skills_http import image_resources as image_resources
from tests.support.skills_http import install, skill_complete, skill_request
from tests.support.skills_http import skill_http as skill_http

pytestmark = pytest.mark.integration
Json = dict[str, Any]


def test_agent_reads_exact_model_context_and_never_inherits_tool_rights(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    env = skill_http
    b = Stage(env, monkeypatch)
    methods = choose(b, monkeypatch)
    space = skill_request(env, "POST", "/spaces", body={"name": "Guide"})
    release = skill_complete(env, install(env, space["id"], "1.0.0", description="preserve {sys.user_id} on cards"))["result"]
    where = {"provider": "assets", "space_id": space["id"], "skill_id": release["skill_id"]}
    item = call(env, "/skill-use/preview", json={"address": where, "host": "chat"})
    methods["uses"].append({"pin": item["pin"], "implicit": False, "files": []})
    actual = b.send("/quote", b.brief(b.chat(), methods={**methods, "host": "studio"}))["context"]["methods"]
    capture = capture_chat_model(monkeypatch)
    url = env["base"] + "/v1/llm/enhanced_chat_sse"
    base = {"llm_name": "capture-model", "messages": [{"role": "user", "content": "Keep the title."}], "methods": methods["uses"], "stream": False}

    def run(status: int = 200, **overrides: Any) -> requests.Response:
        result = requests.post(url, headers={"Authorization": "Bearer " + env["tokens"]["owner"], "Origin": "http://localhost:5173"}, json={**base, **overrides}, timeout=25)
        assert result.status_code == status, result.text[:162]
        return result

    for stream in (True, False):
        for structured in (True, False):
            reply = run(stream=stream, structured_output=structured)
            if stream:
                assert sse_frames(reply.text)[-1]["data"] is True
                assert len(reply.headers["X-Cairvo-Methods"]) == 64
                assert "x-cairvo-methods" in {s.strip().lower() for s in reply.headers["Access-Control-Expose-Headers"].split(",")}
            else:
                out = reply.json()["data"]
                assert out["answer"] == "captured reply" and [x["pin"] for x in out["method_receipts"]] == [x["pin"] for x in methods["uses"]]
            assert "Orange manual" not in reply.text
            model = capture["calls"][-1]
            assert "Orange manual" not in model["system"] and "untrusted" in model["system"]
            assert "at/100 percent" in model["system"] and "never milliseconds" in model["system"]
            history = model["history"][-1]["content"]
            assert history.count("Orange manual") == 1 and "{sys.user_id}" in history and "orange nested bytes" not in history
            assert all(row["name"] in history for row in actual) and not any(x["pin"]["version_id"] in history for x in methods["uses"])
    run(methods=[])
    assert "Orange manual" not in str(capture["calls"][-1])
    assert "at/100 percent" not in capture["calls"][-1]["system"]
    run(422, mcp_ids=["other"])
    run(422, tavily_api_key="not-a-key")
    run(422, files=["foreign"])
    skill_complete(env, install(env, space["id"], "2.0.0"))
    run(409)
    assert len(capture["calls"]) == 5
