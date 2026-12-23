"""Real authenticated Home, Agent, SDK and MCP sessions, controlled remote transports."""

import json
import time
from typing import Any

import pytest
from sqlalchemy.orm import Session

from api.db.db_models import MCPServer, TenantModel
from api.identity.mcp_delegation import runtime
from tests.runtime_attachment_support import sse_frames
from tests.support.agent_tool_binding import delegation_service
from tests.support.agent_update_release import release_api as release_api
from tests.support.home_mcp import HomeProbe, setup_home

pytestmark = pytest.mark.integration

CASES = {
    "empty-mcp": "",
    "empty-object": {},
    "structured": {"count": 0, "present": False},
    "sensitive": "[hidden]",
    "unknown": None,
    "ok": "Result ok",
    "zero": 0,
    "false": False,
    "empty": "",
    "list": [],
    "null": None,
    "error": None,
    "exception": None,
    "needs-host": None,
    "model-error": "Result model-error",
}


def request_for(env: dict[str, Any], probe: HomeProbe, query: str, stream: bool, *, structured: bool = True, socket: bool = False) -> Any:
    body = {"llm_name": probe.model_name, "mcp_ids": [probe.mcp_id], "messages": [{"role": "user", "content": query}], "stream": stream, "structured_output": structured, "delta_stream": True}
    return env["client"].post(env["base"] + "/v1/llm/enhanced_chat_sse", json=body, timeout=10, stream=socket)


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("case", [*CASES, "parallel", "mixed"])
def test_home_mcp_tool_outcomes(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, stream: bool, case: str) -> None:
    env = release_api
    with setup_home(env, monkeypatch) as probe:
        response = request_for(env, probe, case, stream)
        assert len(probe.calls) == 2, response.text[:250]
        parallel = case in {"parallel", "mixed"}
        assert len(probe.tools) == (2 if parallel else 1)
        assert "SYNTH_HOME_" not in response.text and "provider-" not in response.text
        failed = case == "model-error"
        if stream:
            frames = sse_frames(response.text)
            assert response.status_code == 200
            assert sum(frame["data"] is True for frame in frames) == int(not failed)
            assert sum(frame["retcode"] != 0 for frame in frames) == int(failed)
            assert frames[-1]["retcode"] == (500 if failed else 0)
            events = [frame["data"] for frame in frames if isinstance(frame["data"], dict)]
            calls = [event["content"] for event in events if event["type"] == "tool_call"]
            results = [event["content"] for event in events if event["type"] == "tool_result"]
            if parallel:
                assert [event["type"] for event in events][:5] == ["tool_start", "tool_call", "tool_call", "tool_result", "tool_result"]
            answer = "".join(event["content"] for event in events if event["type"] == "text")
        else:
            assert response.status_code == (500 if failed else 200), response.text
            if failed:
                assert response.json()["detail"]
            data = response.json()["data"]
            calls, results, answer = data["tool_calls"], data["tool_results"], data["answer"]
        assert answer == ("" if failed else "Done: " + case)
        dispatch = {item["call_id"]: item["case"] for item in probe.tools}
        assert len(calls) == len(results) == len(dispatch)
        assert {item["call_id"] for item in calls} == {item["call_id"] for item in results} == set(dispatch)
        if parallel:
            assert [dispatch[end["call_id"]] for end in results] == ["second" if case == "parallel" else "error", "first"]
        for call in calls:
            assert call["arguments"] == ({"case": "structured"} if case == "structured" else {})
        for end in results:
            assert end["tool_name"] == "lookup"
            tool_case = dispatch[end["call_id"]]
            expected = tool_case not in {"exception", "error", "needs-host", "unknown"}
            assert end["success"] is expected
            assert bool(end.get("error")) is not expected
            value = "Result " + tool_case if tool_case in {"first", "second"} else CASES[tool_case]
            assert type(end["result"]) is type(value) and end["result"] == value
        assert probe.clients[0]._event_loop.is_closed()
        assert "SYNTH_HOME_state" not in json.dumps(probe.calls)
        assert "SYNTH_HOME_exception" not in json.dumps(probe.calls)
        if case == "error":
            assert "SYNTH_HOME_server" in probe.calls[1]["messages"][-1]["content"]
        with Session(env["engine"]) as db:
            model = db.get(TenantModel, probe.model_name)
            assert model and model.used_tokens == (3 if failed else 6)


def test_home_missing_authority_never_opens_session(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = release_api
    with setup_home(env, monkeypatch) as probe, Session(env["engine"]) as db:
        service, issuer = delegation_service({probe.mcp_id: db.get(MCPServer, probe.mcp_id)})
        monkeypatch.setattr(runtime, "_active_service", service)
        response = request_for(env, probe, "ok", True)
        assert response.status_code == 500
        assert "SYNTH_HOME_" not in response.text
        assert not issuer.requests and not probe.calls and not probe.tools and not probe.clients


def test_home_disconnect_stops_active_tool_and_followup(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = release_api
    with setup_home(env, monkeypatch) as probe:
        with request_for(env, probe, "slow", True, socket=True) as response:
            assert response.status_code == 200
            for line in response.iter_lines(chunk_size=1):
                if line.startswith(b"data:") and b'"tool_call"' in line:
                    assert probe.started.wait(timeout=2)
                    assert probe.tools[0]["call_id"].encode() in line
                    break
            else:
                pytest.fail("The client never observed the tool starting")
        assert probe.stopped.wait(timeout=4)
        deadline = time.monotonic() + 3
        while not probe.clients[0]._event_loop.is_closed() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert probe.clients[0]._event_loop.is_closed()
        assert len(probe.tools) == len(probe.calls) == 1


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("case", ["ok", "zero", "false", "error", "exception", "model-error"])
def test_text_home_does_not_expose_tool_details(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, stream: bool, case: str) -> None:
    env = release_api
    with setup_home(env, monkeypatch) as probe:
        response = request_for(env, probe, case, stream, structured=False)
        assert "SYNTH_HOME_" not in response.text
        assert len(probe.calls) == 2 and len(probe.tools) == 1
        failed = case == "model-error"
        if stream:
            assert response.status_code == 200
            frames = sse_frames(response.text)
            assert sum(frame["data"] is True for frame in frames) == int(not failed)
            assert frames[-1]["retcode"] == (500 if failed else 0)
            answer = "".join(frame["data"] for frame in frames if isinstance(frame["data"], str))
        else:
            assert response.status_code == (500 if failed else 200)
            if failed:
                assert response.json()["detail"]
                return
            answer = response.json()["data"]["answer"]
        if not failed:
            assert answer.count("lookup") == 1
            assert "Done: " + case in answer


def test_home_same_tool_after_failure_reopens_only_its_own_session(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = release_api
    with setup_home(env, monkeypatch) as probe:
        failed = request_for(env, probe, "model-error", True)
        assert sse_frames(failed.text)[-1]["retcode"] == 500
        for case in ("ok", "zero"):
            reply = request_for(env, probe, case, False)
            data = reply.json()["data"]
            assert len(data["tool_calls"]) == len(data["tool_results"]) == 1
            assert data["tool_calls"][0]["call_id"] == data["tool_results"][0]["call_id"] == probe.tools[-1]["call_id"]
            assert data["tool_results"][0]["result"] == CASES[case]
            assert probe.tools[0]["call_id"] not in reply.text and "SYNTH_HOME_" not in reply.text
        assert len({row["call_id"] for row in probe.tools}) == len(probe.clients) == 3
        assert all(client._event_loop.is_closed() for client in probe.clients)
        assert len(probe.calls) == 6


def test_another_tenant_cannot_run_the_owners_model_or_tool(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = release_api
    with setup_home(env, monkeypatch) as probe:
        body = {"llm_name": probe.model_name, "mcp_ids": [probe.mcp_id], "messages": [{"role": "user", "content": "ok"}], "stream": True, "structured_output": True}
        result = env["client"].post(env["base"] + "/v1/llm/enhanced_chat_sse", json=body, headers={"Authorization": f"Bearer {env['foreign_jwt']}"}, timeout=5)
        assert result.status_code == 404
        assert not probe.clients and not probe.calls and not probe.tools


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("case", ["direct", "direct-error"])
def test_home_direct_answer_has_no_tool_dispatch(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, stream: bool, case: str) -> None:
    with setup_home(release_api, monkeypatch) as probe:
        response = request_for(release_api, probe, case, stream)
        failed = case == "direct-error"
        assert len(probe.calls) == 1 and not probe.tools
        assert probe.clients[0]._event_loop.is_closed()
        assert "SYNTH_HOME_" not in response.text
        if stream:
            frames = sse_frames(response.text)
            assert response.status_code == 200
            events = [frame["data"] for frame in frames if isinstance(frame["data"], dict)]
            assert [event["type"] for event in events] == (["tool_start", "error"] if failed else ["tool_start", "text", "tool_end"])
            assert sum(frame["data"] is True for frame in frames) == int(not failed)
            assert frames[-1]["retcode"] == (500 if failed else 0)
            if not failed:
                assert events[1]["content"] == "Done: direct" and events[2]["content"]["total_calls"] == 0
        elif failed:
            assert response.status_code == 500 and response.json()["detail"]
        else:
            assert response.status_code == 200
            data = response.json()["data"]
            assert data["answer"] == "Done: direct" and data["tool_calls"] == data["tool_results"] == []
