"""SQL proof for configured defaults, env OCR and complete parser identities."""

import asyncio
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from api.db.db_models import LLM, File, Tenant, TenantModel, TenantModelInstance, TenantModelProvider, User, UserTenant
from api.db.joint_services.tenant_model_service import get_model_config_by_type_and_name, get_ocr_model_reference, resolve_parser_reference
from api.db.model_contract import parse_model_id
from api.db.services.llm_service import initialize_tenant_models
from api.db.services.model_provider_service import catalog, models_for_owner
from api.db.services.tenant_llm_service import TenantLLMService
from common import resources, settings
from common.constants import MINERU_ENV_KEYS, MISTRAL_OCR_ENV_KEYS, OPENDATALOADER_ENV_KEYS, PADDLEOCR_ENV_KEYS, SOMARK_ENV_KEYS
from tests.support.provider_instances import owned_engine as owned_engine
from tests.support.provider_instances import tenant
from tests.support.registered_model import register_model

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def isolated_initialization(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(resources._state, "secret_key", "test-only-provider-init-key")
    for key in [*MINERU_ENV_KEYS, *MISTRAL_OCR_ENV_KEYS, *PADDLEOCR_ENV_KEYS, *OPENDATALOADER_ENV_KEYS, *SOMARK_ENV_KEYS]:
        monkeypatch.delenv(key, raising=False)
    for name in ("CHAT_CFG", "EMBEDDING_CFG", "ASR_CFG", "IMAGE2TEXT_CFG", "RERANK_CFG"):
        monkeypatch.setattr(settings, name, {"model": "", "factory": "OpenAI", "api_key": "", "base_url": ""})
    for name in ("CHAT_MDL", "EMBEDDING_MDL", "ASR_MDL", "IMAGE2TEXT_MDL", "RERANK_MDL"):
        monkeypatch.setattr(settings, name, "")


def counts(engine: Engine, owner: str) -> list[int]:
    with Session(engine) as reader:
        counts = [
            reader.scalar(select(func.count()).select_from(model).where(getattr(model, field) == owner))
            for model, field in ((User, "id"), (Tenant, "id"), (UserTenant, "tenant_id"), (File, "tenant_id"))
        ]
        counts.extend(
            (
                reader.scalar(select(func.count()).select_from(TenantModel).join(TenantModelProvider, TenantModel.provider_id == TenantModelProvider.id).where(TenantModelProvider.tenant_id == owner)),
                reader.scalar(select(func.count()).select_from(TenantModelProvider).where(TenantModelProvider.tenant_id == owner)),
            )
        )
        return counts


def test_actual_catalog_scalar_projection_and_atomic_registration(owned_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.apps.restful_apis import user_api
    from api.db import init_data

    monkeypatch.setattr(
        settings,
        "FACTORY_LLM_INFOS",
        [
            {
                "name": "OpenAI",
                "tags": "LLM",
                "llm": [
                    {"llm_name": "configured", "mdl_type": ["chat", "image2text"], "max_tokens": 0, "tags": "LLM", "is_tools": False},
                    {"llm_name": "unselected", "mdl_type": "chat", "max_tokens": 8192, "tags": "LLM"},
                ],
            }
        ],
    )
    configured = {"model": "configured@OpenAI", "factory": "OpenAI", "api_key": "fixture-key", "base_url": "http://fixture.invalid/v1"}
    for name in ("CHAT_CFG", "IMAGE2TEXT_CFG"):
        monkeypatch.setattr(settings, name, configured)
    for name in ("CHAT_MDL", "IMAGE2TEXT_MDL"):
        monkeypatch.setattr(settings, name, configured["model"])
    with Session(owned_engine) as db:
        init_data.init_llm_factory(db)
    with Session(owned_engine) as reader:
        legacy = reader.get(LLM, ("OpenAI", "configured"))
        assert legacy.mdl_type == "chat" and legacy.max_tokens == 0 and "IMAGE2TEXT" in legacy.tags
    owner = uuid4().hex
    account = {"nickname": "Configured", "email": owner + "@example.test", "password": "fixture-password"}
    with Session(owned_engine) as db:
        created = user_api.user_register(db, owner, account)
        assert len(created) == 1
    assert counts(owned_engine, owner) == [1, 1, 1, 1, 1, 1]
    with Session(owned_engine) as reader:
        model = reader.scalars(select(TenantModel).join(TenantModelProvider, TenantModel.provider_id == TenantModelProvider.id).where(TenantModelProvider.tenant_id == owner)).one()
        stored = reader.get(Tenant, owner)
        assert model.model_types == ["chat", "image2text"] and model.is_tools is False and model.max_tokens == 0
        assert stored.tenant_llm_id == stored.tenant_img2txt_id == model.id
        assert get_model_config_by_type_and_name(reader, owner, "image2text", model.id)["mdl_type"] == "image2text"
        stored.parser_ids = "qa:Q&A"
        reader.commit()
        init_data.init_llm_factory(reader)
        initialize_tenant_models(reader, owner)
        reader.commit()
    with Session(owned_engine) as reader:
        assert reader.get(Tenant, owner).parser_ids == "qa:Q&A"
    assert counts(owned_engine, owner) == [1, 1, 1, 1, 1, 1]
    duplicate = uuid4().hex
    with Session(owned_engine) as db, pytest.raises(HTTPException):
        user_api.user_register(db, duplicate, account)
    assert counts(owned_engine, duplicate) == [0] * 6

    from api.db.joint_services import user_account_service

    original = user_account_service.initialize_tenant_models

    def fail_after_link(*args: Any, **kwargs: Any) -> None:
        original(*args, **kwargs)
        raise RuntimeError("controlled-after-link-failure")

    monkeypatch.setattr(user_account_service, "initialize_tenant_models", fail_after_link)
    failed = uuid4().hex
    with Session(owned_engine) as db, pytest.raises(HTTPException):
        user_api.user_register(db, failed, {**account, "email": failed + "@example.test"})
    assert counts(owned_engine, failed) == [0] * 6
    assert counts(owned_engine, owner) == [1, 1, 1, 1, 1, 1]


def test_catalog_replacement_failure_keeps_committed_catalog(owned_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.init_data import init_llm_factory

    with Session(owned_engine) as db:
        db.add(LLM(fid="preserved", llm_name="previous", mdl_type="chat", max_tokens=0, tags="LLM"))
        db.commit()
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": "OpenAI", "tags": "LLM", "llm": [{"llm_name": "bad", "mdl_type": [], "max_tokens": 0, "tags": "LLM"}]}])
    with Session(owned_engine) as db, pytest.raises(ValueError):
        init_llm_factory(db)
    with Session(owned_engine) as reader:
        assert reader.get(LLM, ("preserved", "previous")) is not None
        assert reader.get(LLM, ("OpenAI", "bad")) is None


@pytest.mark.parametrize(
    "provider,environment",
    [("MinerU", "MINERU_SERVER_URL"), ("PaddleOCR", "PADDLEOCR_API_URL"), ("OpenDataLoader", "OPENDATALOADER_APISERVER"), ("SoMark", "SOMARK_BASE_URL"), ("Mistral OCR", "MISTRAL_OCR_API_KEY")],
)
def test_env_import_is_modern_visible_idempotent_and_rollback_safe(owned_engine: Engine, monkeypatch: pytest.MonkeyPatch, provider: str, environment: str) -> None:
    monkeypatch.setenv(environment, "fixture-ocr" if provider == "Mistral OCR" else "http://127.0.0.1:39411/controlled")
    owner, aborted = uuid4().hex, uuid4().hex
    with Session(owned_engine) as db:
        db.add_all([tenant(owner), tenant(aborted)])
        db.commit()
    ensure = {
        "MinerU": TenantLLMService.ensure_mineru_from_env,
        "PaddleOCR": TenantLLMService.ensure_paddleocr_from_env,
        "OpenDataLoader": TenantLLMService.ensure_opendataloader_from_env,
        "SoMark": TenantLLMService.ensure_somark_from_env,
        "Mistral OCR": TenantLLMService.ensure_mistral_ocr_from_env,
    }[provider]
    with Session(owned_engine) as db:
        reference = ensure(db, owner)
        assert reference is not None and parse_model_id(reference) == reference
        assert ensure(db, owner) == reference
        db.commit()
    with Session(owned_engine) as reader:
        model = reader.get(TenantModel, reference)
        instance = reader.get(TenantModelInstance, model.instance_id)
        assert model.model_types == ["ocr"] and model.max_tokens == (8192 if provider == "Mistral OCR" else 0)
        composite = f"{model.model_name}@{instance.instance_name}@{provider}"
        assert resolve_parser_reference(reader, owner, reference) == (provider, reference)
        assert get_model_config_by_type_and_name(reader, owner, "ocr", reference)["instance_id"] == instance.id
        with pytest.raises(LookupError):
            get_model_config_by_type_and_name(reader, owner, "ocr", composite)
        with pytest.raises(LookupError):
            get_model_config_by_type_and_name(reader, aborted, "ocr", reference)
        assert get_ocr_model_reference(reader, owner, provider) == reference
        instance.status = "inactive"
        reader.commit()
    with Session(owned_engine) as reader:
        assert get_ocr_model_reference(reader, owner, provider) is None
        assert counts(owned_engine, owner)[4] == 1
        with pytest.raises(LookupError, match="unavailable"):
            get_model_config_by_type_and_name(reader, owner, "ocr", reference)
    with Session(owned_engine) as db:
        assert ensure(db, aborted) is not None
        db.rollback()
    assert counts(owned_engine, aborted)[4:] == [0, 0]

    async def modern_readback() -> None:
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        engine = create_async_engine(owned_engine.url)
        try:
            async with async_sessionmaker(engine)() as session:
                models = await models_for_owner(session, owner)
                assert len(models) == 1 and models[0][0].id == reference
        finally:
            await engine.dispose()

    asyncio.run(modern_readback())


def test_all_target_catalog_models_have_valid_typed_capabilities() -> None:
    from common.app_config import get_factory_llm_infos

    for factory in get_factory_llm_infos():
        for model in catalog(factory["name"]):
            assert isinstance(model.model_types, list) and len(model.model_types) == len(set(model.model_types))
            assert type(model.max_tokens) is int and model.max_tokens >= 0
    assert all(model.model_name != "mistral-ocr-latest" for model in catalog("Mistral"))
    (ocr,) = [model for model in catalog("Mistral OCR") if model.model_name == "mistral-ocr-latest"]
    assert ocr.model_types == ["ocr"] and ocr.max_tokens == 8192


def test_mistral_ocr_env_import_is_atomic_and_concurrent(owned_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    owner = uuid4().hex
    ensure = TenantLLMService.ensure_mistral_ocr_from_env
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        db.commit()
        assert ensure(db, owner) is None
        monkeypatch.setenv("MISTRAL_OCR_TABLE_FORMAT", "html")
        assert ensure(db, owner) is None
        db.commit()
    assert counts(owned_engine, owner)[4:] == [0, 0]
    monkeypatch.setenv("MISTRAL_OCR_API_KEY", "controlled-ocr")
    barrier = Barrier(2)

    def create() -> str | None:
        with Session(owned_engine) as db:
            barrier.wait(timeout=10)
            ref = ensure(db, owner)
            db.commit()
            return ref

    with ThreadPoolExecutor(max_workers=2) as pool:
        refs = [pool.submit(create) for _ in range(2)]
        first, second = (future.result(timeout=20) for future in refs)
    assert first and first == second
    assert counts(owned_engine, owner)[4:] == [1, 1]
    with Session(owned_engine) as db:
        assert get_ocr_model_reference(db, owner, "Mistral OCR") == first
        assert resolve_parser_reference(db, owner, first) == ("Mistral OCR", first)
        other = register_model(db, tenant_id=owner, provider_name="Mistral", model_name="chat-only", model_types=("chat",), instance_name="other", api_key="fixture-other")
        db.commit()
        with pytest.raises(LookupError):
            get_model_config_by_type_and_name(db, owner, "ocr", other.id)


def test_startup_and_admin_registration_keep_env_identity_atomic(owned_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from admin.server.auth import add_tenant_for_admin
    from api.db.init_data import init_superuser
    from api.db.joint_services import user_account_service
    from api.db.joint_services.user_account_service import create_new_user
    from api.db.services.user_service import UserService

    monkeypatch.setenv("PADDLEOCR_API_URL", "http://127.0.0.1:39412/controlled")
    email = uuid4().hex + "@example.test"
    with Session(owned_engine) as db:
        init_superuser(db, nickname="Startup fixture", email=email, password="fixture-password")
        owner = db.scalar(select(User.id).where(User.email == email))
        assert UUID(owner).version == 4 and UUID(owner).hex == owner
        init_superuser(db, nickname="Startup fixture", email=email, password="fixture-password")
    assert counts(owned_engine, owner) == [1, 1, 1, 0, 1, 1]
    admin_owner = uuid4().hex
    with Session(owned_engine) as db:
        UserService.save(db, id=admin_owner, email=admin_owner + "@example.test", nickname="Admin fixture", password="fixture-password")
        add_tenant_for_admin(db, {"id": admin_owner, "nickname": "Admin fixture"}, "owner")
    assert counts(owned_engine, admin_owner) == [1, 1, 1, 0, 1, 1]
    with Session(owned_engine) as db:
        result = create_new_user(db, {"nickname": "Account fixture", "email": uuid4().hex + "@example.test", "password": "fixture-password"})
        account_owner = result["user_info"]["id"]
    assert counts(owned_engine, account_owner) == [1, 1, 1, 1, 1, 1]
    with Session(owned_engine) as db:
        TenantLLMService.delete_by_tenant_id(db, account_owner)
        db.commit()
    assert counts(owned_engine, account_owner) == [1, 1, 1, 1, 0, 0]
    with Session(owned_engine) as reader:
        assert reader.scalar(select(func.count()).select_from(TenantModel)) == 2
        assert reader.scalar(select(func.count()).select_from(TenantModelInstance)) == 2
    original = user_account_service.initialize_tenant_models

    def fail_after_link(*args: Any, **kwargs: Any) -> None:
        original(*args, **kwargs)
        raise RuntimeError("controlled startup linking failure")

    monkeypatch.setattr(user_account_service, "initialize_tenant_models", fail_after_link)
    failed_email = uuid4().hex + "@example.test"
    with Session(owned_engine) as db, pytest.raises(RuntimeError):
        init_superuser(db, nickname="Failed fixture", email=failed_email, password="fixture-password")
    with Session(owned_engine) as reader:
        assert reader.scalar(select(User).where(User.email == failed_email)) is None
        assert reader.scalar(select(func.count()).select_from(TenantModel)) == 2


@pytest.mark.parametrize("provider", ["MinerU", "PaddleOCR", "OpenDataLoader", "SoMark", "Mistral OCR"])
def test_naive_and_pipeline_keep_complete_instance_reference(owned_engine: Engine, monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager
    from importlib import import_module
    from io import BytesIO
    from types import SimpleNamespace

    from pypdf import PdfWriter

    from core.app import naive
    from core.flow.parser import parser as pipeline
    from deepdoc.parser.pdf_parser import RAGFlowPdfParser

    owner = uuid4().hex
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        ids = [
            register_model(db, tenant_id=owner, provider_name=provider, model_name="shared-name@revision", model_types=("ocr",), instance_name=name, api_key="fixture-" + name, max_tokens=0).id
            for name in ("first", "second")
        ]
        db.get(Tenant, owner).tenant_ocr_id = ids[1]
        db.commit()

    @contextmanager
    def connection() -> Iterator[Session]:
        with Session(owned_engine) as db:
            yield db

    class ControlledParser(RAGFlowPdfParser):
        outlines: list[Any] = []
        is_english = True

        def __init__(self, identifier: str) -> None:
            self.identifier = identifier

        def parse_pdf(self, *args: Any, **kwargs: Any) -> tuple[list[tuple[str, ...]], list[Any]]:
            # Match the production adapters' raw/paper pairs and manual/pipeline triples.
            if provider in {"PaddleOCR", "Mistral OCR"} and kwargs.get("parse_method") not in {"pipeline", "manual"}:
                return [(str(self.identifier), "text" if kwargs.get("parse_method") == "paper" else "")], []
            return [(str(self.identifier), "text", "")], []

        def extract_positions(self, *args: Any) -> list[Any]:
            return []

        def crop(self, *args: Any, need_position: bool = False, **kwargs: Any) -> tuple[None, list[Any]] | None:
            return (None, []) if need_position else None

    calls: list[str] = []

    def bundle(_db: Session, _owner: str, config: dict[str, Any], **kwargs: Any) -> Any:
        calls.append(str(config["id"]))
        return SimpleNamespace(mdl=ControlledParser(config["id"]))

    for module in (naive, pipeline):
        monkeypatch.setattr(module, "db_connection", connection)
        monkeypatch.setattr(module, "LLMBundle", bundle)
    outputs: dict[str, Any] = {}
    config = {"parse_method": ids[1], "output_format": "json", "preprocess": []}
    process = SimpleNamespace(
        _param=SimpleNamespace(setups={"pdf": config}), _canvas=SimpleNamespace(_tenant_id=owner), callback=lambda *args: None, set_output=lambda key, value: outputs.__setitem__(key, value)
    )
    slug = provider.lower().replace(" ", "_")
    method = getattr(naive, "by_" + slug)
    for explicit in (True, False):
        config["parse_method"] = ids[1] if explicit else provider
        pipeline.Parser._pdf(process, "fixture.pdf", b"controlled-pdf")
        assert outputs["json"][0]["text"] == str(ids[1])
        options = {slug + "_llm_name": config["parse_method"]} if explicit else {}
        sections, _, _ = method("fixture.pdf", binary=b"controlled-pdf", tenant_id=owner, **options)
        assert sections[0][0] == str(ids[1])
    # An explicit ID must select the first instance over the default.
    config["parse_method"] = ids[0]
    config["layout_recognizer"] = "previous@MinerU"
    pipeline.Parser._pdf(process, "fixture.pdf", b"controlled-pdf")
    assert outputs["json"][0]["text"] == str(ids[0])
    assert calls == [str(ids[1])] * 4 + [str(ids[0])]
    calls.clear()
    if provider in {"Mistral OCR", "PaddleOCR"}:
        other = uuid4().hex
        with Session(owned_engine) as db:
            db.add(tenant(other))
            foreign_id = register_model(db, tenant_id=other, provider_name=provider, model_name="shared-name@revision", model_types=("ocr",), instance_name="first", api_key="foreign").id
            chat_id = register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="chat-only", model_types=("chat",)).id
            db.commit()

        with Session(owned_engine) as db:
            assert get_model_config_by_type_and_name(db, owner, "ocr", ids[0])["llm_name"] == "shared-name@revision"
            assert get_ocr_model_reference(db, owner, provider) == ids[1]
        assert naive.resolve_pdf_parser(owner, False) == (False, None)
        assert naive.resolve_pdf_parser(owner, True) == (True, None)
        assert naive.resolve_pdf_parser(owner, "Plain Text") == ("Plain Text", None)
        writer = PdfWriter()
        writer.add_blank_page(width=240, height=160)
        payload = BytesIO()
        writer.write(payload)

        def invoke(strategy: str, reference: str) -> list[dict[str, Any]]:
            return import_module("core.app." + strategy).chunk(
                "demo.pdf",
                binary=payload.getvalue(),
                from_page=0,
                to_page=1,
                lang="English",
                callback=lambda *args, **kwargs: None,
                tenant_id=owner,
                parser_config={"layout_recognize": reference, "chunk_token_num": 128, "delimiter": "\n"},
                vision_model=None,
            )

        for strategy in ("book", "laws", "manual", "naive", "one", "paper", "presentation"):
            chunks = invoke(strategy, ids[0])
            assert calls == [ids[0]], strategy
            assert any(ids[0] in row["content_with_weight"] for row in chunks), strategy
            calls.clear()
            for rejected in (foreign_id, chat_id):
                with pytest.raises(LookupError):
                    invoke(strategy, rejected)
                assert not calls, strategy

    config["pages"] = [[2, 2]]
    if provider == "Mistral OCR":
        pipeline.Parser._pdf(process, "fixture.pdf", b"controlled-pdf")
        assert calls == [str(ids[0])]
        calls.clear()
    else:
        with pytest.raises(ValueError, match="cannot restrict pages"):
            pipeline.Parser._pdf(process, "fixture.pdf", b"controlled-pdf")
    del config["pages"]
    process._canvas._tenant_id = uuid4().hex
    with pytest.raises(LookupError):
        pipeline.Parser._pdf(process, "fixture.pdf", b"controlled-pdf")
    process._canvas._tenant_id = owner
    config["parse_method"] = ids[1]
    with Session(owned_engine) as db:
        db.get(TenantModel, ids[1]).status = "inactive"
        db.commit()
    with Session(owned_engine) as reader:
        assert get_ocr_model_reference(reader, owner, provider) == str(ids[0])
        assert reader.get(Tenant, owner).tenant_ocr_id == ids[1]
    with pytest.raises(LookupError, match="unavailable"):
        pipeline.Parser._pdf(process, "fixture.pdf", b"controlled-pdf")
    if provider in {"Mistral OCR", "PaddleOCR"}:
        with pytest.raises(LookupError, match="unavailable"):
            invoke("book", ids[1])
    assert not calls


def test_default_admin_first_start_model_failure_rolls_back_user(owned_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from admin.server.auth import init_default_admin
    from api.db.joint_services import user_account_service

    monkeypatch.setenv("PADDLEOCR_API_URL", "http://127.0.0.1:39413/controlled")
    original = user_account_service.initialize_tenant_models
    calls = 0

    def fail_after_env_link(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        original(*args, **kwargs)
        if calls == 1:
            raise RuntimeError("controlled first-admin post-env failure")

    with monkeypatch.context() as patch:
        patch.setattr(user_account_service, "initialize_tenant_models", fail_after_env_link)
        with Session(owned_engine) as db, pytest.raises(RuntimeError, match="post-env"):
            init_default_admin(db)
    assert calls == 1
    with Session(owned_engine) as reader:
        assert all(reader.scalar(select(func.count()).select_from(model)) == 0 for model in (User, Tenant, UserTenant, TenantModel, TenantModelInstance, TenantModelProvider))
    with Session(owned_engine) as db:
        init_default_admin(db)
        init_default_admin(db)
    with Session(owned_engine) as reader:
        user = reader.scalars(select(User)).one()
        assert UUID(user.id).version == 4 and UUID(user.id).hex == user.id
        assert user.email == "admin@datav.com" and user.is_superuser is True
        assert reader.get(Tenant, user.id) is not None
        assert reader.scalars(select(UserTenant)).one().role == "owner"
        model = reader.scalars(select(TenantModel)).one()
        assert model.max_tokens == 0 and model.model_types == ["ocr"]


@pytest.mark.parametrize(("region", "expected"), [("intl", 128000), ("", 32768)])
def test_registered_context_limit_uses_regional_factory_without_overwriting_explicit_zero(owned_engine: Engine, monkeypatch: pytest.MonkeyPatch, region: str, expected: int) -> None:
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": name, "llm": [{"llm_name": "sample", "max_tokens": limit}]} for name, limit in [("SILICONFLOW", 32768), ("siliconflow_intl", 128000)]])
    owner = uuid4().hex
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        model = register_model(db, tenant_id=owner, provider_name="SILICONFLOW", model_name="sample", max_tokens=0)
        identifier = model.id
        db.get(TenantModelInstance, model.instance_id).region = region
        db.commit()
    for override, limit in [(0, 0), (None, expected), (2048, 2048)]:
        with Session(owned_engine) as db:
            db.get(TenantModel, identifier).extra = {} if override is None else {"max_tokens": override}
            db.commit()
        with Session(owned_engine) as reader:
            assert get_model_config_by_type_and_name(reader, owner, "chat", identifier)["max_tokens"] == limit
