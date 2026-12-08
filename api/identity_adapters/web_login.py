"""Feishu web sign-in through an enterprise connection (EIM-ADR-29 point 5).

When the organisation of the person who just signed in with Feishu has an
enterprise connection that is used for web sign-in, and that connection is an
installation of the login app itself, the sign-in goes only through EIM:

1. I3 reads the binding for the app-scoped ``open_id``;
2. I4 checks the person in the directory with the connection's credentials;
3. I6 binds (or re-verifies) in one transaction, keeping the basic tier's
   login identity with the bound account;
4. a fresh I3 read is promoted to a Principal, whose user is signed in.

The connection's app must be the login app: ``open_id`` is only meaningful
inside the app that issued it. Every refusal fails closed; the basic tier is
used only when no connection of the organisation is used for web sign-in.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import and_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.db import IdentityProviderHealthState
from api.db.db_models import IdentityProviderAccount, IdentityProviderTenant, Tenant
from api.identity.contracts import (
    AliasKey,
    IdentityErrorCode,
    IdentityResolutionRequest,
    IdentityResolutionResult,
    IdentityResolutionStatus,
    ProviderAliasType,
    ProviderContext,
)
from api.identity.principal import (
    AuthenticationContext,
    AuthenticationSource,
    IdentityAssurance,
    PrincipalBuildError,
    VerifiedProviderIdentity,
    build_principal_from_resolved_identity,
)
from api.identity.providers.contracts import (
    ExternalIdentityAssertion,
    ExternalIdentityIdentifier,
    ProviderErrorCode,
    ProviderIdentifierKind,
    ProviderIdentity,
    ProviderIdentityResult,
    ProviderIdentityStatus,
)
from api.identity.provisioning import HmacLinkCodeCodec, IdentityProvisioningService
from api.identity.provisioning_contracts import (
    ProvisionIdentityRequest,
    ProvisioningOutcome,
    ProvisioningResult,
    ProvisioningStatus,
    ReverifyResolvedIdentityRequest,
    WebSignInBinding,
)
from api.identity.provisioning_repository import SqlAlchemyIdentityProvisioningRepository
from api.identity_adapters.channel_runtime import (
    ChannelIdentityReader,
    IdentityProviderRegistry,
    SqlAlchemyChannelIdentityReader,
)
from api.identity_adapters.provider_runtime import get_identity_provider_registry
from api.web_login.enterprise import EnterpriseSignIn, EnterpriseStatus, FeishuSignInProof
from common.app_config import get_app_config
from common.constants import StatusEnum

logger = logging.getLogger(__name__)

_PROVIDER = "feishu"


class _Refused(Exception):
    def __init__(self, status: EnterpriseStatus, stage: str, code: str) -> None:
        super().__init__(status.value)
        self.status = status
        self.stage = stage
        self.code = code


class EnterpriseWebLogin:
    """Compose I3, I4, I6 and the Principal builder for one web sign-in."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        identity_reader: ChannelIdentityReader,
        provider_registry: IdentityProviderRegistry,
        provisioning_service_factory: Callable[[], IdentityProvisioningService],
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._session_factory = session_factory
        self._identity_reader = identity_reader
        self._provider_registry = provider_registry
        self._provisioning_service_factory = provisioning_service_factory
        self._now = now

    async def sign_in(
        self,
        proof: FeishuSignInProof,
        *,
        authenticated_user_id: str | None = None,
    ) -> EnterpriseSignIn:
        if proof.provider != _PROVIDER or not proof.tenant_key:
            return EnterpriseSignIn(EnterpriseStatus.NOT_ROUTED)
        try:
            context = await self._connection(proof)
            if context is None:
                return EnterpriseSignIn(EnterpriseStatus.NOT_ROUTED)
            return await self._sign_in(context, proof, authenticated_user_id)
        except _Refused as refused:
            logger.info("web_login_event=enterprise_refused stage=%s code=%s", refused.stage, refused.code)
            return EnterpriseSignIn(refused.status)

    async def _connection(self, proof: FeishuSignInProof) -> ProviderContext | None:
        """The organisation's connection used for web sign-in with this app, if any."""

        try:
            async with self._session_factory() as session:
                accounts = (
                    await session.scalars(
                        select(IdentityProviderAccount)
                        .join(
                            IdentityProviderTenant,
                            and_(
                                IdentityProviderTenant.tenant_id == IdentityProviderAccount.tenant_id,
                                IdentityProviderTenant.provider == IdentityProviderAccount.provider,
                                IdentityProviderTenant.provider_tenant_key == IdentityProviderAccount.provider_tenant_key,
                            ),
                        )
                        .join(Tenant, and_(Tenant.id == IdentityProviderAccount.tenant_id, Tenant.status == StatusEnum.VALID.value))
                        .where(
                            IdentityProviderAccount.provider == _PROVIDER,
                            IdentityProviderAccount.provider_tenant_key == proof.tenant_key,
                            IdentityProviderAccount.provider_account_key == proof.app_id,
                            IdentityProviderAccount.web_login_enabled.is_(True),
                        )
                        .limit(2)
                    )
                ).all()
        except SQLAlchemyError:
            raise _Refused(EnterpriseStatus.UNAVAILABLE, "route", IdentityErrorCode.REPOSITORY_UNAVAILABLE.value) from None
        if not accounts:
            return None
        if len(accounts) != 1:
            raise _Refused(EnterpriseStatus.CONNECTION_UNAVAILABLE, "route", IdentityErrorCode.OWNERSHIP_CONFLICT.value)
        account = accounts[0]
        if account.identity_health_state != IdentityProviderHealthState.HEALTHY.value:
            raise _Refused(EnterpriseStatus.CONNECTION_UNAVAILABLE, "route", f"health_{account.identity_health_state}")
        return ProviderContext(
            tenant_id=account.tenant_id,
            provider=account.provider,
            provider_tenant_key=account.provider_tenant_key,
            provider_account_id=account.id,
            provider_account_key=account.provider_account_key,
            provider_account_revision=account.identity_revision,
            provider_account_last_scope_change_at=account.last_scope_change_at,
        )

    async def _sign_in(
        self,
        context: ProviderContext,
        proof: FeishuSignInProof,
        authenticated_user_id: str | None,
    ) -> EnterpriseSignIn:
        request = IdentityResolutionRequest(
            context=context,
            alias=AliasKey(alias_type=ProviderAliasType.OPEN_ID, alias_value=proof.open_id),
        )
        initial = await self._identity_reader.resolve(request)
        _require_plan(initial)
        try:
            provisioning = self._provisioning_service_factory()
        except Exception:
            # The identity HMAC keyring is part of the connection's setup.
            raise _Refused(EnterpriseStatus.CONNECTION_UNAVAILABLE, "provisioning", "keyring_unavailable") from None
        provider = self._provider_registry.get(_PROVIDER)
        if provider is None:
            raise _Refused(EnterpriseStatus.CONNECTION_UNAVAILABLE, "directory", IdentityErrorCode.PROVIDER_MISMATCH.value)

        # The directory is asked on every sign-in: someone who left or was
        # frozen cannot sign in, whatever the binding says.
        assertion = ExternalIdentityAssertion(
            provider=_PROVIDER,
            provider_tenant_key=context.provider_tenant_key,
            identifiers=(ExternalIdentityIdentifier(kind=ProviderIdentifierKind.OPEN_ID, value=proof.open_id),),
        )
        provider_result = await provider.resolve(context, assertion)
        directory_identity = _require_directory_proof(provider_result)

        web = WebSignInBinding(
            display_name=proof.display_name,
            avatar_url=proof.avatar_url,
            union_id=proof.union_id,
            authenticated_user_id=authenticated_user_id,
        )
        written: ProvisioningResult
        if initial.status is IdentityResolutionStatus.RESOLVED:
            written = await provisioning.reverify_resolved_identity(
                ReverifyResolvedIdentityRequest(resolution_request=request, resolution=initial, provider_result=provider_result, web_sign_in=web),
            )
        else:
            written = await provisioning.provision_verified_identity(
                ProvisionIdentityRequest(resolution_request=request, resolution=initial, provider_result=provider_result, web_sign_in=web),
            )
        if written.status is not ProvisioningStatus.RESOLVED or written.identity is None:
            code = written.error_code or IdentityErrorCode.REPOSITORY_UNAVAILABLE
            raise _Refused(_provisioning_status(code), "provisioning", code.value)

        # Only the committed, authoritative I3 snapshot becomes a Principal.
        final = await self._identity_reader.resolve(request)
        identity = final.identity
        if (
            final.status is not IdentityResolutionStatus.RESOLVED
            or identity is None
            or identity.verified_at is None
            or identity.user_id != written.identity.user_id
            or identity.subject_value != directory_identity.provider_user_id
        ):
            raise _Refused(EnterpriseStatus.UNAVAILABLE, "final", (final.error_code or IdentityErrorCode.INACTIVE).value)
        validated_at = self._now()
        try:
            principal = build_principal_from_resolved_identity(
                result=final,
                authentication=AuthenticationContext(
                    source=AuthenticationSource.ENTERPRISE_IDENTITY,
                    assurance=IdentityAssurance.DIRECTORY_VERIFIED,
                    validated_at=validated_at,
                    assurance_verified_at=identity.verified_at,
                    provider=identity.provider,
                    external_identity_id=identity.id,
                ),
                provider_identity=VerifiedProviderIdentity(
                    platform_user_id=identity.user_id,
                    tenant_id=identity.tenant_id,
                    provider=identity.provider,
                    provider_tenant=identity.provider_tenant_key,
                    provider_account_id=context.provider_account_id,
                    subject_type=identity.subject_type,
                    subject=identity.subject_value,
                    verified_at=identity.verified_at,
                ),
            )
        except (PrincipalBuildError, ValueError):
            raise _Refused(EnterpriseStatus.UNAVAILABLE, "principal", IdentityErrorCode.ASSERTION_INVALID.value) from None
        return EnterpriseSignIn(
            EnterpriseStatus.SIGNED_IN,
            user_id=principal.platform_user_id,
            account_created=written.outcome is ProvisioningOutcome.JIT_CREATED,
        )


def _require_plan(result: IdentityResolutionResult) -> None:
    """Proceed for a binding, an alias miss with a plan, or a stale alias; refuse the rest."""

    if result.status is IdentityResolutionStatus.RESOLVED and result.identity is not None and result.membership is not None:
        return
    if result.provider_verification_required and result.status in {IdentityResolutionStatus.MISSING, IdentityResolutionStatus.INACTIVE}:
        return
    code = result.error_code or IdentityErrorCode.INACTIVE
    if code is IdentityErrorCode.LINK_CONFLICT:
        status = EnterpriseStatus.IDENTITY_CONFLICT
    elif code is IdentityErrorCode.INACTIVE:
        status = EnterpriseStatus.ACCOUNT_DISABLED
    elif code is IdentityErrorCode.REPOSITORY_UNAVAILABLE:
        status = EnterpriseStatus.UNAVAILABLE
    else:
        status = EnterpriseStatus.CONNECTION_UNAVAILABLE
    raise _Refused(status, "binding", code.value)


def _require_directory_proof(result: ProviderIdentityResult) -> ProviderIdentity:
    if result.status is ProviderIdentityStatus.RESOLVED and result.identity is not None and result.error_code is None:
        return result.identity
    code = result.error_code
    if result.status in {ProviderIdentityStatus.NOT_IN_SCOPE, ProviderIdentityStatus.NOT_FOUND}:
        status = EnterpriseStatus.NOT_IN_APP_SCOPE
    elif result.status is ProviderIdentityStatus.INACTIVE:
        status = EnterpriseStatus.DIRECTORY_INACTIVE
    elif result.status is ProviderIdentityStatus.CONFLICT:
        status = EnterpriseStatus.IDENTITY_CONFLICT
    elif result.status is ProviderIdentityStatus.UNAVAILABLE and code is not ProviderErrorCode.CREDENTIAL_UNAVAILABLE:
        status = EnterpriseStatus.UNAVAILABLE
    else:
        status = EnterpriseStatus.CONNECTION_UNAVAILABLE
    raise _Refused(status, "directory", code.value if code is not None else result.status.value)


_PROVISIONING_STATUS: dict[IdentityErrorCode, EnterpriseStatus] = {
    IdentityErrorCode.LINK_REQUIRED: EnterpriseStatus.LINK_REQUIRED,
    IdentityErrorCode.NOT_FOUND: EnterpriseStatus.NOT_PROVISIONED,
    IdentityErrorCode.MEMBERSHIP_REQUIRED: EnterpriseStatus.NOT_A_MEMBER,
    IdentityErrorCode.LINK_CONFLICT: EnterpriseStatus.IDENTITY_CONFLICT,
    IdentityErrorCode.OWNERSHIP_CONFLICT: EnterpriseStatus.IDENTITY_CONFLICT,
    IdentityErrorCode.INACTIVE: EnterpriseStatus.ACCOUNT_DISABLED,
    IdentityErrorCode.REPOSITORY_UNAVAILABLE: EnterpriseStatus.UNAVAILABLE,
    IdentityErrorCode.REVISION_CONFLICT: EnterpriseStatus.UNAVAILABLE,
}


def _provisioning_status(code: IdentityErrorCode) -> EnterpriseStatus:
    return _PROVISIONING_STATUS.get(code, EnterpriseStatus.CONNECTION_UNAVAILABLE)


def _provisioning_service(session_factory: async_sessionmaker[AsyncSession]) -> IdentityProvisioningService:
    repository = SqlAlchemyIdentityProvisioningRepository(session_factory)
    config = get_app_config().identity.provisioning
    codec = HmacLinkCodeCodec(keys=config.require_hmac_keyring(), active_key_id=config.active_key_id)
    return IdentityProvisioningService(repository, repository, codec)


class LazyEnterpriseWebLogin:
    """Build the composition on first use, so routes stay importable without a database."""

    def __init__(self) -> None:
        self._built: EnterpriseWebLogin | None = None

    async def sign_in(
        self,
        proof: FeishuSignInProof,
        *,
        authenticated_user_id: str | None = None,
    ) -> EnterpriseSignIn:
        if self._built is None:
            from api.db import db_models

            session_factory = db_models.async_session_factory
            if session_factory is None:
                return EnterpriseSignIn(EnterpriseStatus.UNAVAILABLE)
            self._built = EnterpriseWebLogin(
                session_factory=session_factory,
                identity_reader=SqlAlchemyChannelIdentityReader(session_factory),
                provider_registry=get_identity_provider_registry(session_factory),
                provisioning_service_factory=lambda: _provisioning_service(session_factory),
            )
        return await self._built.sign_in(proof, authenticated_user_id=authenticated_user_id)


__all__ = ["EnterpriseWebLogin", "LazyEnterpriseWebLogin"]
