"""Live check of the model gateway against a real OpenAI-protocol model service.

Not collected by pytest. The script creates a scratch database, registers the
model named by the environment, names it in the catalog, issues a key, and calls it with
the OpenAI SDK through the gateway. The scratch database, which briefly holds
the upstream credential, is dropped at the end. No credential is printed.

    PYTHONPATH=. MODEL_GATEWAY_LIVE_API_KEY=... MODEL_GATEWAY_LIVE_CHAT_MODEL=<model> \
        uv run python tests/manual/model_gateway_live.py

Optional: MODEL_GATEWAY_LIVE_FACTORY (default ``OpenAI``),
MODEL_GATEWAY_LIVE_BASE_URL (default: the provider's own default),
MODEL_GATEWAY_LIVE_EMBEDDING_MODEL, MODEL_GATEWAY_LIVE_VISION_MODEL and
MODEL_GATEWAY_LIVE_RERANK_MODEL. The vision model is registered as
``image2text`` only and is asked about a picture; the rerank model has to put
the matching document first. MODEL_GATEWAY_LIVE_ANTHROPIC_MODEL, with
MODEL_GATEWAY_LIVE_ANTHROPIC_BASE_URL, registers a model of an
Anthropic-protocol service under the ``Anthropic`` provider with the same key
and calls it with the Anthropic SDK, complete and streamed.
MODEL_GATEWAY_LIVE_RESPONSES=1 also calls the chat model through the Responses
API, complete and streamed; the provider's service has to offer it.
"""

import base64
import os
import struct
import sys
import tempfile
import zlib
from pathlib import Path
from uuid import uuid4

import anthropic
import openai
from sqlalchemy.orm import Session

from tests.support.database import scratch_database
from tests.support.model_gateway import MANAGEMENT_PREFIX, anthropic_sdk, data_plane, logs, management, register_model, sdk
from tests.support.provider_instances import tenant

_PROMPT = [{"role": "user", "content": "Reply with the single word: pong"}]


def _red_square(side: int = 64) -> str:
    """A solid red PNG as a data URL; providers refuse images of only a few pixels."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = (b"\x00" + b"\xff\x00\x00" * side) * side
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")
    return "data:image/png;base64," + base64.b64encode(png).decode()


def main() -> int:
    api_key = os.environ.get("MODEL_GATEWAY_LIVE_API_KEY", "")
    chat_model = os.environ.get("MODEL_GATEWAY_LIVE_CHAT_MODEL", "")
    if not api_key or not chat_model:
        print("Set MODEL_GATEWAY_LIVE_API_KEY and MODEL_GATEWAY_LIVE_CHAT_MODEL.", file=sys.stderr)
        return 2
    factory = os.environ.get("MODEL_GATEWAY_LIVE_FACTORY", "OpenAI")
    base_url = os.environ.get("MODEL_GATEWAY_LIVE_BASE_URL", "")
    embedding_model = os.environ.get("MODEL_GATEWAY_LIVE_EMBEDDING_MODEL", "")
    vision_model = os.environ.get("MODEL_GATEWAY_LIVE_VISION_MODEL", "")
    rerank_model = os.environ.get("MODEL_GATEWAY_LIVE_RERANK_MODEL", "")
    anthropic_model = os.environ.get("MODEL_GATEWAY_LIVE_ANTHROPIC_MODEL", "")
    owner = uuid4().hex
    failures: list[str] = []

    with tempfile.TemporaryDirectory() as evidence, scratch_database(Path(evidence)) as engine:
        with Session(engine) as db:
            db.add(tenant(owner))
            registered = {"live-chat": (register_model(db, owner, factory, chat_model, "chat", base_url, api_key), "chat")}
            if embedding_model:
                registered["live-embedding"] = (register_model(db, owner, factory, embedding_model, "embedding", base_url, api_key), "embedding")
            if vision_model:
                registered["live-vision"] = (register_model(db, owner, factory, vision_model, "image2text", base_url, api_key), "image2text")
            if rerank_model:
                registered["live-rerank"] = (register_model(db, owner, factory, rerank_model, "rerank", base_url, api_key), "rerank")
            if anthropic_model:
                anthropic_base = os.environ.get("MODEL_GATEWAY_LIVE_ANTHROPIC_BASE_URL", "")
                registered["live-anthropic"] = (register_model(db, owner, "Anthropic", anthropic_model, "chat", anthropic_base, api_key), "chat")
            db.commit()

        with management(engine, owner) as admin:
            # Registered models are in the catalog already; the alias only gives them a stable name here.
            for name, (model_id, _model_type) in registered.items():
                response = admin.patch(f"{MANAGEMENT_PREFIX}/catalog/models/{model_id}", json={"alias": name})
                if response.status_code != 200 or response.json()["data"]["state"] != "callable":
                    print(f"catalog {name}: HTTP {response.status_code} {response.json()}", file=sys.stderr)
                    return 1
            allowed = [model_id for model_id, _model_type in registered.values()]
            gateway_key = admin.post(f"{MANAGEMENT_PREFIX}/keys", json={"name": "live-check", "allowed_model_ids": allowed}).json()["data"]["key"]

        with data_plane(engine, None) as gateway:
            client = sdk(gateway, gateway_key)
            print("models:", [model.id for model in client.models.list().data])
            try:
                completion = client.chat.completions.create(model="live-chat", messages=_PROMPT)
                print(f"chat: model={completion.model!r} content={(completion.choices[0].message.content or '')[:80]!r} usage={completion.usage.model_dump() if completion.usage else None}")
                chunks = list(client.chat.completions.create(model="live-chat", messages=_PROMPT, stream=True))
                text = "".join(chunk.choices[0].delta.content or "" for chunk in chunks if chunk.choices)
                usage_only = sum(1 for chunk in chunks if not chunk.choices)
                print(f"stream: chunks={len(chunks)} content={text[:80]!r} usage_only_chunks_seen_by_caller={usage_only}")
                if usage_only:
                    failures.append("the caller received a usage chunk it did not ask for")
                if embedding_model:
                    embedding = client.embeddings.create(model="live-embedding", input="model gateway live check")
                    print(f"embedding: model={embedding.model!r} dimensions={len(embedding.data[0].embedding)} usage={embedding.usage.model_dump()}")
                if vision_model:
                    question = [{"type": "text", "text": "What colour is this image? Answer with one word."}, {"type": "image_url", "image_url": {"url": _red_square()}}]
                    seen = client.chat.completions.create(model="live-vision", messages=[{"role": "user", "content": question}])  # type: ignore[list-item]
                    answer = seen.choices[0].message.content or ""
                    print(f"vision: model={seen.model!r} content={answer[:80]!r} usage={seen.usage.model_dump() if seen.usage else None}")
                    if "red" not in answer.lower() and "红" not in answer:
                        failures.append("the vision model did not describe the picture it was sent")
                if rerank_model:
                    documents = ["Bananas are yellow fruit.", "A gateway relays requests to model services.", "The sea is salty."]
                    ranked = gateway.post(
                        "/v1/rerank", headers={"authorization": f"Bearer {gateway_key}"}, json={"model": "live-rerank", "query": "What does a gateway do?", "documents": documents, "top_n": 3}
                    )
                    answer = ranked.json()
                    print(f"rerank: status={ranked.status_code} order={[item.get('index') for item in answer.get('results', [])]} usage={answer.get('usage')} meta={answer.get('meta')}")
                    if ranked.status_code != 200 or answer["results"][0]["index"] != 1:
                        failures.append(f"rerank did not put the matching document first: HTTP {ranked.status_code} {str(answer)[:200]}")
                if os.environ.get("MODEL_GATEWAY_LIVE_RESPONSES") == "1":
                    answered = client.responses.create(model="live-chat", input="Reply with the single word: pong")
                    print(
                        f"responses: model={answered.model!r} status={answered.status!r} text={answered.output_text[:80]!r} usage={answered.usage.model_dump(exclude_none=True) if answered.usage else None}"
                    )
                    kinds = [event.type for event in client.responses.create(model="live-chat", input="Reply with the single word: pong", stream=True)]
                    print(f"responses stream: events={len(kinds)} first={kinds[0]!r} last={kinds[-1]!r}")
                    if "pong" not in answered.output_text.lower() or kinds[-1] != "response.completed":
                        failures.append("the Responses API did not answer as a chat completion would")
                if anthropic_model:
                    claude = anthropic_sdk(gateway, gateway_key)
                    reply = claude.messages.create(model="live-anthropic", max_tokens=64, messages=_PROMPT)  # type: ignore[arg-type]
                    print(f"messages: model={reply.model!r} content={[block.type for block in reply.content]} stop={reply.stop_reason!r} usage={reply.usage.model_dump(exclude_none=True)}")
                    with claude.messages.stream(model="live-anthropic", max_tokens=64, messages=_PROMPT) as events:  # type: ignore[arg-type]
                        streamed = "".join(events.text_stream)
                        final = events.get_final_message()
                    print(f"messages stream: content={streamed[:80]!r} usage={final.usage.model_dump(exclude_none=True)}")
                    if "pong" not in streamed.lower():
                        failures.append("the Anthropic-protocol stream did not carry the answer")
            except anthropic.APIStatusError as error:
                failures.append(f"gateway returned HTTP {error.status_code} to the Anthropic SDK: {error.message}")
            except openai.APIStatusError as error:
                failures.append(f"gateway returned HTTP {error.status_code} code={error.code!r}: {error.message}")

        rows = logs(engine)
        print(f"request logs: {len(rows)}")
        for row in rows:
            print(
                f"  {row.endpoint} stream={row.stream} status={row.status_code} error={row.error_type}/{row.error_code} upstream_model={row.upstream_model_name!r} "
                f"tokens={row.prompt_tokens}/{row.completion_tokens}/{row.total_tokens} usage_source={row.usage_source} first_token_ms={row.first_token_ms} duration_ms={row.duration_ms}"
            )
            if row.status_code != 200 or row.error_type is not None:
                failures.append(f"{row.endpoint} was logged with status {row.status_code}")
            elif row.usage_source != "reported":
                failures.append(f"{row.endpoint} has no reported usage")
        if any(api_key in str(row.to_dict()) for row in rows):
            failures.append("the upstream credential appeared in a request log")

    for failure in failures:
        print("FAILED:", failure, file=sys.stderr)
    print("result:", "FAILED" if failures else "OK")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
