"""Actual pinned Web model clients, authenticated HTTP and independent SQL."""

import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tests.support.provider_instances import use_owned_provider_probe
from tests.support.resource_journal import ResourceJournal
from tests.support.rest_document_contract import rest_documents as rest_documents
from tests.support.rest_document_contract import snapshot
from tests.support.web_consumer import pinned_web_checkout as _pinned_checkout
from tests.support.web_consumer import private_consumer_file as _private_file

pytestmark = [pytest.mark.external_consumer, pytest.mark.usefixtures("owned_model_http")]
ROOT = Path(__file__).resolve().parents[2]


def _consumer(checkout: Path, descriptor: Path, phase: str, evidence: Path, journal: ResourceJournal, script_name: str = "verify-provider-instance-routes.ts") -> dict[str, Any]:
    runner = Path(os.environ.get("MULTIRAG_CANONICAL_RUNNER", str(ROOT / "scripts/run_registered.py")))
    node = shutil.which("node")
    assert node is not None, "The pinned Web consumer requires Node.js"
    script = checkout / "scripts" / script_name
    assert script.is_file(), "The pinned Web provider-instance consumer is required"
    inputs = [runner, runner.with_name("resource_journal.py"), Path(__file__), ROOT / "tests/support/web_consumer.py", descriptor, script, Path(node), ROOT / ".github/consumer-web.json"]
    configuration = json.loads(descriptor.read_text())
    if script_name == "verify-owner-models.ts":
        inputs.append(checkout / "scripts/node-test-register.mjs")
    inputs.extend(
        Path(configuration[key]) for key in ("ownerTokenFile", "foreignTokenFile", "providerKeyFile", "formsFile", "readbackFile") if key in configuration and Path(configuration[key]).is_file()
    )
    inputs.extend(path for path in (checkout / "src").rglob("*") if path.is_file() and path.suffix in {".ts", ".tsx", ".json"})
    inputs.extend(checkout / name for name in ("package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "tsconfig.json", "tsconfig.app.json") if (checkout / name).is_file())
    for package in ("tsx", "esbuild", "@esbuild", "get-tsconfig", "resolve-pkg-maps"):
        inputs.extend(path for path in (checkout / "node_modules" / package).resolve().rglob("*") if path.is_file())
    for package in (checkout / "node_modules/@esbuild").iterdir():
        inputs.extend(path for path in package.resolve().rglob("*") if path.is_file())
    for key in ("MULTIRAG_CONFIG_OVERLAY_FILE",):
        if value := os.environ.get(key):
            inputs.append(Path(value))
    command = [sys.executable, "-B", str(runner), "--evidence-root", str(evidence), "--label", "provider-web-" + phase]
    for path in dict.fromkeys(inputs):
        command.extend(("--input", str(path)))
    command.extend(("--borrowed", str(checkout / "node_modules"), "--", node, "--import", "tsx"))
    if script_name == "verify-owner-models.ts":
        command.extend(("--import", "./scripts/node-test-register.mjs"))
    command.append(str(script))
    # Using Node's loader avoids the CLI's unnecessary Unix IPC listener and its
    # path-length limit inside long, registered temporary directories.
    env = {**os.environ, "I_WEB_ACCEPTANCE_DESCRIPTOR": str(descriptor), "I_WEB_ACCEPTANCE_MODE": phase, "TSX_TSCONFIG_PATH": str(checkout / "tsconfig.app.json")}
    if script_name == "verify-owner-models.ts":
        env.update(configuration["models"])
        env["MODEL_ACCEPTANCE_TOKEN"] = Path(configuration["ownerTokenFile"]).read_text()
    journal.event("reserve-consumer-command", phase=phase, command=command, cwd=str(checkout), descriptor_sha256=hashlib.sha256(descriptor.read_bytes()).hexdigest())
    process = subprocess.Popen(command, cwd=checkout, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    previous: dict[signal.Signals, Any] = {}

    def cancelled(signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt(f"Web consumer interrupted by signal {signum}")

    try:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous[signum] = signal.signal(signum, cancelled)
        journal.event("consumer-runner-started", phase=phase, pid=process.pid)
        stdout, stderr = process.communicate(timeout=180)
    except subprocess.TimeoutExpired:
        pytest.fail(f"Web consumer timed out: {phase}")
    finally:
        # The nested gate owns a separate child group. Always ask that gate to
        # close and join its group, including journal failures and cancellation.
        for signum in previous:
            signal.signal(signum, signal.SIG_IGN)
        try:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
                try:
                    process.communicate(timeout=15)
                except subprocess.TimeoutExpired:
                    journal.event("consumer-runner-cleanup-failed", phase=phase, pid=process.pid, reason="canonical gate did not finish; preserve its owned resources")
                    raise
            journal.event("consumer-runner-joined", phase=phase, pid=process.pid, exit_code=process.returncode)
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
    assert process.returncode == 0, stdout + stderr
    receipt = json.loads(stdout.strip().splitlines()[-1])
    assert receipt["raw_exit"] == 0 and receipt["exit_code"] == 0
    output = Path(receipt["journal"]).with_suffix(".output")
    result = json.loads(output.read_text().strip().splitlines()[-1])
    assert result["mode"] == phase and result["status"] == "passed", result
    journal.event("consumer-result", phase=phase, receipt=receipt, result=result)
    return result


@pytest.fixture
def provider_probe_http() -> Iterator[tuple[list[str], list[dict[str, str]]]]:
    """Use the active OpenAI-compatible adapter against owned real HTTP."""
    journal = ResourceJournal("web-provider-probe-http")
    calls: list[dict[str, str]] = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            assert self.path == "/first/v1/models" and self.headers.get("Authorization") == "Bearer controlled-provider-one"
            calls.append({"path": self.path, "model": "inventory"})
            body = json.dumps({"data": [{"id": "controlled/embedding", "context_length": 4567}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            model = payload["model"]
            calls.append({"path": self.path, "model": model})
            assert self.path.endswith("/chat/completions")
            body = json.dumps(
                {
                    "id": "fixture",
                    "object": "chat.completion",
                    "created": 1,
                    "model": model,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ExitStack() as cleanup:
        for _attempt in range(32):
            port = 30000 + int(uuid4().hex[:4], 16) % 20000
            address = ("127.0.0.1", port)
            journal.event("reserve-listener", address=list(address))
            server = ThreadingHTTPServer(address, Provider, bind_and_activate=False)
            cleanup.callback(server.server_close)
            try:
                server.server_bind()
                break
            except OSError:
                server.server_close()
        else:
            raise RuntimeError("No owned provider listener available")
        server.server_activate()
        thread = threading.Thread(target=server.serve_forever, name="web-provider-probe")
        journal.event("reserve-thread", name=thread.name, listener=list(address))

        def stop() -> None:
            if thread.ident is not None:
                server.shutdown()
                thread.join(timeout=5)
            server.server_close()
            with socket.socket() as probe:
                absent = probe.connect_ex(address) != 0
            journal.event("provider-cleanup-readback", address=list(address), listener_absent=absent, thread_absent=not thread.is_alive(), calls=calls)
            assert absent and not thread.is_alive()

        cleanup.callback(stop)
        thread.start()
        yield [f"http://127.0.0.1:{port}/{lane}/v1" for lane in ("first", "second")], calls


def test_actual_web_provider_instances_and_foreign_denials(
    rest_documents: dict[str, Any], provider_probe_http: tuple[list[str], list[dict[str, str]]], tmp_path: Path, record_property: Callable[[str, object], None]
) -> None:
    from api.db.db_models import Tenant, TenantModel, TenantModelInstance, TenantModelProvider
    from api.db.joint_services.tenant_model_service import get_model_config_by_id

    env = rest_documents
    journal = env["journal"]
    checkout, web_sha = _pinned_checkout()
    private = tmp_path / "provider-web-private"
    evidence = journal.path.parent / (journal.run_id + "-web-consumer")
    journal.event("reserve-consumer-directories", private=str(private), evidence=str(evidence))
    private.mkdir(mode=0o700)
    evidence.mkdir(mode=0o700)
    descriptor_path = Path(os.environ.get("I_WEB_ACCEPTANCE_DESCRIPTOR_PATH", str(private / "descriptor.json")))
    files = [private / "owner.token", private / "foreign.token", private / "provider.keys.json", private / "readback.json", descriptor_path]
    keys = [
        json.dumps({"api_key": "controlled-provider-one", "is_tools": True, "opaque": {"instance": 1}}, separators=(",", ":")),
        json.dumps({"api_key": "controlled-provider-two", "is_tools": False, "opaque": {"instance": 2}}, separators=(",", ":")),
    ]
    descriptor = {
        "origin": env["base"],
        "ownerTokenFile": str(files[0]),
        "foreignTokenFile": str(files[1]),
        "providerKeyFile": str(files[2]),
        "providerBaseURLs": provider_probe_http[0],
        "owners": {"ownerId": env["owners"][0], "foreignId": env["owners"][1]},
        "providerName": "OpenAI-API-Compatible",
        "instanceNames": ["web-first-" + journal.run_id[:12], "web-second-" + journal.run_id[:12]],
        "modelName": "web/model-" + journal.run_id[:12],
        "scratchDatabase": env["engine"].url.database,
        "readbackFile": str(files[3]),
    }
    journal.event(
        "reserve-web-model-resources",
        database=descriptor["scratchDatabase"],
        owners=env["owners"],
        provider=descriptor["providerName"],
        instances=descriptor["instanceNames"],
        model=descriptor["modelName"],
        private_paths=[str(path) for path in files],
    )
    owned_files: list[Path] = []
    try:
        _private_file(files[0], env["jwt"][0], journal, owned_files)
        _private_file(files[1], env["jwt"][1], journal, owned_files)
        _private_file(files[2], json.dumps(keys), journal, owned_files)
        _private_file(descriptor_path, json.dumps(descriptor), journal, owned_files)
        result = _consumer(checkout, descriptor_path, "owner", evidence, journal)
        probes = [call for call in provider_probe_http[1] if call["path"] != "/first/v1/models"]
        assert len(probes) == 5 and len(provider_probe_http[1]) == 8
        assert sum(call["path"] == "/first/v1/chat/completions" for call in probes) == 3
        assert {call["path"] for call in probes} == {"/first/v1/chat/completions", "/second/v1/chat/completions"}
        assert {call["model"] for call in probes} == {descriptor["modelName"]}
        journal.event("actual-web-create-provider-probes", calls=provider_probe_http[1], verify_and_create_each_revalidated=True)
        _private_file(files[3], json.dumps(result), journal, owned_files)
        identifier = result["modelIds"]["surviving"]
        deleted_id = result["modelIds"]["deleted"]
        owner_id = env["owners"][0]
        with Session(env["engine"]) as db:
            provider = db.scalars(select(TenantModelProvider).where(TenantModelProvider.tenant_id == owner_id)).one()
            assert provider.provider_name == descriptor["providerName"]
            instance = db.scalars(select(TenantModelInstance).where(TenantModelInstance.provider_id == provider.id)).one()
            assert instance.instance_name == descriptor["instanceNames"][0]
            assert instance.api_key == keys[0] and instance.base_url == "https://w-edited.invalid" and instance.region == ""
            assert instance.status == "active"
            synced = db.get(TenantModel, result["syncedModelId"])
            assert synced is not None and synced.instance_id == instance.id and synced.model_name == "controlled/embedding"
            assert synced.model_types == ["embedding"] and synced.max_tokens == 4567
            model = db.get(TenantModel, identifier)
            assert model is not None and model.provider_id == provider.id
            assert model.max_tokens == 0 and model.status == "active"
            assert model.instance_id == instance.id and model.model_name == descriptor["modelName"]
            assert set(model.model_types) == {"chat", "image2text"} and model.is_tools is False
            assert db.get(TenantModel, deleted_id) is None
            tenant = db.get(Tenant, owner_id)
            assert tenant is not None and tenant.tenant_llm_id == identifier and tenant.llm_id == str(identifier)
            assert tenant.tenant_ocr_id is None and not tenant.ocr_id
            for capability in ("chat", "image2text"):
                config = get_model_config_by_id(db, identifier, tenant_id=owner_id, model_type=capability)
                assert config["api_base"] == instance.base_url and config["mdl_type"] == capability
                assert config["api_key"] == "controlled-provider-one" and config["is_tools"] is False
                assert json.loads(config["api_key_payload"])["opaque"] == {"instance": 1}
        before = snapshot(env)
        foreign = _consumer(checkout, descriptor_path, "foreign", evidence, journal)
        assert len(foreign["statuses"]) == 5 and foreign["ownerModelsHidden"] is True
        assert snapshot(env) == before
        journal.event("web-foreign-independent-readback", database=descriptor["scratchDatabase"], sql_objects_unchanged=True, statuses=foreign["statuses"])
        cleanup = _consumer(checkout, descriptor_path, "cleanup", evidence, journal)
        assert cleanup["providerAbsent"] and cleanup["modelsAbsent"] and cleanup["defaultsCleared"]
        with Session(env["engine"]) as db:
            assert db.scalar(select(func.count()).select_from(TenantModelProvider).where(TenantModelProvider.tenant_id == owner_id)) == 0
            assert db.scalar(select(func.count()).select_from(TenantModel).where(TenantModel.provider_id == provider.id)) == 0
            assert db.get(TenantModel, identifier) is None
            tenant = db.get(Tenant, owner_id)
            assert tenant is not None and tenant.tenant_llm_id is None and not tenant.llm_id and tenant.tenant_ocr_id is None and not tenant.ocr_id
        journal.event("web-cleanup-independent-readback", database=descriptor["scratchDatabase"], provider_instance_model_absent=True, defaults_cleared=True)
        record_property("actual_web_provider_instance_sql", json.dumps({"web_sha": web_sha, "owner": result, "foreign": foreign, "cleanup": cleanup}))
    finally:
        for path in owned_files:
            if path.exists():
                path.unlink()
        private.rmdir()
        journal.event("consumer-private-cleanup", files_absent=all(not path.exists() for path in owned_files), directory_absent=not private.exists())


def test_actual_web_microsoft_connector_contract_and_foreign_denials(
    rest_documents: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_property: Callable[[str, object], None]
) -> None:
    from api.db.db_models import Connector, SyncLogs
    from tests.support.teams_onedrive_fakes import CREDS, MicrosoftHTTP, install_graph

    env = rest_documents
    journal = env["journal"]
    checkout, web_sha = _pinned_checkout()
    teams, drive = MicrosoftHTTP("teams"), MicrosoftHTTP("onedrive")

    def graph(url: str, **kwargs: Any) -> Any:
        return (teams if "/v1.0/teams" in url else drive)(url, **kwargs)

    auth = install_graph(monkeypatch, graph)
    private = tmp_path / "microsoft-web-private"
    evidence = journal.path.parent / (journal.run_id + "-microsoft-web-consumer")
    journal.event("reserve-consumer-directories", private=str(private), evidence=str(evidence))
    private.mkdir(mode=0o700)
    evidence.mkdir(mode=0o700)
    descriptor_path = Path(os.environ.get("I_WEB_ACCEPTANCE_DESCRIPTOR_PATH", str(private / "descriptor.json")))
    files = [private / "owner.token", private / "foreign.token", private / "readback.json", descriptor_path]
    descriptor = {
        "origin": env["base"],
        "ownerTokenFile": str(files[0]),
        "foreignTokenFile": str(files[1]),
        "readbackFile": str(files[2]),
        "owners": {"ownerId": env["owners"][0], "foreignId": env["owners"][1]},
        "scratchDatabase": env["engine"].url.database,
        "connectorCredentials": CREDS,
        "connectorNames": ["web-teams-" + journal.run_id, "web-onedrive-" + journal.run_id],
    }
    owned_files: list[Path] = []
    script = "verify-microsoft-connector-routes.ts"
    try:
        _private_file(files[0], env["jwt"][0], journal, owned_files)
        _private_file(files[1], env["jwt"][1], journal, owned_files)
        _private_file(descriptor_path, json.dumps(descriptor), journal, owned_files)
        result = _consumer(checkout, descriptor_path, "owner", evidence, journal, script)
        _private_file(files[2], json.dumps(result), journal, owned_files)
        # Teams walks two pages; OneDrive checks both explicitly selected
        # drives. Each Graph read asks MSAL's real cache API for a token.
        assert auth == {"constructed": 2, "acquired": 4}
        assert len(teams.calls) == len(drive.calls) == 2
        identifiers = set(result["ids"].values())
        with Session(env["engine"]) as db:
            rows = list(db.scalars(select(Connector).where(Connector.tenant_id == env["owners"][0])))
            assert len(rows) == 2 and {row.id for row in rows} == identifiers
            for row in rows:
                config = row.config
                assert row.name in descriptor["connectorNames"]
                assert row.refresh_freq == 0 and row.prune_freq == 0
                assert config["sync_deleted_files"] is False and "batch_size" not in config and "sync_batch_size" not in config
                assert config["consumer_extension"] == {"retained": True, "version": 1}
                assert config["credentials"] == {**CREDS, "consumer_extension": {"retained": "opaque-microsoft-field"}}
                assert config["consumer_patch"] == row.source + "-updated"
                if row.source == "onedrive":
                    assert config["drive_ids"] == ["A", "B"] and config["folder_path"] == ""
            assert db.scalar(select(func.count()).select_from(SyncLogs)) == 0
        before = snapshot(env)
        counts = (len(teams.calls), len(drive.calls), dict(auth))
        foreign = _consumer(checkout, descriptor_path, "foreign", evidence, journal, script)
        assert foreign["ownerConnectorsHidden"] is True
        assert snapshot(env) == before
        assert (len(teams.calls), len(drive.calls), auth) == counts
        cleanup = _consumer(checkout, descriptor_path, "cleanup", evidence, journal, script)
        assert cleanup["connectorsAbsent"] is True
        with Session(env["engine"]) as db:
            assert db.scalar(select(func.count()).select_from(Connector).where(Connector.id.in_(identifiers))) == 0
            assert db.scalar(select(func.count()).select_from(SyncLogs)) == 0
        assert (len(teams.calls), len(drive.calls), auth) == counts
        journal.event(
            "microsoft-web-independent-readback",
            database=descriptor["scratchDatabase"],
            connectors=sorted(identifiers),
            auth_count=auth["constructed"],
            teams_requests=teams.calls,
            drive_requests=drive.calls,
            foreign_sql_objects_graph_unchanged=True,
            connectors_absent=True,
        )
        record_property("actual_web_microsoft_sql", json.dumps({"web_sha": web_sha, "owner": result, "foreign": foreign, "cleanup": cleanup}))
    finally:
        for path in owned_files:
            if path.exists():
                path.unlink()
        private.rmdir()
        journal.event("consumer-private-cleanup", files_absent=all(not path.exists() for path in owned_files), directory_absent=not private.exists())


@pytest.fixture
def provider_form_http() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """Serve the actual PaddleOCR, SoMark and chat SDK wire protocols on one owned port."""
    journal = ResourceJournal("provider-form-sdk-http")
    calls: list[dict[str, Any]] = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_HEAD(self) -> None:
            assert self.path == "/somark"
            self.send_response(200)
            self.end_headers()

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            payload = {} if self.path.startswith("/somark/") else json.loads(body)
            calls.append({"path": self.path, "model": payload.get("model"), "authSHA256": hashlib.sha256(self.headers.get("Authorization", "").encode()).hexdigest()})
            if self.path == "/somark/parse/async":
                assert b"%PDF" in body
                assert b'name="api_key"' not in body and b"enable_text_cross_page" in body
                for field in ("element_formats", "feature_config"):
                    match = re.search(rb'name="' + field.encode() + rb'"\r\n\r\n([^\r\n]+)', body)
                    assert match
                    calls[-1][field] = json.loads(match[1])
                value = {"code": 0, "data": {"task_id": "probe"}}
            elif self.path == "/somark/parse/async_check":
                assert body == b"task_id=probe"
                page = {"page_num": 0, "page_size": {"w": 240, "h": 80}, "blocks": [{"type": "text", "content": "controlled SoMark text", "bbox": [10, 10, 100, 40]}]}
                value = {"code": 0, "data": {"status": "SUCCESS", "result": {"outputs": {"json": {"pages": [page]}}}}}
            elif self.path == "/paddle/layout-parsing":
                value = {
                    "errorCode": 0,
                    "result": {"layoutParsingResults": [{"prunedResult": {"parsing_res_list": [{"block_content": "controlled Paddle text", "block_label": "text", "block_bbox": [10, 10, 100, 40]}]}}]},
                }
            else:
                assert self.path.endswith("/chat/completions")
                value = {
                    "id": "controlled",
                    "object": "chat.completion",
                    "created": 1,
                    "model": payload["model"],
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                }
            raw = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with ExitStack() as cleanup:
        address = ("127.0.0.1", 30000 + int(uuid4().hex[:4], 16) % 20000)
        journal.event("reserve-listener", address=list(address))
        server = ThreadingHTTPServer(address, Provider, bind_and_activate=False)
        cleanup.callback(server.server_close)
        server.server_bind()
        server.server_activate()
        thread = threading.Thread(target=server.serve_forever, name="provider-form-sdk")
        journal.event("reserve-thread", name=thread.name, address=list(address))
        thread.start()
        cleanup.callback(thread.join, 5)
        cleanup.callback(server.shutdown)
        yield f"http://127.0.0.1:{address[1]}", calls
    with socket.socket() as reader:
        assert reader.connect_ex(address) != 0
    assert not thread.is_alive()
    journal.event("listener-cleanup-readback", address=list(address), absent=True, thread_absent=True, requests=calls)


def test_actual_web_forms_ocr_volc_multi_capabilities_and_sql(
    rest_documents: dict[str, Any], provider_form_http: tuple[str, list[dict[str, Any]]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_property: Callable[[str, object], None]
) -> None:
    import asyncio

    from api.db.db_models import Tenant, TenantModel, TenantModelInstance, TenantModelProvider
    from api.db.joint_services.tenant_model_service import get_model_config_by_id
    from api.db.services.llm_service import LLMBundle

    env = rest_documents
    journal = env["journal"]
    use_owned_provider_probe(monkeypatch, journal)
    checkout, web_sha = _pinned_checkout()
    base, calls = provider_form_http
    monkeypatch.setenv("SOMARK_BASE_URL", base + "/somark")
    private = tmp_path / "provider-forms-private"
    evidence = journal.path.parent / (journal.run_id + "-form-consumer")
    journal.event("reserve-form-directories", private=str(private), evidence=str(evidence))
    private.mkdir(mode=0o700)
    evidence.mkdir(mode=0o700)
    paths = {name: private / name for name in ("owner.token", "foreign.token", "forms.json", "readback.json", "descriptor.json")}
    forms = [
        {
            "provider": "XunFei Spark",
            "instanceName": "form-spark",
            "values": {"apiKey": "controlled-spark", "baseUrl": base + "/spark/v2"},
        },
        {
            "provider": "VolcEngine",
            "instanceName": "form-volc-first",
            "values": {
                "apiKey": "controlled-volc-first",
                "endpointId": "ep-first",
                "baseUrl": base + "/first/v3",
                "modelType": "chat,image2text",
                "modelName": "shared-display",
                "maxTokens": 0,
                "isTools": False,
            },
        },
        {
            "provider": "VolcEngine",
            "instanceName": "form-volc-second",
            "values": {
                "apiKey": "controlled-volc-second",
                "endpointId": "ep-second",
                "baseUrl": base + "/second/v3",
                "modelType": "chat,image2text",
                "modelName": "shared-display",
                "maxTokens": 0,
                "isTools": False,
            },
        },
        {
            "provider": "SoMark",
            "instanceName": "form-somark",
            "values": {
                "baseUrl": base + "/somark",
                "modelName": "SoMark",
                "somark": {
                    "somark_image_format": "base64",
                    "somark_formula_format": "ascii",
                    "somark_table_format": "markdown",
                    "somark_enable_image_understanding": False,
                    "somark_enable_table_image": False,
                    "somark_keep_header_footer": True,
                    "somark_enable_inline_image": False,
                    "somark_enable_title_level_recognition": True,
                    "somark_enable_table_cross_page": True,
                    "somark_enable_text_cross_page": False,
                },
            },
        },
        {
            "provider": "PaddleOCR",
            "instanceName": "form-paddle",
            "values": {
                "paddleocrApiUrl": base + "/paddle/layout-parsing",
                "paddleocrAccessToken": "controlled-paddle",
                "paddleocrAlgorithm": "PaddleOCR-VL",
                "modelName": "PaddleOCR",
                "maxTokens": 0,
                "isTools": False,
            },
        },
        {
            "provider": "OpenRouter",
            "instanceName": "form-router",
            "values": {"apiKey": "controlled-router", "baseUrl": base + "/router/v1", "modelType": "chat,image2text", "modelName": "router-display", "maxTokens": 0, "isTools": False},
        },
    ]
    descriptor = {
        "origin": env["base"],
        "ownerTokenFile": str(paths["owner.token"]),
        "foreignTokenFile": str(paths["foreign.token"]),
        "formsFile": str(paths["forms.json"]),
        "readbackFile": str(paths["readback.json"]),
        "scratchDatabase": env["engine"].url.database,
    }
    journal.event(
        "reserve-web-form-resources",
        private_paths=[str(path) for path in paths.values()],
        database=descriptor["scratchDatabase"],
        forms=[{key: value for key, value in form.items() if key != "values"} for form in forms],
    )
    owned: list[Path] = []
    script = "verify-provider-form-routes.ts"
    try:
        for name, value in (("owner.token", env["jwt"][0]), ("foreign.token", env["jwt"][1]), ("forms.json", json.dumps(forms)), ("descriptor.json", json.dumps(descriptor))):
            _private_file(paths[name], value, journal, owned)
        # The real Web script reserves and exclusively creates its readback file.
        owned.append(paths["readback.json"])
        result = _consumer(checkout, paths["descriptor.json"], "owner", evidence, journal, script)
        assert result["emptyCandidateStatuses"] == [400, 400]
        assert len(calls) == 14
        spark = [call for call in calls if call["path"] == "/spark/v2/chat/completions"]
        assert len(spark) == 2 and {call["model"] for call in spark} == {"spark-x2.5-1.7b"}
        assert {call["authSHA256"] for call in spark} == {hashlib.sha256(b"Bearer controlled-spark").hexdigest()}
        assert [call["path"] for call in calls if call["path"].startswith("/somark/")] == ["/somark/parse/async", "/somark/parse/async_check"] * 2
        for call in calls:
            if call["path"] == "/somark/parse/async":
                assert call["element_formats"] == {"image": "base64", "formula": "ascii", "table": "markdown", "cs": "image"}
                assert call["feature_config"] == {
                    "enable_image_understanding": False,
                    "enable_table_image": False,
                    "keep_header_footer": True,
                    "enable_inline_image": False,
                    "enable_title_level_recognition": True,
                    "enable_table_cross_page": True,
                    "enable_text_cross_page": False,
                }
        assert len([call for call in calls if call["path"] == "/paddle/layout-parsing"]) == 2
        for lane in ("first", "second"):
            selected = [call for call in calls if call["path"] == f"/{lane}/v3/chat/completions"]
            assert len(selected) == 2 and {call["model"] for call in selected} == {"ep-" + lane}
            assert {call["authSHA256"] for call in selected} == {hashlib.sha256(("Bearer controlled-volc-" + lane).encode()).hexdigest()}
        identifiers = {form["modelIds"][0] for form in result["forms"]}
        with Session(env["engine"]) as reader:
            for form in result["forms"]:
                identifier = form["modelIds"][0]
                model = reader.get(TenantModel, identifier)
                assert model is not None
                instance = reader.get(TenantModelInstance, model.instance_id)
                provider = reader.get(TenantModelProvider, model.provider_id)
                assert provider is not None and provider.tenant_id == env["owners"][0]
                if form["provider"] == "XunFei Spark":
                    assert instance.api_key == "controlled-spark" and instance.base_url == base + "/spark/v2"
                    assert model.max_tokens == 128000 and model.is_tools is True and model.model_name == "spark-x2.5-1.7b"
                else:
                    assert model.max_tokens == 0 and model.is_tools is False
                assert model.model_types == form["candidate"]["custom_model"]["model_types"]
                assert hashlib.sha256(instance.api_key.encode()).hexdigest() == form["credentialSHA256"]
                if form["provider"] == "SoMark":
                    config = get_model_config_by_id(reader, identifier, tenant_id=env["owners"][0], model_type="ocr")
                    assert config["api_base"] == base + "/somark"
                    assert instance.api_key == ""
                    credential = json.loads(config["api_key"])
                    for name, value in form["candidate"]["custom_model"]["extra"].items():
                        assert model.extra[name] == value == credential[name]
                    assert credential["somark_base_url"] == config["api_base"] and not credential.get("somark_api_key")
                if form["provider"] == "VolcEngine":
                    credential = json.loads(instance.api_key)
                    assert set(credential) == {"api_key", "endpoint_id"} and model.model_name == "shared-display"

                    async def infer() -> None:
                        for capability in ("chat", "image2text"):
                            config = get_model_config_by_id(reader, identifier, tenant_id=env["owners"][0], model_type=capability)
                            bundle = LLMBundle(reader, env["owners"][0], config, max_retries=0)
                            bundle.db = None
                            try:
                                answer, _tokens = await bundle.mdl.async_chat("", [{"role": "user", "content": "hello"}], {})
                                assert answer == "OK" and bundle.mdl.model_name == credential["endpoint_id"]
                            finally:
                                await bundle.aclose()

                    asyncio.run(infer())
            owner = reader.get(Tenant, env["owners"][0])
            for choice in result["defaults"]:
                from api.db.model_contract import DEFAULT_MODEL_FIELDS

                assert getattr(owner, "tenant_" + DEFAULT_MODEL_FIELDS[choice["model_type"]]) == choice["model_id"]
        before = snapshot(env)
        foreign = _consumer(checkout, paths["descriptor.json"], "foreign", evidence, journal, script)
        assert foreign["ownerModelsHidden"] is True and len(foreign["statuses"]) == 4 * len(forms)
        assert snapshot(env) == before
        cleanup = _consumer(checkout, paths["descriptor.json"], "cleanup", evidence, journal, script)
        assert cleanup["providersAbsent"] and cleanup["modelsAbsent"]
        with Session(env["engine"]) as reader:
            assert reader.scalar(select(func.count()).select_from(TenantModelProvider).where(TenantModelProvider.tenant_id == env["owners"][0])) == 0
            assert reader.scalar(select(func.count()).select_from(TenantModel).where(TenantModel.id.in_(identifiers))) == 0
        journal.event("web-form-independent-readback", web_sha=web_sha, model_ids=sorted(identifiers), no_foreign_side_effects=True, models_instances_providers_absent=True)
        record_property("actual_web_forms_sdk_sql", json.dumps({"web_sha": web_sha, "forms": result, "foreign": foreign, "cleanup": cleanup}))
    finally:
        for path in owned:
            if path.exists():
                path.unlink()
        private.rmdir()
        journal.event("web-form-private-cleanup", absent=not private.exists())


def test_actual_web_owner_models_and_foreign_denial(rest_documents: dict[str, Any], tmp_path: Path, record_property: Callable[[str, object], None]) -> None:
    from api.db.db_models import TenantModel, UserTenant
    from tests.support.registered_model import register_model

    env = rest_documents
    journal = env["journal"]
    checkout, web_sha = _pinned_checkout()
    record_property("web_sha", web_sha)
    user, owner = env["owners"]
    with Session(env["engine"]) as db, db.begin():
        db.add(UserTenant(id=uuid4().hex, tenant_id=owner, user_id=user, role="normal", invited_by=owner))
        visible = register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="shared").id
        hidden = register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="disabled", status="inactive").id
    evidence = journal.path.parent / (journal.run_id + "-web-owner-models")
    journal.event("reserve-consumer-directories", evidence=str(evidence))
    evidence.mkdir(mode=0o700)
    token, descriptor = tmp_path / "owner.token", tmp_path / "descriptor.json"
    configuration = {
        "ownerTokenFile": str(token),
        "models": {
            "MODEL_ACCEPTANCE_BASE": env["base"],
            "MODEL_ACCEPTANCE_OWNER": owner,
            "MODEL_ACCEPTANCE_FOREIGN": uuid4().hex,
            "MODEL_ACCEPTANCE_ID": visible,
            "MODEL_ACCEPTANCE_HIDDEN_ID": hidden,
        },
    }
    owned_files: list[Path] = []
    try:
        _private_file(token, env["jwt"][0], journal, owned_files)
        _private_file(descriptor, json.dumps(configuration), journal, owned_files)
        _consumer(checkout, descriptor, "owner", evidence, journal, "verify-owner-models.ts")
        with Session(env["engine"]) as reader:
            assert reader.get(TenantModel, visible).status == "active"
            assert reader.get(TenantModel, hidden).status == "inactive"
        journal.event("owner-models-independent-readback", database=env["engine"].url.database, shared=visible, hidden=hidden)
    finally:
        for path in owned_files:
            path.unlink()
        assert all(not path.exists() for path in owned_files)
        journal.event("owner-models-private-files-removed", paths=[str(path) for path in owned_files])
