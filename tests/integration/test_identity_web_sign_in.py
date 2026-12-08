"""Real PostgreSQL tests for EIM-I6 binding through a Feishu web sign-in (EIM-ADR-29 point 5).

The login app's ``open_id`` is the same identity the enterprise connection of
that app sees, so a basic-tier login identity proves which account a person
already uses. These tests pin how one I6 transaction binds that account, when
it refuses, and that the login identity follows the binding.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from api.db import ExternalIdentityState, IdentityProviderHealthState, UserAccountKind, UserTenantRole
from api.db.db_models import (
    ExternalIdentity,
    ExternalIdentityAlias,
    IdentityBindingEvent,
    IdentityLinkCode,
    IdentityProviderAccount,
    IdentityProviderTenant,
    IdentityTenantPolicy,
    Tenant,
    User,
    UserLoginIdentity,
    UserTenant,
)
from api.identity.contracts import AliasKey, IdentityErrorCode, ProviderAliasType, ProviderContext, ProvisioningAction, ProvisioningMode
from api.identity.providers.contracts import (
    ExternalIdentityAssertion,
    ProviderDirectoryStatus,
    ProviderErrorCode,
    ProviderIdentity,
    ProviderIdentityResult,
    ProviderIdentityStatus,
)
from api.identity.provisioning import HmacLinkCodeCodec, IdentityProvisioningService
from api.identity.provisioning_contracts import (
    ProvisioningOutcome,
    ProvisioningPolicyCreate,
    ProvisioningPolicyWriteOutcome,
    ProvisioningRepositoryError,
    ProvisioningResult,
    ProvisioningStatus,
    VerifiedProvisioningAlias,
    VerifiedProvisioningCommand,
    WebSignInBinding,
)
from api.identity.provisioning_repository import SqlAlchemyIdentityProvisioningRepository
from api.identity_adapters.channel_runtime import IdentityProviderRegistry, SqlAlchemyChannelIdentityReader
from api.identity_adapters.web_login import EnterpriseWebLogin
from api.web_login.enterprise import EnterpriseStatus, FeishuSignInProof
from common.constants import StatusEnum
from tests.support.database import scratch_database

_ACTION = {
    ProvisioningMode.JIT: ProvisioningAction.CREATE_NORMAL_MEMBER,
    ProvisioningMode.LINK_ONLY: ProvisioningAction.REQUIRE_LINK,
    ProvisioningMode.PREPROVISIONED: ProvisioningAction.BIND_PREPROVISIONED,
}


@dataclass(slots=True)
class _Graph:
    factory: async_sessionmaker[AsyncSession]
    tenant_id: str
    account_id: str
    provider_tenant_key: str
    account_key: str
    now: datetime
    users: list[str] = field(default_factory=list)

    @property
    def context(self) -> ProviderContext:
        return ProviderContext(
            tenant_id=self.tenant_id,
            provider="feishu",
            provider_tenant_key=self.provider_tenant_key,
            provider_account_id=self.account_id,
            provider_account_key=self.account_key,
            provider_account_revision=1,
        )

    @property
    def repository(self) -> SqlAlchemyIdentityProvisioningRepository:
        return SqlAlchemyIdentityProvisioningRepository(self.factory)


@pytest.fixture
async def graph(bootstrapped_async_engine: AsyncEngine) -> AsyncIterator[_Graph]:
    suffix = uuid.uuid4().hex
    value = _Graph(
        factory=async_sessionmaker(bootstrapped_async_engine, expire_on_commit=False),
        tenant_id=uuid.uuid4().hex,
        account_id=uuid.uuid4().hex,
        provider_tenant_key=f"tenant-{suffix}",
        account_key=f"cli_{suffix[:16]}",
        now=datetime.now(UTC) - timedelta(seconds=2),
    )
    async with value.factory.begin() as session:
        session.add(Tenant(id=value.tenant_id, name="Web sign-in tenant", llm_id="test-llm", embd_id="test-embedding", asr_id="test-asr", img2txt_id="test-image", parser_ids="naive"))
        await session.flush()
        session.add(IdentityProviderTenant(id=uuid.uuid4().hex, tenant_id=value.tenant_id, provider="feishu", provider_tenant_key=value.provider_tenant_key, verified_at=value.now))
        await session.flush()
        session.add(
            IdentityProviderAccount(
                id=value.account_id,
                tenant_id=value.tenant_id,
                provider="feishu",
                provider_tenant_key=value.provider_tenant_key,
                provider_account_key=value.account_key,
                identity_revision=1,
                identity_health_state=IdentityProviderHealthState.HEALTHY.value,
                web_login_enabled=True,
            )
        )
    try:
        yield value
    finally:
        async with value.factory.begin() as session:
            members = tuple(await session.scalars(select(UserTenant.user_id).where(UserTenant.tenant_id == value.tenant_id)))
            user_ids = {*members, *value.users}
            for model in (IdentityBindingEvent, IdentityLinkCode, ExternalIdentityAlias, ExternalIdentity, IdentityTenantPolicy, IdentityProviderAccount, IdentityProviderTenant, UserTenant):
                await session.execute(delete(model).where(model.tenant_id == value.tenant_id))
            if user_ids:
                await session.execute(delete(UserLoginIdentity).where(UserLoginIdentity.user_id.in_(user_ids)))
                await session.execute(delete(UserTenant).where(UserTenant.user_id.in_(user_ids)))
                await session.execute(delete(User).where(User.id.in_(user_ids)))
            await session.execute(delete(Tenant).where(Tenant.id == value.tenant_id))


async def _policy(graph: _Graph, mode: ProvisioningMode) -> None:
    result = await graph.repository.create_policy(ProvisioningPolicyCreate(tenant_id=graph.tenant_id, mode=mode, link_code_ttl_seconds=600, changed_at=graph.now))
    assert result.outcome is ProvisioningPolicyWriteOutcome.CREATED


async def _account(graph: _Graph, *, member: bool, kind: UserAccountKind = UserAccountKind.LOCAL, login_open_id: str | None = None) -> str:
    """A web account, optionally a member and optionally signing in with the login app."""

    user_id = uuid.uuid4().hex
    graph.users.append(user_id)
    local = kind is UserAccountKind.LOCAL
    async with graph.factory.begin() as session:
        session.add(
            User(
                id=user_id,
                nickname="Web account",
                email=f"{user_id}@example.test" if local else None,
                password="not-a-real-hash" if local else None,
                account_kind=kind.value,
                login_channel="password" if local else "feishu",
                is_authenticated=True,
                is_active=True,
                is_anonymous=False,
                status=StatusEnum.VALID.value,
                is_superuser=False,
            )
        )
        await session.flush()
        if member:
            session.add(UserTenant(id=uuid.uuid4().hex, user_id=user_id, tenant_id=graph.tenant_id, role=UserTenantRole.NORMAL.value, invited_by=user_id, status=StatusEnum.VALID.value))
        if login_open_id is not None:
            session.add(UserLoginIdentity(id=uuid.uuid4().hex, user_id=user_id, provider="feishu", issuer=graph.account_key, subject=login_open_id))
    return user_id


async def _pending(graph: _Graph, user_id: str, subject: str) -> str:
    identity_id = uuid.uuid4().hex
    async with graph.factory.begin() as session:
        session.add(
            ExternalIdentity(
                id=identity_id,
                tenant_id=graph.tenant_id,
                user_id=user_id,
                provider="feishu",
                provider_tenant_key=graph.provider_tenant_key,
                subject_type="user_id",
                subject_value=subject,
                state=ExternalIdentityState.PENDING_LINK.value,
                identity_revision=1,
                attributes={},
            )
        )
    return identity_id


def _web(*, name: str = "Web Person", authenticated_user_id: str | None = None) -> WebSignInBinding:
    return WebSignInBinding(display_name=name, avatar_url="https://example.test/avatar.png", union_id="on_web_person", authenticated_user_id=authenticated_user_id)


def _command(graph: _Graph, mode: ProvisioningMode | None, open_id: str, *, web: WebSignInBinding | None, subject: str | None = None) -> VerifiedProvisioningCommand:
    return VerifiedProvisioningCommand(
        context=graph.context,
        asserted_alias=AliasKey(ProviderAliasType.OPEN_ID, open_id),
        action=None if mode is None else _ACTION[mode],
        policy_revision=None if mode is None else 1,
        subject_value=subject or f"directory-{open_id}",
        aliases=(VerifiedProvisioningAlias(ProviderAliasType.OPEN_ID, open_id),),
        verified_at=graph.now + timedelta(seconds=1),
        jit_nickname="Directory User",
        request_digest_key_id="audit-key-v1",
        request_digest=uuid.uuid4().hex * 2,
        web_sign_in=web,
    )


async def _login_identities(graph: _Graph, open_id: str) -> list[UserLoginIdentity]:
    async with graph.factory() as session:
        return list(await session.scalars(select(UserLoginIdentity).where(UserLoginIdentity.issuer == graph.account_key, UserLoginIdentity.subject == open_id)))


async def _events(graph: _Graph) -> list[IdentityBindingEvent]:
    async with graph.factory() as session:
        return list(await session.scalars(select(IdentityBindingEvent).where(IdentityBindingEvent.tenant_id == graph.tenant_id)))


async def _identity_count(graph: _Graph) -> int:
    async with graph.factory() as session:
        return int(await session.scalar(select(func.count()).select_from(ExternalIdentity).where(ExternalIdentity.tenant_id == graph.tenant_id)) or 0)


async def _membership_role(graph: _Graph, user_id: str) -> str | None:
    async with graph.factory() as session:
        return await session.scalar(select(UserTenant.role).where(UserTenant.user_id == user_id, UserTenant.tenant_id == graph.tenant_id))


def _bound_to(result: ProvisioningResult, outcome: ProvisioningOutcome, user_id: str | None = None) -> str:
    assert (result.status, result.outcome) == (ProvisioningStatus.RESOLVED, outcome)
    assert result.identity is not None
    if user_id is not None:
        assert result.identity.user_id == user_id
    return result.identity.user_id


async def _refused(graph: _Graph, command: VerifiedProvisioningCommand, code: IdentityErrorCode) -> None:
    with pytest.raises(ProvisioningRepositoryError) as raised:
        await graph.repository.provision_verified_identity(command)
    assert raised.value.code is code


@pytest.mark.parametrize("web", [True, False], ids=["web", "channel"])
async def test_jit_binds_the_account_that_signs_in_with_the_login_app(graph: _Graph, web: bool) -> None:
    await _policy(graph, ProvisioningMode.JIT)
    owner = await _account(graph, member=False, login_open_id="ou_owner")

    result = await graph.repository.provision_verified_identity(_command(graph, ProvisioningMode.JIT, "ou_owner", web=_web() if web else None))

    _bound_to(result, ProvisioningOutcome.LOGIN_IDENTITY_BOUND, owner)
    assert await _membership_role(graph, owner) == UserTenantRole.NORMAL.value
    (event,) = await _events(graph)
    assert (event.binding_method, event.actor_user_id, event.previous_account_kind, event.result_account_kind) == ("login_identity", None, "local", "hybrid")
    (login,) = await _login_identities(graph, "ou_owner")
    assert login.user_id == owner
    if web:
        assert (login.display_name, login.union_id, login.tenant_key) == ("Web Person", "on_web_person", graph.provider_tenant_key)
        assert login.last_login_at is not None
    else:
        # The bot path proves nothing about the web profile and leaves it alone.
        assert (login.display_name, login.last_login_at) == (None, None)


async def test_jit_web_sign_in_without_an_account_creates_one_with_its_login_identity(graph: _Graph) -> None:
    await _policy(graph, ProvisioningMode.JIT)

    created = _bound_to(await graph.repository.provision_verified_identity(_command(graph, ProvisioningMode.JIT, "ou_new", web=_web())), ProvisioningOutcome.JIT_CREATED)

    (login,) = await _login_identities(graph, "ou_new")
    assert (login.user_id, login.display_name, login.avatar_url) == (created, "Web Person", "https://example.test/avatar.png")
    async with graph.factory() as session:
        user = await session.get(User, created)
        assert user is not None and user.account_kind == UserAccountKind.EXTERNAL.value


async def test_link_only_binds_a_member_by_its_login_identity(graph: _Graph) -> None:
    await _policy(graph, ProvisioningMode.LINK_ONLY)
    owner = await _account(graph, member=True, kind=UserAccountKind.EXTERNAL, login_open_id="ou_member")

    _bound_to(await graph.repository.provision_verified_identity(_command(graph, ProvisioningMode.LINK_ONLY, "ou_member", web=_web())), ProvisioningOutcome.LOGIN_IDENTITY_BOUND, owner)

    (event,) = await _events(graph)
    assert (event.binding_method, event.previous_account_kind, event.result_account_kind, event.link_code_id) == ("login_identity", "external", "external", None)


@pytest.mark.parametrize("mode", [ProvisioningMode.LINK_ONLY, ProvisioningMode.PREPROVISIONED])
async def test_only_jit_adds_a_membership(graph: _Graph, mode: ProvisioningMode) -> None:
    await _policy(graph, mode)
    owner = await _account(graph, member=False, login_open_id="ou_outsider")
    command = _command(graph, mode, "ou_outsider", web=_web())

    if mode is ProvisioningMode.PREPROVISIONED:
        # Preprovisioned needs an identity an admin created; a login identity is not one.
        result = await graph.repository.provision_verified_identity(command)
        assert (result.status, result.error_code) == (ProvisioningStatus.REJECTED, IdentityErrorCode.NOT_FOUND)
    else:
        await _refused(graph, command, IdentityErrorCode.MEMBERSHIP_REQUIRED)

    assert await _membership_role(graph, owner) is None
    assert await _identity_count(graph) == 0
    assert await _events(graph) == []
    (login,) = await _login_identities(graph, "ou_outsider")
    assert login.display_name is None


async def test_link_only_without_any_account_requires_a_link(graph: _Graph) -> None:
    await _policy(graph, ProvisioningMode.LINK_ONLY)

    await _refused(graph, _command(graph, ProvisioningMode.LINK_ONLY, "ou_stranger", web=_web()), IdentityErrorCode.LINK_REQUIRED)

    assert await _identity_count(graph) == 0
    assert await _login_identities(graph, "ou_stranger") == []


@pytest.mark.parametrize("mode", [ProvisioningMode.LINK_ONLY, ProvisioningMode.JIT])
async def test_web_link_binds_the_signed_in_account_and_records_it_as_actor(graph: _Graph, mode: ProvisioningMode) -> None:
    await _policy(graph, mode)
    member = mode is ProvisioningMode.LINK_ONLY
    user_id = await _account(graph, member=member)

    _bound_to(
        await graph.repository.provision_verified_identity(_command(graph, mode, "ou_linking", web=_web(authenticated_user_id=user_id))),
        ProvisioningOutcome.LOGIN_IDENTITY_BOUND,
        user_id,
    )

    (event,) = await _events(graph)
    assert (event.binding_method, event.actor_user_id, event.target_user_id) == ("login_identity", user_id, user_id)
    assert await _membership_role(graph, user_id) == UserTenantRole.NORMAL.value
    (login,) = await _login_identities(graph, "ou_linking")
    assert login.user_id == user_id


async def test_web_link_cannot_take_a_login_identity_of_another_account(graph: _Graph) -> None:
    await _policy(graph, ProvisioningMode.JIT)
    owner = await _account(graph, member=True, login_open_id="ou_taken")
    other = await _account(graph, member=True)

    await _refused(graph, _command(graph, ProvisioningMode.JIT, "ou_taken", web=_web(authenticated_user_id=other)), IdentityErrorCode.LINK_CONFLICT)

    assert await _identity_count(graph) == 0
    (login,) = await _login_identities(graph, "ou_taken")
    assert login.user_id == owner


async def test_preprovisioned_identity_must_agree_with_the_login_identity(graph: _Graph) -> None:
    await _policy(graph, ProvisioningMode.PREPROVISIONED)
    planned = await _account(graph, member=True)
    await _pending(graph, planned, "directory-planned")
    elsewhere = await _account(graph, member=True, login_open_id="ou_planned")

    refused = await graph.repository.provision_verified_identity(_command(graph, ProvisioningMode.PREPROVISIONED, "ou_planned", web=_web(), subject="directory-planned"))
    assert (refused.status, refused.error_code) == (ProvisioningStatus.REJECTED, IdentityErrorCode.LINK_CONFLICT)
    assert await _events(graph) == []

    async with graph.factory.begin() as session:
        await session.execute(delete(UserLoginIdentity).where(UserLoginIdentity.user_id == elsewhere))
        session.add(UserLoginIdentity(id=uuid.uuid4().hex, user_id=planned, provider="feishu", issuer=graph.account_key, subject="ou_planned"))
    _bound_to(
        await graph.repository.provision_verified_identity(_command(graph, ProvisioningMode.PREPROVISIONED, "ou_planned", web=_web(), subject="directory-planned")),
        ProvisioningOutcome.PREPROVISIONED_BOUND,
        planned,
    )
    (login,) = await _login_identities(graph, "ou_planned")
    assert (login.user_id, login.display_name) == (planned, "Web Person")


async def test_link_only_pending_identity_binds_by_login_identity_without_a_code(graph: _Graph) -> None:
    await _policy(graph, ProvisioningMode.LINK_ONLY)
    planned = await _account(graph, member=True, login_open_id="ou_pending")
    identity_id = await _pending(graph, planned, "directory-pending")

    result = await graph.repository.provision_verified_identity(_command(graph, ProvisioningMode.LINK_ONLY, "ou_pending", web=_web(), subject="directory-pending"))

    _bound_to(result, ProvisioningOutcome.LOGIN_IDENTITY_BOUND, planned)
    assert result.identity is not None and result.identity.id == identity_id
    (event,) = await _events(graph)
    assert event.binding_method == "login_identity"


async def test_active_binding_keeps_the_bot_but_refuses_a_web_sign_in_of_another_account(graph: _Graph) -> None:
    await _policy(graph, ProvisioningMode.JIT)
    bound = _bound_to(await graph.repository.provision_verified_identity(_command(graph, ProvisioningMode.JIT, "ou_split", web=None)), ProvisioningOutcome.JIT_CREATED)
    other = await _account(graph, member=True, login_open_id="ou_split")

    _bound_to(await graph.repository.provision_verified_identity(_command(graph, None, "ou_split", web=None)), ProvisioningOutcome.ALREADY_BOUND, bound)
    refused = await graph.repository.provision_verified_identity(_command(graph, None, "ou_split", web=_web()))

    assert (refused.status, refused.error_code) == (ProvisioningStatus.REJECTED, IdentityErrorCode.LINK_CONFLICT)
    (login,) = await _login_identities(graph, "ou_split")
    assert (login.user_id, login.display_name) == (other, None)


async def test_signing_in_again_refreshes_the_one_login_identity(graph: _Graph) -> None:
    await _policy(graph, ProvisioningMode.JIT)
    created = _bound_to(await graph.repository.provision_verified_identity(_command(graph, ProvisioningMode.JIT, "ou_again", web=_web())), ProvisioningOutcome.JIT_CREATED)
    (first,) = await _login_identities(graph, "ou_again")

    _bound_to(await graph.repository.provision_verified_identity(_command(graph, None, "ou_again", web=_web(name="Renamed Person"))), ProvisioningOutcome.ALREADY_BOUND, created)

    (again,) = await _login_identities(graph, "ou_again")
    assert (again.id, again.display_name) == (first.id, "Renamed Person")
    assert first.last_login_at is not None and again.last_login_at is not None and again.last_login_at >= first.last_login_at


async def test_an_account_keeps_one_identity_per_login_app(graph: _Graph) -> None:
    await _policy(graph, ProvisioningMode.JIT)
    user_id = await _account(graph, member=True, login_open_id="ou_first")

    await _refused(graph, _command(graph, ProvisioningMode.JIT, "ou_second", web=_web(authenticated_user_id=user_id)), IdentityErrorCode.LINK_CONFLICT)

    # The whole binding rolled back with the refused login identity.
    assert await _identity_count(graph) == 0
    assert await _events(graph) == []
    assert await _login_identities(graph, "ou_second") == []


async def test_a_link_code_never_rides_on_a_web_sign_in(graph: _Graph) -> None:
    await _policy(graph, ProvisioningMode.LINK_ONLY)
    command = replace(_command(graph, ProvisioningMode.LINK_ONLY, "ou_code", web=None), link_code_key_id="link-key-v1", link_code_digest="c" * 64)

    # The same command is well formed for the bot; a web sign-in never carries a code.
    await _refused(graph, replace(command, web_sign_in=_web()), IdentityErrorCode.ASSERTION_INVALID)


# ------------------------------------------------------- the composition over I3, I4 and I6


class _Directory:
    """A Feishu directory that answers every lookup the same way and counts them."""

    def __init__(self, graph: _Graph, status: ProviderIdentityStatus = ProviderIdentityStatus.RESOLVED) -> None:
        self.graph = graph
        self.status = status
        self.calls = 0

    async def resolve(self, context: ProviderContext, assertion: ExternalIdentityAssertion) -> ProviderIdentityResult:
        self.calls += 1
        (identifier,) = assertion.identifiers
        assert (context.provider_account_key, assertion.provider_tenant_key) == (self.graph.account_key, self.graph.provider_tenant_key)
        if self.status is not ProviderIdentityStatus.RESOLVED:
            return ProviderIdentityResult(status=self.status, error_code=ProviderErrorCode.INACTIVE)
        return ProviderIdentityResult(
            status=ProviderIdentityStatus.RESOLVED,
            identity=ProviderIdentity(
                provider="feishu",
                provider_tenant_key=self.graph.provider_tenant_key,
                provider_account_id=self.graph.account_id,
                provider_user_id=f"directory-{identifier.value}",
                verified_at=datetime.now(UTC) - timedelta(seconds=1),
                open_id=identifier.value,
                display_name="Directory User",
                provider_status=ProviderDirectoryStatus.ACTIVE,
            ),
        )

    async def refresh(self, context: ProviderContext, provider_user_id: str) -> ProviderIdentityResult:
        raise AssertionError("web sign-in resolves the asserted open_id")


def _web_login(graph: _Graph, directory: _Directory, *, keyring: bool = True) -> EnterpriseWebLogin:
    repository = SqlAlchemyIdentityProvisioningRepository(graph.factory)

    def provisioning() -> IdentityProvisioningService:
        if not keyring:
            raise RuntimeError("identity HMAC keyring is not configured")
        return IdentityProvisioningService(repository, repository, HmacLinkCodeCodec(keys={"test-key-v1": b"k" * 32}, active_key_id="test-key-v1"))

    return EnterpriseWebLogin(
        session_factory=graph.factory,
        identity_reader=SqlAlchemyChannelIdentityReader(graph.factory),
        provider_registry=IdentityProviderRegistry({"feishu": lambda: directory}),
        provisioning_service_factory=provisioning,
    )


def _proof(graph: _Graph, open_id: str, **changes: str) -> FeishuSignInProof:
    proof = FeishuSignInProof(provider="feishu", app_id=graph.account_key, open_id=open_id, tenant_key=graph.provider_tenant_key, union_id="on_web_person", display_name="Web Person")
    return replace(proof, **changes)


async def test_only_an_enabled_healthy_connection_of_the_login_app_routes(graph: _Graph) -> None:
    await _policy(graph, ProvisioningMode.JIT)
    directory = _Directory(graph)
    login = _web_login(graph, directory)

    for proof in (_proof(graph, "ou_x", app_id="cli_other_app"), _proof(graph, "ou_x", tenant_key="tenant-other"), _proof(graph, "ou_x", provider="lark")):
        assert (await login.sign_in(proof)).status is EnterpriseStatus.NOT_ROUTED
    async with graph.factory.begin() as session:
        account = await session.get(IdentityProviderAccount, graph.account_id)
        assert account is not None
        account.web_login_enabled = False
    assert (await login.sign_in(_proof(graph, "ou_x"))).status is EnterpriseStatus.NOT_ROUTED

    async with graph.factory.begin() as session:
        account = await session.get(IdentityProviderAccount, graph.account_id)
        assert account is not None
        account.web_login_enabled = True
        account.identity_health_state = IdentityProviderHealthState.DEGRADED.value
    # An unhealthy connection fails closed instead of falling back to the basic tier.
    assert (await login.sign_in(_proof(graph, "ou_x"))).status is EnterpriseStatus.CONNECTION_UNAVAILABLE
    assert directory.calls == 0 and await _identity_count(graph) == 0


async def test_jit_sign_in_creates_then_reverifies_against_the_directory_every_time(graph: _Graph) -> None:
    await _policy(graph, ProvisioningMode.JIT)
    directory = _Directory(graph)
    login = _web_login(graph, directory)

    first = await login.sign_in(_proof(graph, "ou_jit"))
    again = await login.sign_in(_proof(graph, "ou_jit", display_name="Renamed Person"))

    assert (first.status, first.account_created) == (EnterpriseStatus.SIGNED_IN, True)
    assert (again.status, again.account_created, again.user_id) == (EnterpriseStatus.SIGNED_IN, False, first.user_id)
    assert directory.calls == 2
    (identity,) = await _login_identities(graph, "ou_jit")
    assert (identity.user_id, identity.display_name) == (first.user_id, "Renamed Person")


async def test_a_web_link_binds_the_signed_in_account(graph: _Graph) -> None:
    await _policy(graph, ProvisioningMode.LINK_ONLY)
    user_id = await _account(graph, member=True)
    login = _web_login(graph, _Directory(graph))

    assert (await login.sign_in(_proof(graph, "ou_link"))).status is EnterpriseStatus.LINK_REQUIRED
    linked = await login.sign_in(_proof(graph, "ou_link"), authenticated_user_id=user_id)

    assert (linked.status, linked.user_id, linked.account_created) == (EnterpriseStatus.SIGNED_IN, user_id, False)
    (event,) = await _events(graph)
    assert (event.binding_method, event.actor_user_id) == ("login_identity", user_id)


@pytest.mark.parametrize(
    ("mode", "member", "status"),
    [
        (ProvisioningMode.LINK_ONLY, False, EnterpriseStatus.NOT_A_MEMBER),
        (ProvisioningMode.PREPROVISIONED, True, EnterpriseStatus.NOT_PROVISIONED),
    ],
)
async def test_policy_refusals_reach_the_sign_in_page(graph: _Graph, mode: ProvisioningMode, member: bool, status: EnterpriseStatus) -> None:
    await _policy(graph, mode)
    await _account(graph, member=member, login_open_id="ou_policy")

    assert (await _web_login(graph, _Directory(graph)).sign_in(_proof(graph, "ou_policy"))).status is status
    assert await _identity_count(graph) == 0


async def test_someone_who_left_the_directory_cannot_sign_in_even_when_bound(graph: _Graph) -> None:
    await _policy(graph, ProvisioningMode.JIT)
    directory = _Directory(graph)
    login = _web_login(graph, directory)
    assert (await login.sign_in(_proof(graph, "ou_leaver"))).status is EnterpriseStatus.SIGNED_IN

    directory.status = ProviderIdentityStatus.INACTIVE
    assert (await login.sign_in(_proof(graph, "ou_leaver"))).status is EnterpriseStatus.DIRECTORY_INACTIVE
    assert (await login.sign_in(_proof(graph, "ou_never_bound"))).status is EnterpriseStatus.DIRECTORY_INACTIVE
    assert await _identity_count(graph) == 1


async def test_a_connection_without_its_keyring_fails_closed_before_asking_the_directory(graph: _Graph) -> None:
    await _policy(graph, ProvisioningMode.JIT)
    directory = _Directory(graph)

    assert (await _web_login(graph, directory, keyring=False).sign_in(_proof(graph, "ou_keyless"))).status is EnterpriseStatus.CONNECTION_UNAVAILABLE
    assert directory.calls == 0 and await _identity_count(graph) == 0


async def test_a_connection_without_a_policy_fails_closed(graph: _Graph) -> None:
    directory = _Directory(graph)

    assert (await _web_login(graph, directory).sign_in(_proof(graph, "ou_no_policy"))).status is EnterpriseStatus.CONNECTION_UNAVAILABLE
    assert await _identity_count(graph) == 0


# ------------------------------------------------------------------ migration c7e9b1d3f5a7

_WEB_LOGIN_REVISION = "c7e9b1d3f5a7"
_PARENT_REVISION = "b4d6f8a0c2e4"


def _migration_config(alembic_cfg: Config, connection: sa.Connection) -> Config:
    script_location = alembic_cfg.get_main_option("script_location")
    assert script_location is not None
    cfg = Config(alembic_cfg.config_file_name)
    cfg.set_main_option("script_location", script_location)
    cfg.attributes["connection"] = connection
    return cfg


def _seed_connection(connection: sa.Connection, *, web_login_enabled: bool) -> dict[str, Any]:
    """One organisation with a connection, an external account and its active identity."""

    suffix = uuid.uuid4().hex[:12]
    ids: dict[str, Any] = {
        "tenant": f"t-{suffix}",
        "user": f"u-{suffix}",
        "other": f"o-{suffix}",
        "account": f"a-{suffix}",
        "tenant_key": f"tenant-key-{suffix}",
        "app": f"cli_{suffix}",
        "identity": f"i-{suffix}",
        "now": datetime(2026, 12, 7, tzinfo=UTC),
    }
    connection.execute(sa.insert(Tenant).values(id=ids["tenant"], name="Migration tenant", llm_id="test-llm", embd_id="test-embedding", asr_id="test-asr", img2txt_id="test-image", parser_ids="naive"))
    connection.execute(
        sa.insert(User),
        [
            {
                "id": user,
                "nickname": "Migration user",
                "email": None,
                "password": None,
                "account_kind": UserAccountKind.EXTERNAL.value,
                "is_authenticated": True,
                "is_active": True,
                "is_anonymous": False,
            }
            for user in (ids["user"], ids["other"])
        ],
    )
    connection.execute(sa.insert(IdentityProviderTenant).values(id=f"p-{suffix}", tenant_id=ids["tenant"], provider="feishu", provider_tenant_key=ids["tenant_key"], verified_at=ids["now"]))
    connection.execute(
        sa.insert(IdentityProviderAccount).values(
            id=ids["account"],
            tenant_id=ids["tenant"],
            provider="feishu",
            provider_tenant_key=ids["tenant_key"],
            provider_account_key=ids["app"],
            identity_revision=1,
            identity_health_state="healthy",
            **({"web_login_enabled": True} if web_login_enabled else {}),
        )
    )
    connection.execute(
        sa.insert(ExternalIdentity).values(
            id=ids["identity"],
            tenant_id=ids["tenant"],
            user_id=ids["user"],
            provider="feishu",
            provider_tenant_key=ids["tenant_key"],
            subject_type="user_id",
            subject_value=f"subject-{suffix}",
            state="active",
            verified_at=ids["now"],
        )
    )
    return ids


def _login_identity_event(ids: dict[str, Any], **changes: Any) -> sa.Insert:
    values = {
        "id": uuid.uuid4().hex,
        "tenant_id": ids["tenant"],
        "provider": "feishu",
        "provider_tenant_key": ids["tenant_key"],
        "provider_account_key": ids["app"],
        "external_identity_id": ids["identity"],
        "target_user_id": ids["user"],
        "actor_user_id": None,
        "link_code_id": None,
        "binding_method": "login_identity",
        "previous_account_kind": "external",
        "result_account_kind": "external",
        "policy_revision": 1,
        "provider_verified_at": ids["now"],
        "occurred_at": ids["now"],
        "request_digest_key_id": "event-hmac-v1",
        "request_digest": uuid.uuid4().hex * 2,
    } | changes
    return sa.insert(IdentityBindingEvent).values(**values)


def _refused_by_database(connection: sa.Connection, statement: sa.Executable) -> None:
    with pytest.raises(IntegrityError), connection.begin_nested():
        connection.execute(statement)


def _accepted_by_database(connection: sa.Connection, statement: sa.Executable) -> None:
    savepoint = connection.begin_nested()
    connection.execute(statement)
    savepoint.rollback()


def _version(connection: sa.Connection) -> str:
    return connection.execute(sa.text("SELECT version_num FROM usr_ai.alembic_version")).scalar_one()


def test_login_identity_events_are_constrained_and_the_migration_round_trips(tmp_path: Path, alembic_cfg: Config) -> None:
    with scratch_database(tmp_path) as engine, engine.connect() as connection:
        transaction = connection.begin()
        try:
            cfg = _migration_config(alembic_cfg, connection)
            command.stamp(cfg, _WEB_LOGIN_REVISION)
            ids = _seed_connection(connection, web_login_enabled=False)
            # The signed-in web user may be the actor, nobody else; never a code, always a prior account.
            _refused_by_database(connection, _login_identity_event(ids, actor_user_id=ids["other"]))
            _refused_by_database(connection, _login_identity_event(ids, previous_account_kind=None, result_account_kind="external"))
            _refused_by_database(connection, _login_identity_event(ids, previous_account_kind="local", result_account_kind="local"))

            command.downgrade(cfg, _PARENT_REVISION)
            assert "web_login_enabled" not in {column["name"] for column in sa.inspect(connection).get_columns(IdentityProviderAccount.__tablename__, schema="usr_ai")}
            _refused_by_database(connection, _login_identity_event(ids))

            command.upgrade(cfg, _WEB_LOGIN_REVISION)
            assert _version(connection) == _WEB_LOGIN_REVISION
            assert connection.scalar(sa.select(IdentityProviderAccount.web_login_enabled).where(IdentityProviderAccount.id == ids["account"])) is False
            # An identity has one binding event, so each accepted shape is undone before the next.
            _accepted_by_database(connection, _login_identity_event(ids))
            _accepted_by_database(connection, _login_identity_event(ids, actor_user_id=ids["user"]))
        finally:
            transaction.rollback()


@pytest.mark.parametrize("state", ["enabled_connection", "login_identity_binding"])
def test_downgrade_refuses_while_web_sign_in_depends_on_it(tmp_path: Path, alembic_cfg: Config, state: str) -> None:
    with scratch_database(tmp_path) as engine, engine.connect() as connection:
        transaction = connection.begin()
        try:
            cfg = _migration_config(alembic_cfg, connection)
            command.stamp(cfg, _WEB_LOGIN_REVISION)
            ids = _seed_connection(connection, web_login_enabled=state == "enabled_connection")
            if state == "login_identity_binding":
                connection.execute(_login_identity_event(ids))

            with pytest.raises(RuntimeError, match="refusing to downgrade"):
                command.downgrade(cfg, _PARENT_REVISION)
            assert _version(connection) == _WEB_LOGIN_REVISION
        finally:
            transaction.rollback()
