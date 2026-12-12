"""Real HTTP, owner auth, MinIO bytes, Redis descriptor and attachment consumers."""

import asyncio
import base64
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import redis
import requests
import sqlalchemy as sa
from minio import S3Error
from PIL import Image
from sqlalchemy.orm import Session

from api.db.db_models import Document, File, UserTenant
from api.db.services.dialog_service import split_file_attachments
from common.config_utils import CONFIGS
from tests.support.runtime_upload import read_object
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api
from tests.support.smoke import smoke_command


def test_http_runtime_upload_storage_and_real_consumers(runtime_upload_api: dict[str, Any]) -> None:
    from agent.canvas import Canvas

    env = runtime_upload_api
    headers = {"Authorization": f"Bearer {env['jwt']}"}
    url = f"{env['base']}/api/v1/documents/upload"
    retired = requests.post(f"{env['base']}/v1/document/upload_info", headers=headers, files={"file": ("retired.txt", b"must not upload")}, timeout=30)
    assert retired.status_code == 404
    assert retired.json() == {"code": 404, "message": "Not Found: /v1/document/upload_info", "data": None, "error": "Not Found"}
    assert not list(env["storage"].list_objects(env["bucket"], recursive=True))
    paths = requests.get(f"{env['base']}/openapi.json", timeout=30).json()["paths"]
    assert "/v1/document/upload_info" not in paths and "/v1/document/upload_and_parse" not in paths
    assert "post" in paths["/api/v1/documents/upload"] and "post" in paths["/api/v1/files/upload_info"]
    sdk_url = f"{env['base']}/api/v1/files/upload_info"
    api_headers = {"Authorization": f"Bearer {env['api_key']}"}
    for auth in [{}, {"Authorization": "Bearer invalid-key"}, {"Authorization": f"Basic {env['api_key']}"}, {"Authorization": f"Bearer {env['api_key']} extra"}]:
        denied_sdk = requests.post(sdk_url, headers=auth, files={"files": ("denied.txt", b"denied")}, timeout=30)
        assert denied_sdk.status_code == 401 and denied_sdk.json()["retcode"] == 109
    for endpoint, auth, wrong_field in [(url, headers, "files"), (sdk_url, api_headers, "file")]:
        rejected = requests.post(endpoint, headers=auth, files={wrong_field: ("bad.txt", b"wrong multipart field")}, timeout=30)
        assert rejected.status_code == 200 and rejected.json()["code"] == 101
    assert not list(env["storage"].list_objects(env["bucket"], recursive=True))

    text = b"Runtime attachment from the REST endpoint. Owned by the first test user."
    response = requests.post(url, headers=headers, files={"file": ("single.txt", text, "text/plain")}, timeout=30)
    assert response.status_code == 200 and response.json()["code"] == 0
    single = response.json()["data"]
    assert isinstance(single, dict) and single["created_by"] == env["owners"][0]
    assert single["name"] == "single.txt" and single["mime_type"] == "text/plain" and single["size"] == len(text)
    assert single["extension"] == "txt" and single["preview_url"] is None and isinstance(single["created_at"], (float, int))
    assert read_object(env["storage"], env["bucket"], f"{single['created_by']}-downloads/{single['id']}") == text
    assert json.loads(read_object(env["storage"], env["bucket"], f"{single['created_by']}-downloads/{single['id']}.upload.json")) == single
    with pytest.raises(S3Error) as denied:
        read_object(env["storage"], env["bucket"], f"{env['owners'][1]}-downloads/{single['id']}")
    assert denied.value.code == "NoSuchKey"
    texts, images = split_file_attachments([single])
    assert text.decode() in "\n".join(texts) and images == []

    png = BytesIO()
    Image.new("RGB", (12, 8), "blue").save(png, format="PNG")
    image_bytes = png.getvalue()
    response = requests.post(url, headers=api_headers, files=[("file", ("second.txt", b"second owner's text", "text/plain")), ("file", ("image.png", image_bytes, "image/png"))], timeout=30)
    assert response.status_code == 200 and response.json()["code"] == 0
    multiple = response.json()["data"]
    assert isinstance(multiple, list) and len(multiple) == 2
    assert [item["name"] for item in multiple] == ["second.txt", "image.png"]
    for item, binary in zip(multiple, [b"second owner's text", image_bytes], strict=True):
        assert item["created_by"] == env["owners"][1] and item["size"] == len(binary)
        assert read_object(env["storage"], env["bucket"], f"{item['created_by']}-downloads/{item['id']}") == binary
        assert json.loads(read_object(env["storage"], env["bucket"], f"{item['created_by']}-downloads/{item['id']}.upload.json")) == item
    for path, field, auth, code_key, owner in [
        ("/api/v1/documents/upload", "file", headers, "code", env["owners"][0]),
        ("/api/v1/files/upload_info", "files", api_headers, "code", env["owners"][1]),
    ]:
        body = requests.post(f"{env['base']}{path}", headers=auth, files={field: ("compat.txt", b"compatibility bytes", "text/plain")}, timeout=30).json()
        assert body[code_key] == 0 and isinstance(body["data"], dict)
        descriptor = body["data"]
        assert descriptor["created_by"] == owner and descriptor["size"] == len(b"compatibility bytes")
        assert read_object(env["storage"], env["bucket"], f"{owner}-downloads/{descriptor['id']}") == b"compatibility bytes"
        assert json.loads(read_object(env["storage"], env["bucket"], f"{owner}-downloads/{descriptor['id']}.upload.json")) == descriptor
    canvas = Canvas.__new__(Canvas)
    canvas.artifact_owner_id = env["owners"][1]
    with ThreadPoolExecutor(max_workers=2) as pool:
        canvas._thread_pool = pool
        parsed = asyncio.run(canvas.get_files_async(multiple))
    assert "second owner's text" in parsed[0]
    assert parsed[1] == "data:image/png;base64," + base64.b64encode(image_bytes).decode()

    cfg = CONFIGS["redis"]
    host, port = cfg["host"].rsplit(":", 1)
    cache = redis.Redis(host=host, port=int(port), db=int(cfg.get("db", 1)), username=cfg.get("username") or None, password=cfg.get("password") or None)
    key = f"upload-test:{uuid4().hex}"
    try:
        assert cache.ping() and cache.set(key, json.dumps(multiple), ex=60)
        restored = json.loads(cache.get(key))
        assert restored == multiple
        texts, images = split_file_attachments(restored, raw=True)
        assert "second owner's text" in "\n".join(texts) and images == [image_bytes]
    finally:
        cache.delete(key)
        assert cache.get(key) is None
        env["record"]["runtime_redis"] = {"key": key, "removed": True}
        cache.close()

    for auth in [{}, {"Authorization": "Bearer invalid-key"}]:
        response = requests.post(url, headers=auth, files={"file": ("denied.txt", b"denied")}, timeout=30)
        assert response.status_code == 401 and response.json()["code"] == 401
    for kwargs in [{}, {"files": {"file": ("", b"")}}, {"params": {"url": "http://127.0.0.1/"}}, {"params": {"url": "https://example.com"}, "files": {"file": ("mixed.txt", b"mixed")}}]:
        body = requests.post(url, headers=headers, timeout=30, **kwargs).json()
        assert body["code"] == 101 and "data" not in body

    adapter = env["storage_adapter"]
    existing = {item.object_name for item in env["storage"].list_objects(env["bucket"], recursive=True)}
    original_put = adapter.put
    count = 0

    def second_write_fails(bucket: str, key: str, binary: bytes) -> Any:
        nonlocal count
        count += 1
        if count == 3:
            # Real MinIO error, after the first write reached the real bucket.
            return env["storage"].put_object(f"missing-upload-test-{uuid4().hex}", key, BytesIO(binary), len(binary))
        return original_put(bucket, key, binary)

    adapter.put = second_write_fails
    try:
        response = requests.post(url, headers=headers, files=[("file", ("first.txt", b"compensate first")), ("file", ("second.txt", b"failure"))], timeout=30)
        assert response.json()["code"] == 100 and "data" not in response.json()
        assert {item.object_name for item in env["storage"].list_objects(env["bucket"], recursive=True)} == existing
    finally:
        adapter.put = original_put
    adapter.bucket = f"missing-upload-test-{uuid4().hex}"
    try:
        response = requests.post(url, headers=headers, files={"file": ("storage-failure.txt", b"not stored")}, timeout=30)
        # Missing buckets make compensation readback unknown. The runtime must
        # surface that uncertainty instead of claiming cleanup was confirmed.
        assert response.status_code == 200 and response.json() == {"code": 100, "message": "Upload failed; cleanup of runtime files could not be confirmed."}
    finally:
        adapter.bucket = env["bucket"]
    assert {item.object_name for item in env["storage"].list_objects(env["bucket"], recursive=True)} == existing

    # Optional external crawl acceptance, explicitly requested by the operator.
    # The normal integration gate remains independent of Internet availability.
    crawl_url = os.environ.get("RUNTIME_UPLOAD_ACCEPTANCE_URL")
    if crawl_url:
        response = requests.post(url, headers=headers, params={"url": crawl_url}, timeout=120)
        body = response.json()
        assert response.status_code == 200 and body["code"] == 0, body
        descriptor = body["data"]
        assert isinstance(descriptor, dict) and descriptor["created_by"] == env["owners"][0]
        binary = read_object(env["storage"], env["bucket"], f"{descriptor['created_by']}-downloads/{descriptor['id']}")
        assert descriptor["size"] == len(binary) and binary
        texts, images = split_file_attachments([descriptor])
        assert images == [] and texts
        expected = os.environ.get("RUNTIME_UPLOAD_ACCEPTANCE_TEXT")
        if expected:
            assert expected in "\n".join(texts)
        print("real URL crawl: business code, descriptor owner/size, independent MinIO bytes and parsed attachment content passed")
    with Session(env["engine"]) as db:
        db.execute(sa.update(UserTenant).where(UserTenant.user_id == env["owners"][1]).values(status="0"))
        db.commit()
    response = requests.post(url, headers=api_headers, files={"file": ("inactive.txt", b"denied")}, timeout=30)
    assert response.status_code == 401 and response.json()["code"] == 401
    for credential in [api_headers["Authorization"], env["api_key"]]:
        inactive_sdk = requests.post(sdk_url, headers={"Authorization": credential}, files={"files": ("inactive.txt", b"denied")}, timeout=30)
        assert inactive_sdk.status_code == 401 and inactive_sdk.json()["retcode"] == 109
    with Session(env["engine"]) as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(Document).where(Document.created_by.in_(env["owners"]))) == 0
        assert db.scalar(sa.select(sa.func.count()).select_from(File).where(File.created_by.in_(env["owners"]))) == 0
    assert len(list(env["storage"].list_objects(env["bucket"], recursive=True))) == (12 if crawl_url else 10)

    smoke = subprocess.run(smoke_command(), cwd=Path(__file__).resolve().parents[2], env={**os.environ, "SMOKE_BASE_URL": env["base"]}, capture_output=True, text=True, timeout=60)
    env["record_path"].with_suffix(".smoke.log").write_text(smoke.stdout + smoke.stderr + f"\nexit={smoke.returncode}\n")
    assert smoke.returncode == 0, smoke.stdout + smoke.stderr
    print(
        "real HTTP: retired metadata alias rejects without objects/OpenAPI; REST JWT single + API-key repeated-file + SDK files retained; independent MinIO bytes/owner/registration + chat/Canvas + Redis readback; make smoke passed; scratch cleanup required"
    )
