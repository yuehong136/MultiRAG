"""Real completion routes, controlled LLMs, and independently committed history."""

import json
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
import requests
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import APIToken, Search
from common.constants import RetCode
from common.token_utils import num_tokens_from_string
from tests.support.rest_chat_contract import RestChatContract, sse_frames
from tests.support.rest_chat_contract import rest_chat_contract as rest_chat_contract
from tests.support.rest_chat_contract import runtime_upload_api as runtime_upload_api


@pytest.mark.parametrize("audio_output", [None, "configured", "none"])
@pytest.mark.parametrize("stream", [False, True])
def test_legacy_text_only_completion_preserves_saved_tts_and_history(rest_chat_contract: RestChatContract, monkeypatch: pytest.MonkeyPatch, audio_output: str | None, stream: bool) -> None:
    import core.llm as providers

    ctx = rest_chat_contract
    ctx.provider["pieces"] = ["Controlled ", "answer"]
    synthesis: list[str] = []

    class ControlledTTS:
        def __init__(self, key: str, model: str, **kwargs: Any) -> None:
            assert key == "controlled" and model == "tts"

        def tts(self, text: str) -> Iterator[bytes]:
            synthesis.append(text)
            # A text-only request must not wait for or be failed by this provider.
            if audio_output == "none":
                raise RuntimeError("TTS must not run for a text-only request")
            yield b"controlled-audio"

    monkeypatch.setitem(providers.TTSModel, ctx.factory, ControlledTTS)
    prompt_config = {"tts": True, "system": "Answer directly", "parameters": []}
    chat = ctx.create_chat(prompt_config=prompt_config)
    sid = ctx.request("POST", f"/chats/{chat['id']}/sessions", json={}).json()["data"]["id"]
    before = ctx.read_chat(chat["id"])
    body: dict[str, Any] = {"conversation_id": sid, "messages": [{"role": "user", "content": "Question"}], "stream": stream, "stream_output": "delta"}
    if audio_output is not None:
        body["audio_output"] = audio_output
    response = requests.post(f"{ctx.runtime['base']}/v1/conversation/completion", headers={"Authorization": f"Bearer {ctx.runtime['jwt']}"}, json=body, timeout=30)
    assert response.status_code == 200, response.text
    if stream:
        frames = sse_frames(response)
        assert frames[-1]["data"] is True
        assert all(frame["retcode"] == 0 for frame in frames), frames
        answers = [frame["data"] for frame in frames if isinstance(frame.get("data"), dict)]
    else:
        result = response.json()
        assert result["retcode"] == 0, result
        answers = [result["data"]]
    assert answers[-1]["answer"] == "Controlled answer"
    if audio_output == "none":
        assert synthesis == []
        assert all(answer.get("audio_binary") is None for answer in answers)
    else:
        assert synthesis == ["Controlled answer"]
        assert any(answer.get("audio_binary") == b"controlled-audio".hex() for answer in answers)
    # Independent sessions read back actual commits, including the original
    # application JSON; an in-memory identity-map assertion is insufficient.
    assert ctx.read_chat(chat["id"]) == before
    history = ctx.read_session(sid)
    assert history is not None
    assert history["message"][-1]["content"] == "Controlled answer"


@pytest.mark.parametrize("credential", ["jwt", "api_key"])
@pytest.mark.parametrize(("stream", "legacy"), [(False, False), (False, True), (True, False), (True, True)])
def test_three_completion_modes_and_committed_history(rest_chat_contract: RestChatContract, credential: str, stream: bool, legacy: bool) -> None:
    ctx = rest_chat_contract
    chat = ctx.create_chat(credential=credential, prompt_config={"system": "Answer directly", "parameters": []})
    session = ctx.request("POST", f"/chats/{chat['id']}/sessions", credential=credential, json={}).json()["data"]
    for mode in ("session", "auto", "direct"):
        before = ctx.snapshot()
        message_id = uuid4().hex
        body: dict[str, Any] = {"messages": [{"id": message_id, "role": "user", "content": f"Question {mode}"}], "stream": stream, "user_id": "forged-session-owner"}
        if legacy:
            body["legacy"] = True
        if mode != "direct":
            body["chat_id"] = chat["id"]
        if mode == "session":
            body["session_id"] = session["id"]
        with ctx.request("POST", "/chat/completions", credential=credential, json=body, stream=True) as response:
            assert response.status_code == 200
            if stream:
                assert response.headers["content-type"].startswith("text/event-stream")
                frames = [json.loads(line[5:]) for line in response.iter_lines(decode_unicode=True) if line.startswith("data:")]
                assert frames[-1]["data"] is True and all(frame["code"] == 0 for frame in frames), frames
                answer = frames[-2]["data"]
                assert answer["final"] is True
                chunks = [frame["data"]["answer"] for frame in frames[:-2]]
                assert "".join(chunks) == "Controlled answer"
                assert answer["answer"] == ("Controlled answer" if legacy else "")
            else:
                result = response.json()
                assert result["code"] == 0, result
                answer = result["data"]
                assert answer["answer"] == "Controlled answer"
            assert {"answer", "reference", "audio_binary", "id", "session_id"}.issubset(answer)
            assert answer["id"] == message_id
            if mode == "direct":
                assert not answer["session_id"] and ctx.snapshot() == before
            else:
                assert answer["chat_id"] == chat["id"] and answer["session_id"]
                if mode == "session":
                    assert answer["session_id"] == session["id"]
                persisted = ctx.read_session(answer["session_id"])
                assert persisted is not None and persisted["dialog_id"] == chat["id"]
                assert persisted["user_id"] == ctx.runtime["owners"][credential == "api_key"]
                assert persisted["user_id"] != body["user_id"]
                assert persisted["message"][-2]["id"] == message_id
                assert persisted["message"][-1]["content"] == "Controlled answer"
                history = ctx.request("GET", f"/chats/{chat['id']}/sessions/{answer['session_id']}", credential=credential).json()
                assert history["code"] == 0 and history["data"]["messages"] == persisted["message"]
    assert len(ctx.provider["calls"]) == 3
    assert all(call["history"][-1]["content"].startswith("Question ") for call in ctx.provider["calls"])


@pytest.mark.parametrize("credential", ["jwt", "api_key"])
@pytest.mark.parametrize("stream", [False, True])
def test_completion_rejections_never_invoke_provider_or_write(rest_chat_contract: RestChatContract, credential: str, stream: bool) -> None:
    ctx = rest_chat_contract
    chat = ctx.create_chat(credential=credential)
    foreign = ctx.create_chat(credential="jwt" if credential == "api_key" else "api_key")
    other_session = ctx.request("POST", f"/chats/{foreign['id']}/sessions", credential="jwt" if credential == "api_key" else "api_key", json={}).json()["data"]["id"]
    before = ctx.snapshot()
    missing_input = ctx.request("POST", "/chat/completions", credential=credential, json={"stream": stream})
    assert missing_input.status_code == 200 and missing_input.json()["code"] == RetCode.ARGUMENT_ERROR
    for extra, expected in (
        ({"session_id": "missing"}, RetCode.DATA_ERROR),
        ({"chat_id": chat["id"], "session_id": "missing"}, RetCode.DATA_ERROR),
        ({"chat_id": foreign["id"]}, RetCode.AUTHENTICATION_ERROR),
        ({"chat_id": chat["id"], "session_id": other_session}, RetCode.DATA_ERROR),
    ):
        response = ctx.request(
            "POST", "/chat/completions", credential=credential, json={"messages": [{"role": "user", "content": "denied"}], "stream": stream, "user_id": "forged-session-owner", **extra}
        )
        assert response.status_code == 200 and response.json()["code"] == expected, response.text
        assert ctx.snapshot() == before and ctx.provider["calls"] == []
    assert ctx.request("POST", "/chat/completions", credential=None, json={"messages": [{"role": "user", "content": "denied"}]}).status_code == 401
    assert ctx.snapshot() == before and ctx.provider["calls"] == []


@pytest.mark.parametrize("stream", [False, True])
def test_openai_usage_shape_including_legal_zero(rest_chat_contract: RestChatContract, stream: bool) -> None:
    ctx = rest_chat_contract
    chat = ctx.create_chat(credential="api_key", prompt_config={"system": "Answer directly", "parameters": []})
    before = ctx.snapshot()
    for prompt, answer in (("Question", "Controlled answer"), ("", "Controlled answer" if stream else "")):
        ctx.provider["answer"] = answer
        response = ctx.request("POST", f"/openai/{chat['id']}/chat/completions", credential="api_key", json={"model": "model", "messages": [{"role": "user", "content": prompt}], "stream": stream})
        assert response.status_code == 200
        if stream:
            frames = sse_frames(response)
            assert frames[-1] == "[DONE]" and not any(isinstance(frame, dict) and "error" in frame for frame in frames), frames
            final = frames[-2]
            assert final["choices"][0]["finish_reason"] == "stop"
            usage = final["usage"]
        else:
            body = response.json()
            assert body["object"] == "chat.completion" and body["choices"][0]["message"]["content"] == answer, body
            usage = body["usage"]
        assert usage["prompt_tokens"] == num_tokens_from_string(prompt)
        assert usage["completion_tokens"] == num_tokens_from_string(answer)
        assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]
        assert all(type(usage[key]) is int and usage[key] >= 0 for key in ("prompt_tokens", "completion_tokens", "total_tokens"))
        assert ctx.snapshot() == before


@pytest.mark.parametrize("stream", [False, True])
def test_provider_failure_is_an_error_without_saved_assistant(rest_chat_contract: RestChatContract, stream: bool) -> None:
    ctx = rest_chat_contract
    chat = ctx.create_chat()
    sid = ctx.request("POST", f"/chats/{chat['id']}/sessions", json={}).json()["data"]["id"]
    before = ctx.read_session(sid)
    ctx.provider["failure"] = True
    response = ctx.request("POST", "/chat/completions", json={"chat_id": chat["id"], "session_id": sid, "messages": [{"role": "user", "content": "failure"}], "stream": stream})
    assert response.status_code == 200
    if stream:
        frames = sse_frames(response)
        assert frames[-1]["code"] != 0 and not any(frame.get("data") is True for frame in frames), frames
    else:
        assert response.json()["code"] != 0
    assert ctx.read_session(sid) == before


def test_related_questions_uses_real_beta_auth_and_controlled_model(rest_chat_contract: RestChatContract) -> None:
    ctx = rest_chat_contract
    beta = uuid4().hex
    ctx.runtime["beta"] = beta
    ctx.runtime["record"]["rest_chat"]["beta_token_owner"] = ctx.runtime["owners"][1]
    ctx.runtime["record_path"].write_text(json.dumps(ctx.runtime["record"]))
    with Session(ctx.runtime["engine"]) as db:
        db.execute(sa.update(APIToken).where(APIToken.token == ctx.runtime["api_key"]).values(beta=beta))
        db.commit()
    ctx.provider["answer"] = "1. related one\n2. related two"
    before = ctx.snapshot()
    response = ctx.request("POST", "/searchbots/related_questions", credential="beta", json={"question": "contract", "industry": "search"})
    assert response.status_code == 200 and response.json()["retcode"] == 0, response.text
    assert response.json()["data"] == ["related one", "related two"]
    assert len(ctx.provider["calls"]) == 1 and ctx.snapshot() == before
    defaults = {"temperature": 0.1, "top_p": 0.3, "frequency_penalty": 0.7, "presence_penalty": 0.4}
    assert defaults.items() <= ctx.provider["calls"][-1]["gen_conf"].items()
    response = ctx.request("POST", "/searchbots/related_questions", credential="beta", json={"industry": "search"})
    assert response.status_code == 200 and response.json()["retcode"] == RetCode.DATA_ERROR and len(ctx.provider["calls"]) == 1
    ctx.runtime["invalid_beta"] = "invalid-fixture-beta"
    for credential in (None, "invalid_beta"):
        response = ctx.request("POST", "/searchbots/related_questions", credential=credential, json={"question": "contract"})
        assert response.status_code == 200 and response.json() == {"code": RetCode.DATA_ERROR, "message": "Authorization is not valid!"} and len(ctx.provider["calls"]) == 1
        assert ctx.snapshot() == before

    ids = [uuid4().hex, uuid4().hex]
    ctx.runtime["journal"].event("reserve-recommendation-searches", ids=ids)
    try:
        for index, (credential, path, code) in enumerate((("jwt", "/chat/recommendation", "code"), ("beta", "/searchbots/related_questions", "retcode"))):
            owner = ctx.runtime["owners"][index]
            search_id = ids[index]
            config = {
                "chat_id": ctx.model_ids[owner]["chat"],
                "llm_setting": {"temperature": 0, "top_p": 0, "top_p_enabled": False, "frequency_penalty": -1.2, "presence_penalty": 0, "parameter": "manual"},
            }
            with Session(ctx.runtime["engine"]) as db:
                db.add(Search(id=search_id, name=search_id, tenant_id=owner, created_by=owner, search_config=config))
                db.commit()
            calls = len(ctx.provider["calls"])
            result = ctx.request("POST", path, credential=credential, json={"question": "contract", "search_id": search_id}).json()
            assert result[code] == 0 and result["data"] == ["related one", "related two"], result
            assert len(ctx.provider["calls"]) == calls + 1
            sent = ctx.provider["calls"][-1]["gen_conf"]
            assert {"temperature": 0, "top_p": 0.3, "frequency_penalty": -1.2, "presence_penalty": 0}.items() <= sent.items()
            assert "parameter" not in sent and not any(key.endswith("_enabled") for key in sent)
            with Session(ctx.runtime["engine"]) as db:
                assert db.get(Search, search_id).search_config == config
                db.execute(sa.update(Search).where(Search.id == search_id).values(search_config={"llm_setting": {"top_p_enabled": 0}}))
                db.commit()
            invalid = ctx.request("POST", path, credential=credential, json={"question": "contract", "search_id": search_id}).json()
            assert invalid[code] == RetCode.DATA_ERROR and len(ctx.provider["calls"]) == calls + 1
            denied = ctx.request("POST", path, credential=credential, json={"question": "contract", "search_id": ids[1 - index]}).json()
            assert denied["code"] == RetCode.AUTHENTICATION_ERROR and len(ctx.provider["calls"]) == calls + 1
            assert ctx.snapshot() == before
    finally:
        with Session(ctx.runtime["engine"]) as db:
            db.execute(sa.delete(Search).where(Search.id.in_(ids)))
            db.commit()
        with Session(ctx.runtime["engine"]) as db:
            assert not db.scalars(sa.select(Search.id).where(Search.id.in_(ids))).all()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("full", [False, True])
def test_latest_rest_history_and_explicit_branch_are_committed(rest_chat_contract: RestChatContract, stream: bool, full: bool) -> None:
    ctx = rest_chat_contract
    chat = ctx.create_chat(prompt_config={"system": "Answer directly", "parameters": []})
    first = ctx.request("POST", "/chat/completions", json={"chat_id": chat["id"], "question": "server question", "stream": False}).json()
    assert first["code"] == 0, first
    sid = first["data"]["session_id"]
    before = ctx.read_session(sid)
    submitted = [
        {"role": "user", "content": "submitted branch question", "id": "branch"},
        {"role": "assistant", "content": "submitted branch answer", "id": "branch"},
        {"role": "user", "content": "latest question", "id": "latest"},
    ]
    response = ctx.request("POST", "/chat/completions", json={"chat_id": chat["id"], "conversation_id": sid, "messages": submitted, "stream": stream, "pass_all_history_messages": full})
    assert response.status_code == 200
    if stream:
        frames = sse_frames(response)
        assert frames[-1]["data"] is True and all(frame["code"] == 0 for frame in frames), frames
    else:
        assert response.json()["code"] == 0, response.text
    captured = str(ctx.provider["calls"][-1]["history"])
    assert ("submitted branch question" in captured) is full
    assert ("server question" in captured) is not full
    saved = ctx.read_session(sid)
    assert saved is not None and before is not None
    assert saved["message"][-2] == submitted[-1]
    assert saved["message"][-1]["role"] == "assistant"
    assert ("server question" in str(saved["message"])) is not full
    assert ctx.request("GET", f"/chats/{chat['id']}/sessions/{sid}").json()["data"]["messages"] == saved["message"]


@pytest.mark.parametrize("stream", [False, True])
def test_openai_session_hints_leave_existing_session_unchanged(rest_chat_contract: RestChatContract, stream: bool) -> None:
    ctx = rest_chat_contract
    chat = ctx.create_chat(credential="api_key", prompt_config={"system": "Answer directly", "parameters": []})
    sid = ctx.request("POST", f"/chats/{chat['id']}/sessions", credential="api_key", json={}).json()["data"]["id"]
    before = ctx.snapshot()
    for nested in (False, True):
        body: dict[str, Any] = {"model": "model", "messages": [{"role": "user", "content": "do not save"}], "stream": stream}
        body.update({"extra_body": {"session_id": sid}} if nested else {"session_id": sid})
        response = ctx.request("POST", f"/openai/{chat['id']}/chat/completions", credential="api_key", json=body)
        assert response.status_code == 200 and '"session_id"' not in response.text
        if stream:
            frames = sse_frames(response)
            assert frames[-1] == "[DONE]" and frames[-2]["choices"][0]["finish_reason"] == "stop", frames
        else:
            assert response.json()["object"] == "chat.completion", response.text
        assert ctx.snapshot() == before
    assert len(ctx.provider["calls"]) == 2


def test_invalid_rest_contract_has_no_committed_or_provider_side_effects(rest_chat_contract: RestChatContract) -> None:
    ctx = rest_chat_contract
    chat = ctx.create_chat()
    sid = ctx.request("POST", f"/chats/{chat['id']}/sessions", json={}).json()["data"]["id"]
    before = ctx.snapshot()
    for invalid in (
        {"pass_all_history_messages": "false"},
        {"session_id": sid, "conversation_id": "conflicting"},
        {"messages": [{"role": "user", "content": 1}]},
        {"files": ["invalid"]},
        {"files": None},
    ):
        response = ctx.request("POST", "/chat/completions", json={"chat_id": chat["id"], "session_id": sid, "question": "deny", "stream": False, **invalid})
        assert response.status_code == 422, response.text
        assert ctx.snapshot() == before and ctx.provider["calls"] == []
    missing = ctx.request(
        "POST", "/chat/completions", json={"chat_id": chat["id"], "session_id": sid, "question": "deny", "stream": False, "files": [{"id": uuid4().hex, "created_by": ctx.runtime["owners"][1]}]}
    )
    assert missing.status_code == 200 and missing.json()["code"] != 0, missing.text
    assert ctx.snapshot() == before and ctx.provider["calls"] == []


def test_actual_admin_client_appends_two_latest_messages(rest_chat_contract: RestChatContract, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import importlib
    import sys
    from pathlib import Path
    from urllib.parse import urlsplit

    ctx = rest_chat_contract
    chat = ctx.create_chat(prompt_config={"system": "Answer directly", "parameters": []})
    sid = ctx.request("POST", f"/chats/{chat['id']}/sessions", json={}).json()["data"]["id"]
    route = sys.modules["api.apps.restful_apis.chat"]
    real_chat = route.async_chat

    async def with_final_citation(dialog: Any, messages: list[dict[str, Any]], *args: Any, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        async for event in real_chat(dialog, messages, *args, **kwargs):
            if event.get("final") and messages[-1]["content"] == "CLI second":
                event = {**event, "answer": "Controlled ##0$$ answer"}
            yield event

    monkeypatch.setattr(route, "async_chat", with_final_citation)
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "admin/client"))
    admin, http = importlib.import_module("multirag_client"), importlib.import_module("http_client")
    address = urlsplit(ctx.runtime["base"])
    transport = http.HttpClient(host=address.hostname, port=address.port)
    # CLI web auth stores the complete Authorization header returned by login.
    transport.login_token = f"Bearer {ctx.runtime['jwt']}"
    client = admin.MultiRAGClient(transport, "user")
    for question in ("CLI first", "CLI second"):
        client.chat_on_session({"chat_name": chat["name"], "session_id": sid, "message": question})
        output = capsys.readouterr().out
        assert output.count("Controlled answer") == 1
        assert "Controlled ##0$$ answer" not in output
    saved = ctx.read_session(sid)
    assert saved is not None
    assert [message["content"] for message in saved["message"] if message["role"] == "user"] == ["CLI first", "CLI second"]
    assert saved["message"][-1]["content"] == "Controlled ##0$$ answer"


def test_question_attachment_uses_uploaded_authority_and_committed_descriptor(rest_chat_contract: RestChatContract) -> None:
    ctx = rest_chat_contract
    chat = ctx.create_chat(prompt_config={"system": "Answer directly", "parameters": []})
    uploaded = ctx.request("POST", "/documents/upload", files={"file": ("authority.txt", b"owned attachment content", "text/plain")}).json()
    assert uploaded["code"] == 0, uploaded
    descriptor = uploaded["data"]
    forged = {**descriptor, "created_by": "foreign-user", "name": "forged.txt", "mime_type": "image/png"}
    response = ctx.request("POST", "/chat/completions", json={"chat_id": chat["id"], "question": "read attached", "files": [forged], "stream": False})
    assert response.status_code == 200 and response.json()["code"] == 0, response.text
    saved = ctx.read_session(response.json()["data"]["session_id"])
    assert saved is not None and saved["message"][-2]["files"] == [descriptor]
    assert "owned attachment content" in ctx.provider["calls"][-1]["system"]
    before, count = ctx.snapshot(), len(ctx.provider["calls"])
    denied = ctx.request("POST", "/chat/completions", credential="api_key", json={"question": "read foreign", "files": [descriptor], "stream": False})
    assert denied.status_code == 200 and denied.json()["code"] != 0, denied.text
    assert ctx.snapshot() == before and len(ctx.provider["calls"]) == count


@pytest.mark.parametrize("stream", [False, True])
def test_saved_empty_and_explicit_model_resolution_without_config_mutation(rest_chat_contract: RestChatContract, monkeypatch: pytest.MonkeyPatch, stream: bool) -> None:
    import core.llm as providers
    from api.db.db_models import LLM, Dialog, Tenant
    from tests.support.registered_model import register_model

    ctx = rest_chat_contract
    selected: list[str] = []
    received: list[tuple[str, str, float, str]] = []
    settings: list[dict[str, Any]] = []

    class SelectedChat:
        def __init__(self, key: str, model: str, **kwargs: Any) -> None:
            assert key == "controlled"
            self.model = model
            selected.append(model)

        def record_branch(self, history: list[dict[str, Any]], gen_conf: dict[str, Any]) -> None:
            settings.append(dict(gen_conf))
            if len(history) == 3:
                received.append((self.model, history[1]["content"], gen_conf["temperature"], gen_conf["thinking"]))

        async def async_chat(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> tuple[str, int]:
            self.record_branch(history, gen_conf)
            return "selected", 0

        async def async_chat_streamly(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> Any:
            self.record_branch(history, gen_conf)
            yield "selected"
            yield 0

    monkeypatch.setitem(providers.ChatModel, ctx.factory, SelectedChat)
    # The shared fixture already owns all rows for this exact factory/tenant.
    ctx.runtime["journal"].event("reserve-chat-models", factory=ctx.factory, owner=ctx.runtime["owners"][0], names=["saved", "override"])
    with Session(ctx.runtime["engine"]) as db:
        ids = {}
        for model in ("saved", "override"):
            db.add(LLM(fid=ctx.factory, llm_name=model, mdl_type="chat", tags="CHAT", max_tokens=8192, is_tools=False))
            row = register_model(db, tenant_id=ctx.runtime["owners"][0], provider_name=ctx.factory, model_name=model, api_key="controlled")
            ids[model] = row.id
        db.commit()
    chat = ctx.create_chat(llm_id=ids["saved"], prompt_config={"system": "Answer directly", "parameters": [], "refine_multiturn": False})
    saved = ctx.read_chat(chat["id"])
    assert saved["tenant_llm_id"] == ids["saved"]
    # Numeric tenant defaults are authoritative even when the old name is stale.
    ctx.runtime["journal"].event("reserve-tenant-default-update", owner=ctx.runtime["owners"][0], fields=["llm_id"])
    with Session(ctx.runtime["engine"]) as db:
        db.execute(sa.update(Tenant).where(Tenant.id == ctx.runtime["owners"][0]).values(llm_id="stale-default"))
        db.commit()
    for override, expected in ((None, "saved"), (ids["override"], "override")):
        body: dict[str, Any] = {"chat_id": chat["id"], "question": "select", "stream": stream}
        if override:
            body["llm_id"] = override
        response = ctx.request("POST", "/chat/completions", json=body)
        if stream:
            assert sse_frames(response)[-1]["data"] is True, response.text
        else:
            assert response.json()["code"] == 0, response.text
        assert selected[-1] == expected
        assert ctx.read_chat(chat["id"]) == saved
    before = ctx.snapshot()
    for model, temperature, thinking in (("saved", 0, "disabled"), ("override", 0.6, "enabled"), ("saved", 0, "disabled")):
        response = ctx.request(
            "POST",
            "/chat/completions",
            json={
                "chat_id": chat["id"],
                "llm_id": ids[model],
                "store_history_messages": False,
                "stream": stream,
                "temperature": temperature,
                "thinking": thinking,
                "messages": [{"role": "user", "content": "First"}, {"role": "assistant", "content": model}, {"role": "user", "content": "Next"}],
            },
        )
        if stream:
            assert sse_frames(response)[-1]["data"] is True, response.text
        else:
            assert response.json()["code"] == 0, response.text
        assert ctx.snapshot() == before
    assert received == [("saved", "saved", 0, "disabled"), ("override", "override", 0.6, "enabled"), ("saved", "saved", 0, "disabled")]
    calls = len(selected)
    denied = ctx.request("POST", "/chat/completions", json={"chat_id": chat["id"], "question": "deny", "llm_id": f"unknown@{ctx.factory}", "stream": stream})
    assert denied.json()["code"] != 0 and len(selected) == calls
    assert ctx.snapshot() == before
    params = dict.fromkeys(("temperature", "top_p", "presence_penalty", "frequency_penalty"), 0)
    result = ctx.request("PUT", f"/chats/{chat['id']}", json={"llm_id": ids["override"], "llm_setting": params})
    assert result.json()["code"] == 0
    updated = ctx.read_chat(chat["id"])
    assert updated["llm_id"] == updated["tenant_llm_id"] == ids["override"]
    assert params.items() <= updated["llm_setting"].items()
    response = ctx.request("POST", "/chat/completions", json={"chat_id": chat["id"], "question": "changed", "stream": stream})
    if stream:
        assert sse_frames(response)[-1]["data"] is True, response.text
    else:
        assert response.json()["code"] == 0, response.text
    assert len(selected) == calls + 1 and selected[-1] == "override"
    assert params.items() <= settings[-1].items()
    assert ctx.read_chat(chat["id"]) == updated
    ctx.runtime["journal"].event("reserve-chat-update", chat_id=chat["id"], fields=["llm_id", "tenant_llm_id"])
    with Session(ctx.runtime["engine"]) as db:
        db.execute(sa.update(Dialog).where(Dialog.id == chat["id"]).values(llm_id="", tenant_llm_id=None))
        db.commit()
    empty = ctx.read_chat(chat["id"])
    response = ctx.request("POST", "/chat/completions", json={"chat_id": chat["id"], "question": "default", "stream": stream})
    if stream:
        assert sse_frames(response)[-1]["data"] is True, response.text
    else:
        assert response.json()["code"] == 0, response.text
    assert selected[-1] == "chat" and ctx.read_chat(chat["id"]) == empty
    before = ctx.snapshot()
    response = ctx.request("POST", "/chat/completions", json={"question": "numeric default direct", "stream": stream})
    if stream:
        assert sse_frames(response)[-1]["data"] is True, response.text
    else:
        assert response.json()["code"] == 0, response.text
    assert selected[-1] == "chat" and ctx.snapshot() == before


@pytest.mark.parametrize("stream", [False, True])
def test_actual_openai_sdk_text_parts_rejections_and_sql_readback(rest_chat_contract: RestChatContract, stream: bool) -> None:
    from openai import OpenAI

    ctx = rest_chat_contract
    chat = ctx.create_chat(credential="api_key", prompt_config={"system": "Answer directly", "parameters": []})
    before = ctx.snapshot()
    with OpenAI(api_key=ctx.runtime["api_key"], base_url=f"{ctx.runtime['base']}/api/v1/openai/{chat['id']}", max_retries=0) as sdk:
        result = sdk.chat.completions.create(model="model", messages=[{"role": "user", "content": [{"type": "text", "text": "Hello"}, {"type": "text", "text": "World"}]}], stream=stream)
        if stream:
            chunks = list(result)
            assert chunks[-1].choices[0].finish_reason == "stop"
            assert "".join(chunk.choices[0].delta.content or "" for chunk in chunks) == "Controlled answer"
        else:
            assert result.choices[0].message.content == "Controlled answer"
    assert ctx.provider["calls"][-1]["history"][-1]["content"] == "Hello\nWorld"
    assert ctx.snapshot() == before
    count = len(ctx.provider["calls"])
    for bad in (None, 0, {}, [None], [{"type": "text", "text": 0}], [{"type": "text", "text": "keep"}, {"type": "image_url", "image_url": {"url": "http://example.invalid/image.png"}}]):
        response = ctx.request("POST", f"/openai/{chat['id']}/chat/completions", credential="api_key", json={"model": "model", "messages": [{"role": "user", "content": bad}], "stream": stream})
        assert response.json()["code"] != 0 and len(ctx.provider["calls"]) == count
        assert ctx.snapshot() == before
    ctx.provider["failure"] = True
    response = ctx.request(
        "POST",
        f"/openai/{chat['id']}/chat/completions",
        credential="api_key",
        json={"model": "model", "messages": [{"role": "user", "content": [{"type": "text", "text": "failure"}]}], "stream": stream},
    )
    if stream:
        frames = sse_frames(response)
        assert frames[-1] == "[DONE]" and "error" in frames[-2]
        assert not any(isinstance(frame, dict) and frame.get("choices", [{}])[0].get("finish_reason") == "stop" for frame in frames[:-1])
    else:
        assert response.json()["code"] != 0
    assert ctx.snapshot() == before


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("protocol", ["rest", "openai"])
def test_chat_numeric_wire_boundary_and_independent_sql_readback(rest_chat_contract: RestChatContract, monkeypatch: pytest.MonkeyPatch, stream: bool, protocol: str) -> None:
    import sys

    import numpy as np

    ctx = rest_chat_contract
    chat = ctx.create_chat(credential="api_key", prompt_config={"system": "Answer directly", "parameters": []})
    before = ctx.snapshot()
    route = sys.modules[f"api.apps.restful_apis.{'chat' if protocol == 'rest' else 'openai'}"]
    source = {
        "answer": "numeric answer",
        "reference": {
            "chunks": [
                {
                    "chunk_id": "c",
                    "document_id": "doc",
                    "similarity": np.float32("nan"),
                    "vector_similarity": float("-inf"),
                    "term_similarity": np.float16(0),
                    "positions": [[np.int64(0), np.int64(2)]],
                }
            ]
        },
        "final": True,
    }

    async def controlled_chat(*args: Any, **kwargs: Any) -> Any:
        yield source

    def reject_constant(value: str) -> Any:
        raise AssertionError(f"Invalid JSON numeric token {value}")

    # This case controls the orchestration output, not a real retrieval engine.
    # Authentication, dialog lookup, HTTP serialization and SQL readback are real.
    monkeypatch.setattr(route, "async_chat", controlled_chat)
    path = "/chat/completions" if protocol == "rest" else f"/openai/{chat['id']}/chat/completions"
    response = ctx.request("POST", path, credential="api_key", json={"model": "model", "messages": [{"role": "user", "content": "numeric"}], "reference": True, "stream": stream})
    assert response.status_code == 200
    if stream:
        frames = [json.loads(line[5:], parse_constant=reject_constant) if line[5:] != "[DONE]" else "[DONE]" for line in response.text.splitlines() if line.startswith("data:")]
        if protocol == "rest":
            assert frames[-1]["data"] is True
            references = frames[-2]["data"]["reference"]["chunks"]
        else:
            assert frames[-1] == "[DONE]" and frames[-2]["choices"][0]["finish_reason"] == "stop"
            references = frames[-2]["choices"][0]["delta"]["reference"]
    else:
        body = json.loads(response.text, parse_constant=reject_constant)
        references = body["data"]["reference"]["chunks"] if protocol == "rest" else body["choices"][0]["message"]["reference"]
    assert references[0]["similarity"] is None and references[0]["vector_similarity"] is None
    assert references[0]["term_similarity"] == 0 and references[0]["positions"] == [[0, 2]]
    assert np.isnan(source["reference"]["chunks"][0]["similarity"])
    assert ctx.snapshot() == before


@pytest.mark.parametrize("stream", [False, True])
def test_authorized_server_session_groups_real_sdk_observations_across_entrypoints(rest_chat_contract: RestChatContract, monkeypatch: pytest.MonkeyPatch, stream: bool) -> None:
    import hashlib
    from types import SimpleNamespace

    from langfuse import Langfuse
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from api.db.services import dialog_service, tenant_llm_service

    ctx = rest_chat_contract
    owner = ctx.runtime["owners"][0]
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    client = Langfuse(public_key="pk-" + uuid4().hex, secret_key="fixture", base_url="http://langfuse.invalid", tracer_provider=provider, span_exporter=exporter)
    keys = SimpleNamespace(public_key="pk-fixture", secret_key="fixture", host="http://langfuse.invalid")
    monkeypatch.setattr(tenant_llm_service.TenantLangfuseService, "filter_by_tenant", lambda *_args, **_kw: keys)
    monkeypatch.setattr(tenant_llm_service, "Langfuse", lambda **_kwargs: client)
    monkeypatch.setattr(dialog_service, "Langfuse", lambda **_kwargs: client)
    try:
        chat = ctx.create_chat(prompt_config={"system": "Answer directly", "parameters": [], "refine_multiturn": True})
        sid = ctx.request("POST", f"/chats/{chat['id']}/sessions", json={}).json()["data"]["id"]
        for index in range(2):
            response = ctx.request("POST", "/chat/completions", json={"chat_id": chat["id"], "session_id": sid, "question": f"turn {index}", "stream": stream, "trace_user_id": "forged-user"})
            assert response.status_code == 200, response.text
            frames = sse_frames(response) if stream else [response.json()]
            assert all(frame["code"] == 0 for frame in frames), frames
            assert ctx.read_session(sid)["message"][-1]["content"] == "Controlled answer"
        ctx.runtime["journal"].event("reserve-legacy-trace-request", owner=owner, session=sid)
        legacy = requests.post(
            f"{ctx.runtime['base']}/v1/conversation/completion",
            headers={"Authorization": f"Bearer {ctx.runtime['jwt']}"},
            json={"conversation_id": sid, "messages": [{"role": "user", "content": "legacy turn"}], "stream": stream},
            timeout=30,
        )
        assert legacy.status_code == 200, legacy.text
        legacy_frames = sse_frames(legacy) if stream else [legacy.json()]
        assert all(frame["retcode"] == 0 for frame in legacy_frames), legacy_frames
        assert ctx.read_session(sid)["message"][-1]["content"] == "Controlled answer"
        client.flush()
        spans = exporter.get_finished_spans()
        expected = hashlib.sha256(json.dumps([owner, owner, sid], ensure_ascii=False).encode()).hexdigest()
        assert len(spans) >= 6
        assert all(span.attributes.get("session.id") == expected for span in spans), [(span.name, span.attributes.get("session.id")) for span in spans]
        assert len({span.context.trace_id for span in spans}) == 3
        # Trace metadata cannot appear in the provider's generation config/history.
        assert "forged-user" not in json.dumps(ctx.provider["calls"])
        before = ctx.snapshot()
        count = len(spans)
        denied = ctx.request("POST", "/chat/completions", json={"chat_id": uuid4().hex, "session_id": sid, "question": "denied", "stream": False})
        assert denied.status_code == 200 and denied.json()["code"] != 0
        assert ctx.snapshot() == before
        client.flush()
        assert len(exporter.get_finished_spans()) == count
        ctx.runtime["journal"].event("trace-session-readback", session=sid, trace_count=3, observations=count, independent_history=True, denied_no_side_effect=True)
    finally:
        client.shutdown()
        provider.shutdown()


@pytest.mark.parametrize("stream", [False, True])
def test_weighted_reference_survives_committed_session_and_reopen(rest_chat_contract: RestChatContract, monkeypatch: pytest.MonkeyPatch, stream: bool) -> None:
    import sys

    import numpy as np

    ctx = rest_chat_contract
    chat = ctx.create_chat(credential="jwt", prompt_config={"system": "Answer directly", "parameters": []})
    source = {
        "chunk_id": "c",
        "content": "fallback",
        "content_with_weight": "weighted text",
        "similarity": np.float32("nan"),
        "vector_similarity": float("-inf"),
        "term_similarity": np.float32(0.25),
        "positions": [[np.int64(0), np.int64(2)]],
    }

    async def controlled_chat(*args: Any, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        yield {"answer": "numeric answer", "reference": {"chunks": [source]}, "final": True}

    monkeypatch.setattr(sys.modules["api.apps.restful_apis.chat"], "async_chat", controlled_chat)
    response = ctx.request("POST", "/chat/completions", credential="jwt", json={"chat_id": chat["id"], "question": "Cite this", "stream": stream})
    assert response.status_code == 200
    if stream:
        frames = sse_frames(response)
        assert isinstance(frames[-1], dict) and frames[-1]["data"] is True
        result = frames[-2]
    else:
        result = response.json()
    assert isinstance(result, dict) and result["code"] == 0
    data = result["data"]
    sid = data["session_id"]
    saved = ctx.read_session(sid)
    assert saved and saved["reference"][-1] == data["reference"]
    reopened = ctx.request("GET", f"/chats/{chat['id']}/sessions/{sid}", credential="jwt").json()
    assert reopened["code"] == 0 and reopened["data"]["reference"][-1] == saved["reference"][-1]
    chunk = saved["reference"][-1]["chunks"][0]
    assert chunk["content"] == "weighted text" and chunk["positions"] == [[0, 2]]
    assert chunk["similarity"] is None and chunk["vector_similarity"] is None and chunk["term_similarity"] == 0.25
    assert np.isnan(source["similarity"]) and np.isinf(source["vector_similarity"])


@pytest.mark.parametrize(("stream", "legacy"), [(True, True), (True, False), (False, False)])
def test_final_completion_replaces_partial_citations_and_commits_decorated_answer(rest_chat_contract: RestChatContract, monkeypatch: pytest.MonkeyPatch, stream: bool, legacy: bool) -> None:
    import sys

    ctx = rest_chat_contract
    chat = ctx.create_chat(credential="jwt", prompt_config={"system": "Internal instructions", "parameters": []})
    final = {
        "answer": "Marigold ##0$$",
        "reference": {
            "chunks": [{"chunk_id": "source", "content_with_weight": "Marigold is a model.", "doc_id": "doc", "docnm_kwd": "paper.pdf"}],
            "doc_aggs": [{"doc_id": "doc", "doc_name": "paper.pdf", "count": 1}],
            "total": 1,
        },
        "prompt": "\n\n### Query:\nDescribe Marigold",
        "audio_binary": "6162",
        "created_at": 1781234567.0,
        "final": True,
    }

    async def controlled_chat(*args: Any, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        if stream:
            yield {"answer": "Marigold", "reference": {"chunks": [], "doc_aggs": []}, "final": False}
        yield final

    monkeypatch.setattr(sys.modules["api.apps.restful_apis.chat"], "async_chat", controlled_chat)
    response = ctx.request("POST", "/chat/completions", credential="jwt", json={"chat_id": chat["id"], "question": "Describe Marigold", "stream": stream, "legacy": legacy})
    assert response.status_code == 200
    if stream:
        frames = sse_frames(response)
        assert len(frames) == 3 and frames[-1]["data"] is True
        assert frames[0]["data"]["answer"] == "Marigold" and not frames[0]["data"]["reference"]["chunks"]
        result = frames[-2]
    else:
        result = response.json()
    assert isinstance(result, dict) and result["code"] == 0
    data = result["data"]
    assert all(data[key] == final[key] for key in ("answer", "final", "prompt", "audio_binary", "created_at"))
    assert data["chat_id"] == chat["id"] and data["id"] and data["session_id"]
    reference = data["reference"]
    assert reference["chunks"][0]["content"] == "Marigold is a model."
    assert reference["doc_aggs"] == final["reference"]["doc_aggs"] and reference["total"] == 1
    saved = ctx.read_session(data["session_id"])
    assert saved and saved["reference"][-1] == reference
    assert saved["message"][-1]["content"] == final["answer"] and saved["message"][-1]["id"] == data["id"]
    assert "prompt" not in saved["message"][-1] and "audio_binary" not in saved["message"][-1]
    reopened = ctx.request("GET", f"/chats/{chat['id']}/sessions/{data['session_id']}", credential="jwt").json()
    assert reopened["code"] == 0 and reopened["data"]["reference"][-1] == saved["reference"][-1]
    assert reopened["data"]["messages"][-1]["content"] == final["answer"]


@pytest.mark.parametrize("stream", [True, False])
def test_thinking_override_is_distinct_from_retrieval_and_does_not_mutate_the_chat(rest_chat_contract: RestChatContract, stream: bool) -> None:
    ctx = rest_chat_contract
    for settings, inherited in (({}, "disabled"), ({"thinking": "enabled"}, "enabled"), ({"thinking": "disabled"}, "disabled")):
        chat = ctx.create_chat(llm_setting=settings, prompt_config={"system": "Compare", "parameters": [], "refine_multiturn": False})
        saved = ctx.read_chat(chat["id"])
        before = ctx.snapshot()
        for mode, expected in ((None, inherited), ("enabled", "enabled"), ("disabled", "disabled"), ("default", "disabled"), (None, inherited)):
            body: dict[str, Any] = {"chat_id": chat["id"], "messages": [{"role": "user", "content": "Question"}], "stream": stream, "store_history_messages": False, "reasoning": 0, "temperature": 0}
            if mode is not None:
                body["thinking"] = mode
            response = ctx.request("POST", "/chat/completions", json=body)
            if stream:
                assert sse_frames(response)[-1]["data"] is True, response.text
            else:
                assert response.json()["code"] == 0, response.text
            sent = ctx.provider["calls"][-1]["gen_conf"]
            assert sent["thinking"] == expected and sent["temperature"] == 0
            assert ctx.read_chat(chat["id"]) == saved and ctx.snapshot() == before


@pytest.mark.parametrize("credential", ["jwt", "api_key"])
def test_comparison_is_request_local_and_never_writes_session_history(rest_chat_contract: RestChatContract, credential: str) -> None:
    ctx = rest_chat_contract
    chat = ctx.create_chat(credential=credential, llm_setting={"temperature": 0.55}, prompt_config={"system": "Compare", "parameters": [], "refine_multiturn": False})
    original = ctx.request("POST", f"/chats/{chat['id']}/sessions", credential=credential, json={}).json()["data"]
    before = ctx.snapshot()
    messages = [
        {"role": "user", "content": "First question"},
        {"role": "assistant", "content": "Only my reply"},
        {"role": "user", "content": "Follow-up", "id": uuid4().hex},
    ]
    other = "api_key" if credential == "jwt" else "jwt"
    request = {
        "chat_id": chat["id"],
        "messages": messages,
        "llm_id": ctx.model_id("chat", credential=credential),
        "store_history_messages": False,
        "thinking": "disabled",
        "reasoning": 0,
        "internet": False,
        "temperature": 0,
        "stream": False,
    }
    assert ctx.request("POST", "/chat/completions", credential=credential, json={"chat_id": chat["id"], "store_history_messages": False, "question": "no messages"}).status_code == 422
    for invalid in (False, True, None, "", "enable", "default ", 0, {"type": "enabled"}):
        denied = ctx.request("POST", "/chat/completions", credential=credential, json={**request, "thinking": invalid})
        assert denied.status_code == 422, denied.text
        assert ctx.provider["calls"] == [] and ctx.snapshot() == before
    for update in (
        {"session_id": original["id"]},
        {"conversation_id": original["id"]},
        {"store_history_messages": 0},
        {"store_history_messages": True},
        {"store_history_messages": None},
        {"store_history_messages": "false"},
        {"pass_all_history_messages": False},
        {"pass_all_history_messages": True},
        {"pass_all_history": True},
        {"store_history": False},
        {"messages": []},
        {"messages": [{"role": "assistant", "content": "not a question"}]},
    ):
        response = ctx.request("POST", "/chat/completions", credential=credential, json={**request, **update})
        assert response.status_code == 422, response.text
    assert ctx.request("POST", "/chat/completions", credential=other, json=request).json()["code"] != 0
    for update in ({"llm_id": ctx.model_id("chat", credential=other)}, {"files": [{"id": uuid4().hex}]}):
        assert ctx.request("POST", "/chat/completions", credential=credential, json={**request, **update}).json()["code"] != 0
    assert ctx.provider["calls"] == [] and ctx.snapshot() == before
    for stream in (True, False):
        response = ctx.request("POST", "/chat/completions", credential=credential, json={**request, "stream": stream})
        if stream:
            frames = sse_frames(response)
            assert frames[-1]["data"] is True, frames
            assert all(not frame["data"]["session_id"] for frame in frames[:-1])
            answer = frames[-2]["data"]
        else:
            assert response.json()["code"] == 0, response.text
            answer = response.json()["data"]
        assert not answer["session_id"] and answer["chat_id"] == chat["id"] and answer["id"] == messages[-1]["id"]
        assert ctx.snapshot() == before
        call = ctx.provider["calls"][-1]
        assert call["gen_conf"]["temperature"] == 0 and call["gen_conf"]["thinking"] == "disabled"
        assert not {"store_history_messages", "pass_all_history_messages", "store_history", "pass_all_history"}.intersection(call["gen_conf"])
        assert [msg["content"] for msg in call["history"]] == [msg["content"] for msg in messages]
    ctx.provider["failure"] = True
    failed = ctx.request("POST", "/chat/completions", credential=credential, json=request)
    assert failed.json()["code"] != 0 and ctx.snapshot() == before


@pytest.mark.parametrize("credential", ["jwt", "api_key"])
def test_empty_search_returns_one_answer_across_completion_protocols(rest_chat_contract: RestChatContract, monkeypatch: pytest.MonkeyPatch, credential: str) -> None:
    from api.db.db_models import Knowledgebase
    from common import settings

    ctx = rest_chat_contract
    kb = ctx.datasets["parsed" if credential == "jwt" else "foreign"]
    with Session(ctx.runtime["engine"]) as db:
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == kb).values(embd_id=""))
        db.commit()
    searches: list[str] = []

    async def empty_search(query: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["kb_ids"] == [kb]
        searches.append(query)
        return {"total": 0, "chunks": [], "doc_aggs": []}

    monkeypatch.setattr(settings.retriever, "retrieval", empty_search)
    fallback = '<abc> & &lt; 二 < 三\n<b title="a > b">none</b>'
    config = {"system": "Answer from {knowledge}", "parameters": [{"key": "knowledge"}], "empty_response": fallback, "refine_multiturn": False}
    chat = ctx.create_chat(credential=credential, dataset_ids=[kb], prompt_config=config)
    chat_id = chat["id"]
    initial = ctx.snapshot()
    question = "What does the document say?"
    for invalid in (-1, 5, 1.5, "2", [], {}):
        response = ctx.request("POST", "/chat/completions", credential=credential, json={"chat_id": chat_id, "question": question, "reasoning": invalid})
        assert response.status_code == 422
    assert ctx.snapshot() == initial and not ctx.provider["calls"] and not searches

    for stream in (False, True):
        for legacy in (False, True):
            body = {"chat_id": chat_id, "question": question, "stream": stream, "legacy": legacy, "reasoning": 0}
            response = ctx.request("POST", "/chat/completions", credential=credential, json=body)
            assert response.status_code == 200
            if stream:
                events = sse_frames(response)
                assert events[-1]["data"] is True and all(frame["code"] == 0 for frame in events), events
                data = events[-2]["data"]
                assert data["final"] and data["answer"] == (fallback if legacy else "")
                assert "".join(frame["data"]["answer"] for frame in events[:-2]) == fallback
            else:
                result = response.json()
                assert result["code"] == 0, result
                data = result["data"]
                assert data["answer"] == fallback
            assert not data["reference"]["chunks"]
            saved = ctx.read_session(data["session_id"])
            assert saved and saved["message"][-1]["content"] == fallback
            assert saved["message"][-1]["id"] == data["id"] and saved["reference"][-1] == data["reference"]

        # The OpenAI surface emits only deltas. Its finish frame and usage must
        # not append the session protocol's full answer a second time.
        if credential == "api_key":
            before = ctx.snapshot()
            payload = {"model": "model", "messages": [{"role": "user", "content": question}], "stream": stream}
            response = ctx.request("POST", f"/openai/{chat_id}/chat/completions", credential=credential, json=payload)
            assert response.status_code == 200
            if stream:
                frames = sse_frames(response)
                assert frames[-1] == "[DONE]" and frames[-2]["choices"][0]["finish_reason"] == "stop", frames
                assert "".join(frame["choices"][0]["delta"].get("content") or "" for frame in frames[:-1]) == fallback
                usage = frames[-2]["usage"]
            else:
                result = response.json()
                assert result["choices"][0]["message"]["content"] == fallback
                usage = result["usage"]
            assert usage["completion_tokens"] == num_tokens_from_string(fallback)
            assert ctx.snapshot() == before
    assert len(searches) == (6 if credential == "api_key" else 4)
    assert not ctx.provider["calls"] and ctx.snapshot()["chats"] == initial["chats"]

    no_fallback = ctx.create_chat(credential=credential, dataset_ids=[kb], prompt_config={**config, "empty_response": ""})
    response = ctx.request("POST", "/chat/completions", credential=credential, json={"chat_id": no_fallback["id"], "question": question, "stream": False})
    assert response.json()["data"]["answer"] == "Controlled answer"
    assert len(ctx.provider["calls"]) == 1


def test_user_attachments_provide_context_without_retrieved_passages(rest_chat_contract: RestChatContract, monkeypatch: pytest.MonkeyPatch) -> None:
    from io import BytesIO

    from PIL import Image

    from api.db.db_models import Knowledgebase
    from common import settings

    ctx = rest_chat_contract
    kb = ctx.datasets["parsed"]
    with Session(ctx.runtime["engine"]) as db:
        db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == kb).values(embd_id=""))
        db.commit()
    queries: list[str] = []

    async def no_passages(query: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["kb_ids"] == [kb]
        queries.append(query)
        return {"total": 0, "chunks": [], "doc_aggs": []}

    monkeypatch.setattr(settings.retriever, "retrieval", no_passages)
    literal = "literal notes {knowledge} and {topic}"
    png = BytesIO()
    Image.new("RGB", (4, 3), "blue").save(png, format="PNG")
    files = ctx.request("POST", "/documents/upload", files=[("file", ("notes.txt", literal.encode(), "text/plain")), ("file", ("photo.png", png.getvalue(), "image/png"))]).json()
    assert files["code"] == 0, files
    text, image = files["data"]
    config = {"system": "Answer from {knowledge}", "parameters": [{"key": "knowledge"}], "empty_response": "No matches", "refine_multiturn": False}
    chat = ctx.create_chat(dataset_ids=[kb], prompt_config=config)
    question = "Read the attachment"
    base = {"chat_id": chat["id"], "question": question}
    for selected in ([], [text], [image], [text, image]):
        for stream in (False, True):
            before = len(ctx.provider["calls"])
            payload = [{k: d[k] for k in ("id", "created_by", "name", "mime_type")} for d in selected]
            response = ctx.request("POST", "/chat/completions", json={**base, "files": payload, "stream": stream})
            assert response.status_code == 200
            if stream:
                frames = sse_frames(response)
                assert frames[-1]["data"] is True and all(frame["code"] == 0 for frame in frames), frames
                answer = "".join(frame["data"]["answer"] for frame in frames[:-2])
                data = frames[-2]["data"]
                assert data["final"] is True
            else:
                parsed = response.json()
                assert parsed["code"] == 0, parsed
                data = parsed["data"]
                answer = data["answer"]
            assert answer == ("Controlled answer" if selected else "No matches")
            assert not data["reference"]["chunks"]
            saved = ctx.read_session(data["session_id"])
            assert saved and saved["message"][-1]["content"] == answer
            assert saved["message"][-2]["content"] == question
            assert len(ctx.provider["calls"]) == before + bool(selected)
            if selected:
                assert saved["message"][-2]["files"] == selected
                wire = ctx.provider["calls"][-1]
                assert (literal in wire["system"]) == (text in selected)
                assert ("data:image/png" in str(wire["history"][-1]["content"])) == (image in selected)
    assert queries == [question] * 8
    sid = ctx.request("POST", f"/chats/{chat['id']}/sessions", json={}).json()["data"]["id"]
    prior = ctx.read_session(sid)
    ctx.provider["failure"] = True
    failed = ctx.request("POST", "/chat/completions", json={**base, "files": [text], "session_id": sid, "stream": True})
    frames = sse_frames(failed)
    assert frames[-1]["code"] != 0 and not any(frame.get("data") is True for frame in frames)
    assert ctx.read_session(sid) == prior


@pytest.mark.parametrize("stream", [False, True])
def test_chat_date_from_server_preserves_question_and_stored_template(rest_chat_contract: RestChatContract, stream: bool) -> None:
    ctx = rest_chat_contract
    prompt = {"system": "Now {date} / {date}", "parameters": [{"key": "date", "optional": False}], "refine_multiturn": False}
    chat = ctx.create_chat(prompt_config=prompt)
    before = ctx.read_chat(chat["id"])
    body = {"chat_id": chat["id"], "messages": [{"role": "user", "content": "Ask {date}", "id": uuid4().hex}], "stream": stream, "date": "forged"}
    start = datetime.now(UTC).replace(microsecond=0)
    with ctx.request("POST", "/chat/completions", json=body, stream=True) as resp:
        assert resp.status_code == 200
        if stream:
            frames = sse_frames(resp)
            assert frames[-1]["data"] is True and all(frame["code"] == 0 for frame in frames), frames
        else:
            assert resp.json()["code"] == 0, resp.text
    wire = ctx.provider["calls"][-1]
    left, right = wire["system"].removeprefix("Now ").split(" / ")
    assert left == right
    assert start <= datetime.strptime(left, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC) <= datetime.now(UTC)
    assert wire["history"][-1]["content"] == "Ask {date}"
    assert ctx.read_chat(chat["id"]) == before


@pytest.mark.parametrize("credential", ["jwt", "api_key"])
def test_comparison_uses_the_selected_instance_of_a_shared_model_name(rest_chat_contract: RestChatContract, credential: str, monkeypatch: pytest.MonkeyPatch) -> None:
    import core.llm as providers
    from api.db.db_models import TenantModelInstance
    from tests.support.registered_model import register_model

    ctx = rest_chat_contract
    original = ctx.model_id("chat", credential=credential)
    owner = ctx.runtime["owners"][credential == "api_key"]
    selected: list[str] = []

    class InstanceChat:
        def __init__(self, key: str, model: str, **kwargs: Any) -> None:
            assert model == "chat"
            self.label = {"controlled": "first", "controlled-alternate": "other"}[key]

        async def async_chat(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> tuple[str, int]:
            selected.append(self.label)
            return self.label, 0

        async def async_chat_streamly(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> AsyncIterator[str | int]:
            selected.append(self.label)
            yield self.label
            yield 0

    monkeypatch.setitem(providers.ChatModel, ctx.factory, InstanceChat)
    chat = ctx.create_chat(credential=credential, llm_id=original, prompt_config={"system": "Compare", "parameters": [], "refine_multiturn": False})
    ctx.runtime["journal"].event("reserve-chat-models", owner=owner, factory=ctx.factory, names=["chat"], instance="other")
    with Session(ctx.runtime["engine"]) as db:
        row = register_model(db, tenant_id=owner, provider_name=ctx.factory, model_name="chat", instance_name="other", api_key="controlled-alternate")
        alternate, instance = row.id, row.instance_id
        db.commit()
    assert original != alternate
    before = ctx.snapshot()
    body = {"chat_id": chat["id"], "store_history_messages": False, "messages": [{"role": "user", "content": "Which instance?"}]}
    for stream, reference, expected in [(True, alternate, "other"), (False, original, "first"), (False, alternate, "other"), (True, original, "first")]:
        response = ctx.request("POST", "/chat/completions", credential=credential, json={**body, "stream": stream, "llm_id": reference})
        if stream:
            frames = sse_frames(response)
            assert frames[-1]["data"] is True and all(frame["code"] == 0 for frame in frames)
            assert all(not frame["data"]["session_id"] for frame in frames[:-1])
            answer = frames[-2]["data"]
            assert answer["final"] is True and answer["answer"] == ""
            assert "".join(frame["data"]["answer"] for frame in frames[:-2]) == expected
        else:
            assert response.json()["code"] == 0
            answer = response.json()["data"]
            assert answer["answer"] == expected and not answer["session_id"]
        assert selected[-1] == expected
        assert ctx.snapshot() == before
    with Session(ctx.runtime["engine"]) as db:
        db.execute(sa.update(TenantModelInstance).where(TenantModelInstance.id == instance).values(status="inactive"))
        db.commit()
    denied = ctx.request("POST", "/chat/completions", credential=credential, json={**body, "stream": False, "llm_id": alternate})
    assert denied.json()["code"] != 0
    assert selected == ["other", "first", "other", "first"]
    assert ctx.snapshot() == before


@pytest.mark.parametrize("stream", [True, False])
def test_chat_limits_keep_window_and_output_separate(rest_chat_contract: RestChatContract, stream: bool) -> None:
    from api.db.db_models import TenantModel

    ctx = rest_chat_contract
    identifier = ctx.model_id("chat")
    with Session(ctx.runtime["engine"]) as db:
        registered = db.get_one(TenantModel, identifier)
        registered.extra = {**registered.extra, "max_tokens": 200000, "max_output": 64000}
        db.commit()
    chat = ctx.create_chat(llm_id=identifier, prompt_config={"system": "Answer directly", "parameters": [], "refine_multiturn": False})
    snapshot = ctx.snapshot()
    for requested, expected in ((None, 64000), (128, 128), (100000, 64000), (0, 0)):
        body: dict[str, Any] = {"chat_id": chat["id"], "messages": [{"role": "user", "content": "Question"}], "stream": stream, "store_history_messages": False}
        if requested is not None:
            body["max_tokens"] = requested
        response = ctx.request("POST", "/chat/completions", json=body)
        if stream:
            assert sse_frames(response)[-1]["data"] is True, response.text
        else:
            assert response.json()["code"] == 0, response.text
        assert ctx.provider["calls"][-1]["gen_conf"]["max_tokens"] == expected
        assert ctx.snapshot() == snapshot
    with Session(ctx.runtime["engine"]) as db:
        stored = db.get_one(TenantModel, identifier)
        assert (stored.max_tokens, stored.extra["max_output"]) == (200000, 64000)
