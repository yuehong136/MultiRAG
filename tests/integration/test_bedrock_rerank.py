"""Native Bedrock wire protocol, authenticated instance creation and independent readback."""

import json
from http.server import BaseHTTPRequestHandler
from typing import Any

import boto3
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db.db_models import TenantModel, TenantModelInstance
from api.db.joint_services.tenant_model_service import get_model_config_by_id
from api.db.services.tenant_llm_service import TenantLLMService
from common import settings
from common.app_config import get_factory_llm_infos
from tests.support.provider_instances import http as http
from tests.support.provider_instances import owned_engine as owned_engine
from tests.support.provider_instances import registered_provider, use_owned_provider_probe
from tests.support.resource_journal import ResourceJournal


def test_bedrock_instance_probes_and_reranks_after_save(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    client, owner, engine, _ = http
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    use_owned_provider_probe(monkeypatch, ResourceJournal("owned-bedrock-rerank"))
    seen: list[dict[str, Any]] = []
    reject = True

    class Supplier(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            assert self.path == "/rerank"
            assert "/eu-west-1/bedrock/aws4_request" in self.headers.get("Authorization", "")
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(payload)
            count = len(payload["sources"])
            config = payload["rerankingConfiguration"]["bedrockRerankingConfiguration"]
            assert config["modelConfiguration"]["modelArn"] == "arn:aws:bedrock:eu-west-1::foundation-model/amazon.rerank-v1:0"
            assert config["numberOfResults"] == count
            body = {"results": [] if reject else [{"index": i, "relevanceScore": (i + 1) / count} for i in reversed(range(count))]}
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    key = json.dumps({"auth_mode": "access_key_secret", "bedrock_ak": "test-access", "bedrock_sk": "test-secret", "bedrock_region": "eu-west-1"})
    model = {"model_name": "amazon.rerank-v1:0", "model_types": ["rerank"], "max_tokens": 8192}
    request = {"api_key": key, "model_ids": [], "custom_model": model, "instance_name": "rank"}
    with registered_provider(Supplier, "owned-bedrock-rerank") as origin:
        make_client = boto3.client

        def local_client(service_name: str, **kwargs: Any) -> Any:
            assert service_name == "bedrock-agent-runtime"
            return make_client(service_name, endpoint_url=origin, **kwargs)

        monkeypatch.setattr(boto3, "client", local_client)
        path = "/api/v1/providers/Bedrock/instances"
        failed = client.post(path, json=request)
        assert failed.status_code == 400 and "test-secret" not in failed.text, failed.text
        with Session(engine) as reader:
            assert reader.scalar(select(TenantModel.id)) is None
            assert reader.scalar(select(TenantModelInstance.id)) is None
        reject = False
        saved = client.post(path, json=request)
        assert saved.status_code == 200 and saved.json()["data"]["has_api_key"] and "test-secret" not in saved.text, saved.text
        with Session(engine) as reader:
            model_id = reader.scalars(select(TenantModel.id)).one()
            config = get_model_config_by_id(reader, model_id, tenant_id=owner, model_type="rerank")
            adapter = TenantLLMService.model_instance(reader, owner, config)
        try:
            scores, tokens = adapter.similarity("where", ["a", "b"])
            assert scores.tolist() == [0.5, 1.0] and tokens > 0
        finally:
            adapter.client.close()
        assert len(seen) == 3
        assert seen[-1]["queries"] == [{"type": "TEXT", "textQuery": {"text": "where"}}]
        assert [x["inlineDocumentSource"]["textDocument"]["text"] for x in seen[-1]["sources"]] == ["a", "b"]
