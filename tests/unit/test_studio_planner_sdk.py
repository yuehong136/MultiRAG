"""Run the instrumented Studio planner and real SDK, substituting only the HTTP hop."""

import json
from typing import Any

import httpx2
import pytest

from api.db.services import studio_planner as planner
from api.media.studio_protocol import StudioError

CONFIG = {"llm_name": "gpt-5.4-mini", "api_base": "https://fixture.invalid/v1", "api_key": "owned-test"}
FUNCTION = {"name": "stage_performance", "description": "Propose a take", "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}


@pytest.mark.parametrize("case", ["plan", "too_many", "rejected", "timeout", "stills"])
async def test_studio_does_not_bypass_the_sdk_or_repeat_the_request(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    requests: list[dict[str, Any]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/responses"
        body = json.loads(request.content)
        requests.append(body)
        if case == "timeout":
            raise httpx2.ReadTimeout("example", request=request)
        if case == "rejected":
            return httpx2.Response(400, json={"error": {"message": "never record this"}})
        call = {"id": "fc_1", "type": "function_call", "call_id": "call_1", "name": FUNCTION["name"], "arguments": "{}", "status": "completed"}
        output: list[dict[str, Any]] = [call]
        if case == "too_many":
            output.append({**call, "id": "fc_2", "call_id": "call_2"})
        if case == "stills":
            output = [{"type": "message", "role": "assistant", "id": "msg_1", "status": "completed", "content": [{"type": "output_text", "text": '{"items":[]}', "annotations": []}]}]
        return httpx2.Response(
            200,
            json={
                "id": "resp_1",
                "object": "response",
                "created_at": 1,
                "model": CONFIG["llm_name"],
                "status": "completed",
                "output": output,
                "usage": {"input_tokens": 13, "output_tokens": 17, "total_tokens": 30, "input_tokens_details": {"cached_tokens": 2}, "output_tokens_details": {"reasoning_tokens": 0}},
            },
        )

    transport = httpx2.MockTransport(respond)
    monkeypatch.setattr(httpx2.AsyncClient, "_transport_for_url", lambda self, url: transport)
    if case in {"timeout", "rejected"}:
        with pytest.raises(StudioError) as exc:
            await planner.choose(CONFIG, {}, "example", [FUNCTION])
        assert exc.value.code == ("dispatch_unknown" if case == "timeout" else "provider_rejected")
    elif case == "stills":
        text, meter = await planner.structured(CONFIG, {}, "example", planner.Outline, "test", 200, stills=(b"image bytes",))
        assert text == '{"items":[]}' and meter["input"] == 13
    else:
        tool, raw, meter = await planner.choose(CONFIG, {"scope": "action"}, "example", [FUNCTION])
        assert (tool, raw) == (("", "") if case == "too_many" else ("stage_performance", "{}"))
        assert meter == {"input": 13, "output": 17, "tokens": 30, "cached": 2}
    assert len(requests) == 1
    body = requests[0]
    assert body["store"] is False
    if case == "stills":
        assert body["input"][0]["content"][1]["type"] == "input_image"
        assert "tools" not in body
    else:
        assert body["tool_choice"] == "required" and body["parallel_tool_calls"] is False
        assert body["tools"] == [{**FUNCTION, "strict": True, "type": "function"}]
