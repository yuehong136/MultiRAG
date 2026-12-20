"""Real PATCH/JWT/protected reads, PG locks and independent MinIO/Milvus readback."""

import base64
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import numpy as np
import pytest
import requests
import sqlalchemy as sa
from PIL import Image
from sqlalchemy.orm import Session

from api.db.db_models import Document
from common import resources, settings
from core.utils.encrypted_storage import EncryptedStorageWrapper
from tests.support.document_image_http import _save
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import _raw_object, _snapshot
from tests.support.document_image_read_service import image_resources as image_resources
from tests.support.smoke import smoke_command


def _image(color: str, size: tuple[int, int]) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def chunk_api(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    env = image_http_api
    doc, chunk = uuid4().hex, uuid4().hex
    kb = env["ids"]["kb"]
    env["manifest"]["documents"]["chunk"] = doc
    env["register"]()
    with Session(env["engine"]) as db:
        db.add(Document(id=doc, kb_id=kb, created_by=env["ids"]["owner"], name="image.txt", parser_id="naive", type="visual", chunk_num=1))
        db.commit()
    row = {"id": chunk, "pk": chunk, "doc_id": doc, "kb_id": kb, "img_id": f"{kb}-{chunk}", "doc_type_kwd": "image", "content_with_weight": "old", "q_768_vec": [0.1] * 768}
    assert settings.docStoreConn.insert([row], env["collections"]["kb"], kb) == []
    settings.docStoreConn.get_client().flush(env["collections"]["kb"], timeout=30)
    old = _image("red", (8, 9))
    env["storage"].put(kb, chunk, old)
    module = sys.modules["api.apps.restful_apis.chunk"]
    monkeypatch.setattr(module, "_embedding_model", lambda *_args: SimpleNamespace(db=None, encode=lambda _texts: (np.ones((2, 768)), 0)))
    env.update(chunk=chunk, doc=doc, old=old, path=f"/api/v1/datasets/{kb}/documents/{doc}/chunks/{chunk}", image_path=f"/api/v1/documents/images/{kb}-{chunk}")
    return env


def _patch(env: dict[str, Any], payload: dict[str, Any], role: str = "owner") -> dict[str, Any]:
    response = requests.patch(env["base"] + env["path"], json=payload, headers={"Authorization": "Bearer " + env["tokens"][role]}, timeout=40)
    assert response.status_code == 200, response.content
    return response.json()


def _readback(env: dict[str, Any], expected: bytes, content: str, mime: str = "image/png") -> dict[str, Any]:
    kb, chunk = env["ids"]["kb"], env["chunk"]
    physical = env["adapter"]._resolve_bucket_and_path(kb, chunk)[1]
    # Use an independent MinIO client read, not the helper's confirmation.
    assert _raw_object(env["client"], env["bucket"], physical) == expected
    snapshot = _snapshot(env)
    row = next(row for row in snapshot["index"]["kb"]["rows"] if row["id"] == chunk)
    assert row["img_id"] == f"{kb}-{chunk}" and row["content_with_weight"] == content
    response = requests.get(env["base"] + env["image_path"], headers={"Authorization": "Bearer " + env["tokens"]["owner"]}, timeout=30)
    assert response.status_code == 200, response.content
    assert response.content == expected and response.headers["content-type"] == mime
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    response = requests.get(env["base"] + env["path"], headers={"Authorization": "Bearer " + env["tokens"]["owner"]}, timeout=30)
    assert response.status_code == 200 and response.json()["code"] == 0
    assert response.json()["data"]["img_id"] == row["img_id"]
    return snapshot


def _payload(data: bytes, content: str = "new") -> dict[str, Any]:
    return {"content": content, "image_base64": base64.b64encode(data).decode(), "image_update_mode": "replace"}


def test_patch_replaces_exact_image_and_preserves_omitted_null_empty(chunk_api: dict[str, Any]) -> None:
    env = chunk_api
    new = _image("blue", (3, 4))
    before = _snapshot(env)
    denied = _patch(env, _payload(new), "outsider")
    assert denied["code"] != 0 and _snapshot(env) == before
    invalid = _patch(env, {"content": "invalid", "image_base64": base64.b64encode(b"invalid").decode()})
    assert invalid["code"] != 0 and _snapshot(env) == before
    for payload in [_payload(new), _payload(new), {}, {"image_base64": None}, {"image_base64": ""}]:
        assert _patch(env, payload)["code"] == 0
        after = _readback(env, new, "new")
        assert after["sql"] == before["sql"] and after["queue"] == before["queue"]
    for role in ["outsider", "other"]:
        response = requests.get(env["base"] + env["image_path"], headers={"Authorization": "Bearer " + env["tokens"][role]}, timeout=30)
        assert response.status_code == 404 and response.json()["code"] != 0
    _save(Path(env["evidence"]) / "chunk-replacement.json", {"before": before, "after": after, "image": new})
    smoke = subprocess.run(smoke_command(), env={**os.environ, "SMOKE_BASE_URL": env["base"]}, capture_output=True, text=True, timeout=60)
    (Path(env["evidence"]) / "chunk-smoke.log").write_text(smoke.stdout + smoke.stderr)
    assert smoke.returncode == 0, smoke.stdout + smoke.stderr


@pytest.mark.parametrize(
    "tags,features",
    [([], {}), (["财务 审核", "approved, manual"], {"财务 审核": 1.5, "approved, manual": 0.25})],
    ids=["empty-tags", "unicode-and-punctuation"],
)
def test_replace_image_with_tags_preserves_native_payload_and_public_contract(chunk_api: dict[str, Any], tags: list[str], features: dict[str, float]) -> None:
    env = chunk_api
    before = _snapshot(env)
    original = next(row for row in before["index"]["kb"]["rows"] if row["id"] == env["chunk"])
    new = _image("blue", (3, 4))
    payload = {**_payload(new), "tag_kwd": tags, "tag_feas": features}
    assert _patch(env, payload)["code"] == 0

    after = _readback(env, new, "new")
    row = next(row for row in after["index"]["kb"]["rows"] if row["id"] == env["chunk"])
    assert row["pk"] == original["pk"] and row["doc_id"] == original["doc_id"] and row["kb_id"] == original["kb_id"]
    assert json.loads(row["tag_kwd"]) == tags and json.loads(row["tag_feas"]) == features
    assert row["vector"] == original["vector"]
    assert len(row["q_768_vec"]) == 768 and row["q_768_vec"] == pytest.approx([1.0] * 768)
    for field in ["create_time", "create_timestamp_flt"]:
        assert row.get(field) == original.get(field)
    assert after["sql"] == before["sql"] and after["queue"] == before["queue"]
    assert after["index"]["kb"]["count"] == before["index"]["kb"]["count"]

    headers = {"Authorization": "Bearer " + env["tokens"]["owner"]}
    direct = requests.get(env["base"] + env["path"], headers=headers, timeout=30)
    assert direct.status_code == 200 and direct.json()["code"] == 0
    assert direct.json()["data"]["tag_kwd"] == tags and direct.json()["data"]["tag_feas"] == features
    listed = requests.get(env["base"] + env["path"].rsplit("/", 1)[0], headers=headers, timeout=30)
    assert listed.status_code == 200 and listed.json()["code"] == 0
    chunk = next(item for item in listed.json()["data"]["chunks"] if item["id"] == env["chunk"])
    assert chunk["tag_kwd"] == tags and chunk["tag_feas"] == features
    _save(Path(env["evidence"]) / ("chunk-replace-tags-empty.json" if not tags else "chunk-replace-tags-unicode.json"), {"before": before, "after": after, "payload": payload})


def test_invalid_tag_features_reject_both_writes_without_mutation(chunk_api: dict[str, Any]) -> None:
    env = chunk_api
    before = _snapshot(env)
    for score in (0, -1, False, "1"):
        payload = {"tag_feas": {"urgent": score}, "content": "must not be written"}
        response = requests.post(env["base"] + env["path"].rsplit("/", 1)[0], json=payload, headers={"Authorization": "Bearer " + env["tokens"]["owner"]}, timeout=30)
        response.raise_for_status()
        for body in (response.json(), _patch(env, {**payload, **_payload(_image("blue", (3, 4)))})):
            assert body["code"] == 101 and "greater than 0" in body["message"]
        assert _readback(env, env["old"], "old") == before


def test_rejected_overlength_tag_preserves_original_chunk_image_and_sql(chunk_api: dict[str, Any]) -> None:
    env = chunk_api
    before = _snapshot(env)
    schema = before["index"]["kb"]["collection"]
    tag_field = next(field for field in schema["fields"] if field["name"] == "tag_kwd")
    max_length = int(tag_field["params"]["max_length"])
    payload = {**_payload(_image("blue", (3, 4))), "tag_kwd": ["x" * (max_length + 1)], "tag_feas": {}}
    body = _patch(env, payload)
    assert body["code"] == 100 and body["data"]["stage"] == "index_write"
    assert body["data"]["index"] == "unknown" and body["data"]["image"] == "not_attempted"
    assert body["data"]["retry_safe"] is False
    after = _readback(env, env["old"], "old")
    assert after == before
    _save(Path(env["evidence"]) / "chunk-replace-overlength-tag-rejected.json", {"body": body, "before": before, "after": after, "max_length": max_length})


def test_default_patch_keeps_append_compatibility(chunk_api: dict[str, Any]) -> None:
    env = chunk_api
    payload = _payload(_image("blue", (3, 4)))
    del payload["image_update_mode"]
    assert _patch(env, payload)["code"] == 0
    data = env["storage"].get_bytes(env["ids"]["kb"], env["chunk"])
    with Image.open(BytesIO(data)) as image:
        assert image.size == (8, 13) and image.format == "JPEG"
        assert image.getpixel((0, 0))[0] > 200 and image.getpixel((0, 12))[2] > 200
    _readback(env, data, "new", "image/jpeg")


def test_append_can_create_image_after_strict_not_found(chunk_api: dict[str, Any]) -> None:
    env = chunk_api
    env["storage"].rm(env["ids"]["kb"], env["chunk"])
    assert env["storage"].get_bytes(env["ids"]["kb"], env["chunk"]) is None
    new = _image("blue", (3, 4))
    payload = _payload(new)
    del payload["image_update_mode"]
    assert _patch(env, payload)["code"] == 0
    _readback(env, new, "new")


@pytest.mark.parametrize("first_failed_read", [1, 2])
def test_legacy_read_none_cannot_overwrite_real_old_image(chunk_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, first_failed_read: int) -> None:
    env = chunk_api
    before = _snapshot(env)
    reads, writes = 0, 0

    def legacy_get(*args: Any, **kwargs: Any) -> bytes | None:
        nonlocal reads
        reads += 1
        if first_failed_read <= reads < first_failed_read + 2:
            return None  # Legacy S3/OSS/GCS swallow operational read failures.
        return env["storage"].get_bytes(*args, **kwargs)

    def legacy_put(*args: Any, **kwargs: Any) -> Any:
        nonlocal writes
        writes += 1
        return env["storage"].put(*args, **kwargs)

    legacy = SimpleNamespace(get=legacy_get, put=legacy_put, obj_exist=lambda *_args: False, rm=env["storage"].rm, health=lambda: True)
    payload = _payload(_image("blue", (3, 4)))
    del payload["image_update_mode"]
    with monkeypatch.context() as fault:
        fault.setitem(resources._state, "storage", legacy)
        body = _patch(env, payload)
    assert body["code"] == 100 and body["data"]["retry_safe"] is False and writes == 0
    assert body["data"]["stage"] == ("image_read" if first_failed_read == 1 else "image_write")
    assert env["storage"].get_bytes(env["ids"]["kb"], env["chunk"]) == env["old"]
    after = _readback(env, env["old"], "old" if first_failed_read == 1 else "new")
    if first_failed_read == 1:
        assert after == before and reads == 1
    else:
        assert after["sql"] == before["sql"] and after["queue"] == before["queue"]
    _save(Path(env["evidence"]) / f"chunk-legacy-none-{first_failed_read}.json", {"body": body, "before": before, "after": after, "writes": writes, "reads": reads})


@pytest.mark.parametrize("encryption_enabled", [False, True])
def test_encrypted_legacy_adapter_rejects_patch_before_any_io(chunk_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, encryption_enabled: bool) -> None:
    env = chunk_api
    before = _snapshot(env)
    calls: list[str] = []

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        calls.append("legacy_io")
        pytest.fail("Strict encrypted image read reached a legacy adapter")

    legacy = SimpleNamespace(get=forbidden, put=forbidden, obj_exist=forbidden, rm=forbidden, health=lambda: True)
    storage = EncryptedStorageWrapper(legacy, key="test-image-key")
    storage.encryption_enabled = encryption_enabled
    payload = _payload(_image("blue", (3, 4)))
    del payload["image_update_mode"]
    with monkeypatch.context() as fault:
        fault.setitem(resources._state, "storage", storage)
        body = _patch(env, payload)

    assert body["code"] == 100 and body["data"]["stage"] == "image_read"
    assert body["data"]["retry_safe"] is False and calls == []
    after = _readback(env, env["old"], "old")
    assert after == before
    _save(Path(env["evidence"]) / f"chunk-encrypted-legacy-unsupported-{encryption_enabled}.json", {"body": body, "before": before, "after": after, "calls": calls})


@pytest.mark.parametrize("mode", ["append", "replace"])
@pytest.mark.parametrize("stage", ["index", "index_after_write", "storage", "storage_after_write", "image_read", "image_confirm"])
def test_failed_image_patch_reports_actual_boundaries(chunk_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, stage: str, mode: str) -> None:
    env = chunk_api
    new = _image("blue", (3, 4))
    before = _snapshot(env)
    original_put, original_read, original_update = env["storage"].put, env["storage"].get_bytes, settings.docStoreConn.update
    written = False

    def write_then_fault(*args: Any, **kwargs: Any) -> Any:
        nonlocal written
        result = original_put(*args, **kwargs)
        written = True
        if stage == "storage_after_write":
            raise RuntimeError("controlled lost storage acknowledgement")
        return result

    def read_fault(*args: Any, **kwargs: Any) -> Any:
        if stage == "image_read" or written:
            raise RuntimeError("controlled storage read failure")
        return original_read(*args, **kwargs)

    def index_after_write(*args: Any, **kwargs: Any) -> None:
        assert original_update(*args, **kwargs)
        raise RuntimeError("controlled lost index acknowledgement")

    payload = _payload(new)
    if mode == "append":
        del payload["image_update_mode"]
    with monkeypatch.context() as fault:
        if stage == "index":
            fault.setattr(settings.docStoreConn, "update", lambda *_args: False)
        elif stage == "index_after_write":
            fault.setattr(settings.docStoreConn, "update", index_after_write)
        elif stage == "storage":
            # Production MinIO may return without raising after failed retries.
            fault.setattr(env["storage"], "put", lambda *_args: None)
        elif stage in {"storage_after_write", "image_confirm"}:
            fault.setattr(env["storage"], "put", write_then_fault)
        if stage in {"image_read", "image_confirm"}:
            fault.setattr(env["storage"], "get_bytes", read_fault)
        body = _patch(env, payload)
    assert body["code"] == 100 and body["data"]["retry_safe"] is False
    assert body["data"]["image_id"] == env["ids"]["kb"] + "-" + env["chunk"]
    if stage == "image_read":
        assert body["data"] == {
            "outcome": "unchanged",
            "stage": "image_read",
            "index": "not_attempted",
            "image": "not_attempted",
            "image_id": env["ids"]["kb"] + "-" + env["chunk"],
            "retry_safe": False,
        }
        assert "未写入切片索引或图片" in body["message"]
    elif stage.startswith("index"):
        assert body["data"]["outcome"] == "unknown" and body["data"]["index"] == "unknown" and body["data"]["image"] == "not_attempted"
        assert "内容可能已改变" in body["message"] and "尚未写入图片" in body["message"]
    else:
        assert body["data"]["outcome"] == "partial" and body["data"]["index"] == "acknowledged"
        assert body["data"]["image"] == {"storage": "unchanged", "storage_after_write": "changed", "image_confirm": "unknown"}[stage]
        assert "索引更新已获确认" in body["message"] and "不要盲目重发 append" in body["message"]
    stored = env["storage"].get_bytes(env["ids"]["kb"], env["chunk"])
    content = "old" if stage in {"index", "image_read"} else "new"
    if stage in {"storage_after_write", "image_confirm"}:
        if mode == "replace":
            assert stored == new
        else:
            with Image.open(BytesIO(stored)) as image:
                assert image.size == (8, 13)
    else:
        assert stored == env["old"]
    after = _readback(env, stored, content, "image/jpeg" if written and mode == "append" else "image/png")
    assert after["sql"] == before["sql"] and after["queue"] == before["queue"]
    if stage in {"index", "image_read"}:
        assert after == before
    _save(Path(env["evidence"]) / f"chunk-{mode}-{stage}-failure.json", {"body": body, "before": before, "after": after, "atomic": False})


def test_concurrent_patch_serializes_and_last_acknowledged_image_is_exact(chunk_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = chunk_api
    first, second = _image("blue", (3, 4)), _image("green", (5, 6))
    ready, release = threading.Event(), threading.Event()
    original = env["storage"].put
    writes: list[bytes] = []

    def pause_put(bucket: str, key: str, data: bytes, *args: Any, **kwargs: Any) -> Any:
        writes.append(data)
        if key == env["chunk"] and data == first:
            ready.set()
            assert release.wait(20)
        return original(bucket, key, data, *args, **kwargs)

    monkeypatch.setattr(env["storage"], "put", pause_put)
    with ThreadPoolExecutor(max_workers=2) as pool:
        earlier = pool.submit(_patch, env, _payload(first, "first"))
        try:
            assert ready.wait(15), earlier.result(1) if earlier.done() else "PATCH has not reached object storage"
            later = pool.submit(_patch, env, _payload(second, "second"))
            deadline = time.monotonic() + 10
            while True:
                with env["engine"].connect() as db:
                    waiting = db.scalar(sa.text("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND wait_event_type='Lock' AND query LIKE '%t_ai_documents%'"))
                if waiting:
                    break
                assert time.monotonic() < deadline
                time.sleep(0.02)
            assert not later.done()
        finally:
            release.set()
        assert earlier.result(40)["code"] == 0
        second_body = later.result(40)
    if second_body["code"] == 0:
        assert writes == [first, second]
        winner, content = second, "second"
    else:
        # Milvus get uses Bounded visibility after update's delete+insert.
        # A rejected second request must not mutate bytes or claim success.
        assert second_body == {"code": 102, "message": f"Can't find this chunk {env['chunk']}"}
        assert writes == [first]
        winner, content = first, "first"
    after = _readback(env, winner, content)
    _save(Path(env["evidence"]) / "chunk-concurrent.json", {"waiting_document_lock": waiting, "second_response": second_body, "after": after, "winner": winner})
