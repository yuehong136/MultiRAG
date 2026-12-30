"""REST image replacement preserves bytes while creation retains append semantics."""

import base64
import sys
from contextlib import nullcontext
from io import BytesIO
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from PIL import Image

from api.utils import image_utils
from common import settings
from common.constants import RetCode


def _image(color: str, size: tuple[int, int]) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


class ImageStorage:
    def __init__(self) -> None:
        self.data = _image("red", (4, 5))
        self.writes: list[bytes] = []
        self.drop_write = False

    def obj_exist(self, bucket: str, name: str) -> bool:
        return True

    def get(self, bucket: str, name: str) -> bytes:
        return self.data

    def put(self, bucket: str, name: str, data: bytes) -> None:
        self.writes.append(data)
        if not self.drop_write:
            self.data = data


@pytest.fixture
def image_storage(monkeypatch: pytest.MonkeyPatch) -> ImageStorage:
    storage = ImageStorage()
    monkeypatch.setattr(settings, "STORAGE_IMPL", storage)
    monkeypatch.setattr(image_utils, "db_connection", lambda: nullcontext(SimpleNamespace(get_bind=lambda: None)))
    monkeypatch.setattr(image_utils, "image_write_locks", lambda *_args: nullcontext())
    return storage


def test_create_still_appends_and_replacement_is_exact(image_storage: ImageStorage) -> None:
    new = _image("blue", (2, 3))
    image_utils.store_chunk_image("kb", "chunk", new)
    with Image.open(BytesIO(image_storage.data)) as image:
        assert image.size == (4, 8)
        assert image.getpixel((0, 0))[0] > 200
        assert image.getpixel((0, 7))[2] > 200
    image_utils.replace_chunk_image("kb", "chunk", new)
    assert image_storage.data == new
    image_utils.replace_chunk_image("kb", "chunk", new)
    assert image_storage.data == new


def test_silent_storage_failure_is_not_success(image_storage: ImageStorage) -> None:
    old = image_storage.data
    image_storage.drop_write = True
    with pytest.raises(RuntimeError, match="could not be confirmed"):
        image_utils.replace_chunk_image("kb", "chunk", _image("blue", (2, 3)))
    assert image_storage.data == old


def test_confirmed_append_detects_silent_storage_failure(image_storage: ImageStorage) -> None:
    old = image_storage.data
    image_storage.drop_write = True
    with pytest.raises(RuntimeError, match="could not be confirmed"):
        image_utils.store_chunk_image("kb", "chunk", _image("blue", (2, 3)), verify=True)
    assert image_storage.data == old


def test_confirmed_append_uses_strict_bytes_despite_false_stat(image_storage: ImageStorage, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(image_storage, "obj_exist", lambda *_args: False)
    image_utils.store_chunk_image("kb", "chunk", _image("blue", (2, 3)), verify=True)
    with Image.open(BytesIO(image_storage.data)) as image:
        assert image.size == (4, 8)


@pytest.mark.parametrize("wrapped", [False, True])
def test_legacy_none_is_not_absence_even_through_encryption(image_storage: ImageStorage, monkeypatch: pytest.MonkeyPatch, wrapped: bool) -> None:
    from core.utils.encrypted_storage import EncryptedStorageWrapper

    before = image_storage.data
    reads: list[tuple[str, str, str | None]] = []

    def legacy_read(bucket: str, name: str, tenant_id: str | None = None) -> None:
        reads.append((bucket, name, tenant_id))

    def forbidden(*args: Any) -> Any:
        pytest.fail("confirmed append fell back to a legacy existence probe")

    monkeypatch.setattr(image_storage, "get", legacy_read)
    monkeypatch.setattr(image_storage, "obj_exist", forbidden)
    if wrapped:
        for method in ["rm", "health"]:
            monkeypatch.setattr(image_storage, method, lambda *_args: None, raising=False)
        monkeypatch.setattr(settings, "STORAGE_IMPL", EncryptedStorageWrapper(image_storage, key="test-image-key"))
    message = r"^Object storage read failed\.$" if wrapped else r"^Chunk image absence could not be confirmed\.$"
    with pytest.raises(RuntimeError, match=message):
        image_utils.store_chunk_image("kb", "chunk", _image("blue", (2, 3)), verify=True)
    assert reads == ([] if wrapped else [("kb", "chunk", None)])
    assert image_storage.data == before and not image_storage.writes


def test_chunk_get_strips_native_vector(client: Any) -> None:
    module = sys.modules["api.apps.restful_apis.chunk"]
    payload = module._strip_chunk_runtime_fields({"img_id": "kb-c", "vector": np.ones(3, dtype=np.float32), "q_3_vec": [1, 2, 3], "create_timestamp_flt": np.float32(1234)})
    assert payload == {"img_id": "kb-c", "doc_type_kwd": "text", "create_timestamp_flt": 1234.0}
    assert type(payload["create_timestamp_flt"]) is float


@pytest.fixture
def chunk_patch(client: Any, monkeypatch: pytest.MonkeyPatch, db: Any, image_storage: ImageStorage) -> tuple[Any, dict[str, Any]]:
    module = sys.modules["api.apps.restful_apis.chunk"]
    monkeypatch.setattr(db, "get_bind", lambda: None)
    row = {"id": "c1", "kb_id": "kb1", "doc_id": "doc1", "img_id": "kb1-c1", "content_with_weight": "old", "available_int": 1}
    monkeypatch.setattr(module, "db_connection", lambda: nullcontext(db))
    monkeypatch.setattr(module, "image_write_locks", lambda *_args: nullcontext())
    monkeypatch.setattr(module, "_write_context", lambda *_args, **_kwargs: (SimpleNamespace(tenant_id="owner", name="kb"), SimpleNamespace(name="doc", parser_id="naive", status="1")))
    monkeypatch.setattr(module, "_embedding_model", lambda *_args: SimpleNamespace(db=None, encode=lambda _texts: (np.ones((2, 3)), 0)))
    monkeypatch.setattr(settings, "docStoreConn", SimpleNamespace(get=lambda *_args: dict(row), update=lambda _where, patch, *_args: row.update(patch) or True))
    return client, row


@pytest.mark.parametrize("payload", [{}, {"image_base64": None}, {"image_base64": ""}])
def test_patch_without_new_image_preserves_bytes(chunk_patch: tuple[Any, dict[str, Any]], image_storage: ImageStorage, payload: dict[str, Any]) -> None:
    client, row = chunk_patch
    old = image_storage.data
    response = client.patch("/api/v1/datasets/kb1/documents/doc1/chunks/c1", json=payload)
    assert response.status_code == 200 and response.json()["code"] == 0
    assert row["img_id"] == "kb1-c1" and image_storage.data == old and not image_storage.writes


@pytest.mark.parametrize("data", ["%%%", base64.b64encode(b"not an image").decode(), base64.b64encode(_image("blue", (2, 3))[:-15]).decode()])
def test_invalid_patch_image_has_no_mutation(chunk_patch: tuple[Any, dict[str, Any]], image_storage: ImageStorage, data: str) -> None:
    client, row = chunk_patch
    before = dict(row)
    response = client.patch("/api/v1/datasets/kb1/documents/doc1/chunks/c1", json={"content": "changed", "image_base64": data})
    assert response.status_code == 200 and response.json()["code"] == int(RetCode.DATA_ERROR)
    assert row == before and not image_storage.writes


@pytest.mark.parametrize("mode", [None, "append", "replace", " REPLACE "])
def test_patch_image_mode_contract(chunk_patch: tuple[Any, dict[str, Any]], image_storage: ImageStorage, mode: str | None) -> None:
    client, row = chunk_patch
    new = _image("blue", (2, 3))
    payload = {"image_base64": base64.b64encode(new).decode()}
    if mode is not None:
        payload["image_update_mode"] = mode
    response = client.patch("/api/v1/datasets/kb1/documents/doc1/chunks/c1", json=payload)
    assert response.status_code == 200 and response.json()["code"] == 0
    assert row["img_id"] == "kb1-c1"
    if mode and mode.strip().lower() == "replace":
        assert image_storage.data == new
    else:
        with Image.open(BytesIO(image_storage.data)) as image:
            assert image.size == (4, 8)


@pytest.mark.parametrize(
    "payload,status", [({"image_update_mode": "replace"}, 200), ({"image_update_mode": "append", "image_base64": ""}, 200), ({"image_update_mode": "remove"}, 422), ({"image_update_mode": "bad"}, 422)]
)
def test_invalid_mode_or_missing_image_has_no_mutation(chunk_patch: tuple[Any, dict[str, Any]], image_storage: ImageStorage, payload: dict[str, Any], status: int) -> None:
    client, row = chunk_patch
    before = dict(row)
    response = client.patch("/api/v1/datasets/kb1/documents/doc1/chunks/c1", json=payload)
    assert response.status_code == status
    if status == 200:
        assert response.json()["code"] == int(RetCode.DATA_ERROR)
    assert row == before and not image_storage.writes


@pytest.mark.parametrize("mode", [None, "replace"])
def test_patch_reports_partial_index_and_unchanged_image_on_silent_put(chunk_patch: tuple[Any, dict[str, Any]], image_storage: ImageStorage, mode: str | None) -> None:
    client, row = chunk_patch
    old = image_storage.data
    image_storage.drop_write = True
    payload = {"content": "new content", "image_base64": base64.b64encode(_image("blue", (2, 3))).decode()}
    if mode:
        payload["image_update_mode"] = mode
    response = client.patch("/api/v1/datasets/kb1/documents/doc1/chunks/c1", json=payload)
    assert response.status_code == 200 and response.json()["code"] == int(RetCode.EXCEPTION_ERROR)
    assert "索引更新已获确认" in response.json()["message"] and "不要盲目重发 append" in response.json()["message"]
    assert response.json()["data"] == {"outcome": "partial", "stage": "image_write", "index": "acknowledged", "image": "unchanged", "image_id": "kb1-c1", "retry_safe": False}
    assert row["content_with_weight"] == "new content" and image_storage.data == old


@pytest.mark.parametrize("first_failed_read", [1, 2])
def test_append_never_overwrites_old_image_after_legacy_none(chunk_patch: tuple[Any, dict[str, Any]], image_storage: ImageStorage, monkeypatch: pytest.MonkeyPatch, first_failed_read: int) -> None:
    client, row = chunk_patch
    before, old = dict(row), image_storage.data
    reads = 0

    def intermittent_get(*_args: Any) -> bytes | None:
        nonlocal reads
        reads += 1
        return None if first_failed_read <= reads < first_failed_read + 2 else image_storage.data

    monkeypatch.setattr(image_storage, "get", intermittent_get)
    response = client.patch("/api/v1/datasets/kb1/documents/doc1/chunks/c1", json={"content": "new", "image_base64": base64.b64encode(_image("blue", (2, 3))).decode()})
    body = response.json()
    assert body["code"] == int(RetCode.EXCEPTION_ERROR) and not image_storage.writes and image_storage.data == old
    if first_failed_read == 1:
        assert row == before and body["data"]["stage"] == "image_read" and body["data"]["outcome"] == "unchanged"
    else:
        assert row["content_with_weight"] == "new" and body["data"]["stage"] == "image_write" and body["data"]["image"] == "unknown"


@pytest.mark.parametrize("body", [{"available": False}, {"available_int": 0}])
def test_switch_preflights_entire_document_and_preserves_zero(chunk_patch: tuple[Any, dict[str, Any]], body: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    client, row = chunk_patch
    calls: list[Any] = []
    rows = {"c1": row, "c2": {**row, "id": "c2", "doc_id": "other"}, "c3": {**row, "id": "c3", "kb_id": "other"}}
    monkeypatch.setattr(settings.docStoreConn, "get", lambda key, *_: rows.get(key))
    monkeypatch.setattr(settings.docStoreConn, "update", lambda *args: calls.append(args) or True)
    path = "/api/v1/datasets/kb1/documents/doc1/chunks"
    for bad in ("c2", "c3", "missing"):
        assert client.patch(path, json={**body, "chunk_ids": ["c1", bad]}).json()["code"] != 0
        assert client.patch(f"{path}/{bad}", json={"available": False}).json()["code"] != 0
    assert calls == []
    assert client.patch(path, json={**body, "chunk_ids": ["c1", "c1"]}).json()["data"] is True
    assert client.patch(f"{path}/c1", json={"available": False}).json()["code"] == 0
    assert calls == [({"id": "c1", "doc_id": "doc1"}, {"available_int": 0}, "multirag_owner_kb", "kb1")] * 2
