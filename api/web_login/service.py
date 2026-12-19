"""Account resolution for the basic Feishu web sign-in (EIM-ADR-29).

An account is recognised only by ``(provider, issuer, subject)`` = (``feishu``
or ``lark``, App ID, open_id). Email is never read, matched or merged. An
unknown account gets a short-lived ticket: the same browser can then register
(subject to the registration mode) or prove it owns an existing password
account. Nothing here commits half a registration: a user, its personal
tenant and its login identity land in one transaction.
"""

from __future__ import annotations

import ipaddress
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.constants import NICKNAME_MAX_LENGTH
from api.db import UserAccountKind
from api.db.db_models import ExternalIdentity, IdentityProviderAccount, LoginRegistrationRequest, User, UserLoginIdentity
from api.utils.nickname_validation import normalize_nickname
from api.utils.web_session import new_session_marker
from api.web_login.enterprise import EnterpriseLogin, EnterpriseSignIn, EnterpriseStatus, FeishuSignInProof
from api.web_login.feishu_oauth import FeishuOAuthClient, FeishuOAuthError, FeishuOAuthFailure, FeishuProfile, authorize_url, new_pkce_pair
from api.web_login.feishu_settings import FeishuLoginSettings, RegistrationMode, load_feishu_settings
from api.web_login.flow_store import FLOW_TTL_SECONDS, FlowStore, FlowStoreUnavailable, LoginFlow, PendingAccount, digest, new_secret, secret_matches
from common.constants import StatusEnum
from common.misc_utils import get_uuid
from common.time_utils import get_format_time

logger = logging.getLogger(__name__)

LOGIN_CHANNEL = "feishu"


class Outcome(StrEnum):
    """Every answer the sign-in page can receive; all are HTTP 200 retcode 0."""

    SIGNED_IN = "signed_in"
    LINKED = "linked"
    ACCOUNT_NOT_FOUND = "account_not_found"
    PENDING_APPROVAL = "pending_approval"
    REGISTRATION_CLOSED = "registration_closed"
    REGISTRATION_REJECTED = "registration_rejected"
    TENANT_NOT_ALLOWED = "tenant_not_allowed"
    NOT_IN_APP_SCOPE = "not_in_app_scope"
    ACCESS_DENIED = "access_denied"
    EXPIRED = "expired"
    ACCOUNT_DISABLED = "account_disabled"
    PROVIDER_ACCOUNT_UNAVAILABLE = "provider_account_unavailable"
    IDENTITY_IN_USE = "identity_in_use"
    ALREADY_LINKED = "already_linked"
    INVALID_CREDENTIALS = "invalid_credentials"
    UNAVAILABLE = "unavailable"
    DISABLED = "disabled"
    MISCONFIGURED = "misconfigured"
    # Through an enterprise connection (EIM-ADR-29 point 5).
    LINK_REQUIRED = "link_required"
    NOT_PROVISIONED = "not_provisioned"
    NOT_A_MEMBER = "not_a_member"
    DIRECTORY_INACTIVE = "directory_inactive"
    IDENTITY_CONFLICT = "identity_conflict"
    ENTERPRISE_UNAVAILABLE = "enterprise_unavailable"


_OAUTH_OUTCOMES: dict[FeishuOAuthFailure, Outcome] = {
    FeishuOAuthFailure.EXPIRED: Outcome.EXPIRED,
    FeishuOAuthFailure.NOT_IN_APP_SCOPE: Outcome.NOT_IN_APP_SCOPE,
    FeishuOAuthFailure.ACCOUNT_UNAVAILABLE: Outcome.PROVIDER_ACCOUNT_UNAVAILABLE,
    FeishuOAuthFailure.UNAVAILABLE: Outcome.UNAVAILABLE,
    FeishuOAuthFailure.MISCONFIGURED: Outcome.MISCONFIGURED,
}


@dataclass(frozen=True, slots=True)
class WebLoginResult:
    """A resolved outcome; ``user`` is set when a session should be issued."""

    outcome: Outcome
    user: User | None = None
    ticket: str | None = None
    registration: RegistrationMode | None = None
    account: PendingAccount | None = None
    account_created: bool = False
    attempts_left: int | None = None

    def payload(self) -> dict[str, Any]:
        """Response body without the session (that travels in a header)."""

        body: dict[str, Any] = {"outcome": self.outcome.value}
        if self.ticket is not None:
            body["ticket"] = self.ticket
        if self.registration is not None:
            body["registration"] = self.registration.value
        if self.account is not None:
            # Who the person is on Feishu: the page names them to an admin (what to
            # allow or create) or remembers them on this browser after signing in.
            body["profile"] = {"name": self.account.display_name, "avatar_url": self.account.avatar_url, "tenant_key": self.account.tenant_key}
        if self.user is not None:
            body["user"] = self.user.to_dict(for_self=True)
            body["account_created"] = self.account_created
        if self.attempts_left is not None:
            body["attempts_left"] = self.attempts_left
        return body


class UnlinkRefused(Exception):
    """An unlink that would leave the account without any sign-in method."""

    def __init__(self, reason: Literal["not_found", "last_sign_in_method", "managed_by_organisation"]) -> None:
        super().__init__(reason)
        self.reason = reason


def _now() -> datetime:
    return datetime.now(UTC)


def _usable(user: User | None) -> bool:
    return user is not None and bool(user.is_active) and user.status == StatusEnum.VALID.value


def _mark_signed_in(user: User) -> None:
    # Mirrors password login: a fresh access_token clears a logout marker.
    user.access_token = new_session_marker()
    user.last_login_time = get_format_time()


def _pending_account(settings: FeishuLoginSettings, profile: FeishuProfile) -> PendingAccount:
    return PendingAccount(
        provider=settings.provider,
        issuer=settings.issuer,
        subject=profile.open_id,
        union_id=profile.union_id,
        tenant_key=profile.tenant_key,
        display_name=profile.name,
        avatar_url=profile.avatar_url,
    )


def _refresh_identity(identity: UserLoginIdentity, account: PendingAccount) -> None:
    identity.union_id = account.union_id
    identity.tenant_key = account.tenant_key
    identity.display_name = account.display_name
    identity.avatar_url = account.avatar_url
    identity.last_login_at = _now()


def _new_identity(user_id: str, account: PendingAccount) -> UserLoginIdentity:
    return UserLoginIdentity(
        user_id=user_id,
        provider=account.provider,
        issuer=account.issuer,
        subject=account.subject,
        union_id=account.union_id,
        tenant_key=account.tenant_key,
        display_name=account.display_name,
        avatar_url=account.avatar_url,
        last_login_at=_now(),
    )


def _nickname(account: PendingAccount) -> str:
    candidate = (account.display_name or "")[:NICKNAME_MAX_LENGTH]
    try:
        return normalize_nickname(candidate)
    except ValueError:
        return "Lark user" if account.provider == "lark" else "Feishu user"


def create_identity_user(db: Session, account: PendingAccount) -> User:
    """Stage an external user, its personal tenant and its login identity.

    Used by open registration (through ``run_sync``) and by admin approval.
    The account has no email and no password: it can only sign in through
    the bound identity. The caller commits.
    """

    from api.db.joint_services.user_account_service import register_user_account

    user_id = get_uuid()
    user = register_user_account(
        db,
        user_id,
        {
            "access_token": new_session_marker(),
            "email": None,
            "password": None,
            "account_kind": UserAccountKind.EXTERNAL.value,
            "nickname": _nickname(account),
            "login_channel": LOGIN_CHANNEL,
            "last_login_time": get_format_time(),
            "is_superuser": False,
        },
    )
    db.add(_new_identity(user_id, account))
    db.flush()
    return user


async def _identity_by_subject(db: AsyncSession, account: PendingAccount, *, lock: bool = False) -> UserLoginIdentity | None:
    stmt = select(UserLoginIdentity).where(
        UserLoginIdentity.provider == account.provider,
        UserLoginIdentity.issuer == account.issuer,
        UserLoginIdentity.subject == account.subject,
    )
    if lock:
        stmt = stmt.with_for_update()
    return (await db.execute(stmt)).scalar_one_or_none()


async def _registration_request(db: AsyncSession, account: PendingAccount) -> LoginRegistrationRequest | None:
    stmt = select(LoginRegistrationRequest).where(
        LoginRegistrationRequest.provider == account.provider,
        LoginRegistrationRequest.issuer == account.issuer,
        LoginRegistrationRequest.subject == account.subject,
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def _request_state(db: AsyncSession, account: PendingAccount) -> str | None:
    # A plain value: callers roll back right after, which expires ORM rows.
    stmt = select(LoginRegistrationRequest.state).where(
        LoginRegistrationRequest.provider == account.provider,
        LoginRegistrationRequest.issuer == account.issuer,
        LoginRegistrationRequest.subject == account.subject,
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def _discard_requests(db: AsyncSession, account: PendingAccount) -> None:
    await db.execute(
        delete(LoginRegistrationRequest).where(
            LoginRegistrationRequest.provider == account.provider,
            LoginRegistrationRequest.issuer == account.issuer,
            LoginRegistrationRequest.subject == account.subject,
        )
    )


def _promote(user: User) -> None:
    if user.account_kind == UserAccountKind.LOCAL.value:
        user.account_kind = UserAccountKind.HYBRID.value


async def _sign_in_bound(db: AsyncSession, identity: UserLoginIdentity, account: PendingAccount) -> WebLoginResult:
    user = await db.get(User, identity.user_id, with_for_update=True)
    if user is None or not _usable(user):
        await db.rollback()
        return WebLoginResult(Outcome.ACCOUNT_DISABLED)
    _refresh_identity(identity, account)
    _mark_signed_in(user)
    await db.commit()
    return WebLoginResult(Outcome.SIGNED_IN, user=user, account=account)


_ENTERPRISE_OUTCOMES: dict[EnterpriseStatus, Outcome] = {
    EnterpriseStatus.SIGNED_IN: Outcome.SIGNED_IN,
    EnterpriseStatus.LINK_REQUIRED: Outcome.LINK_REQUIRED,
    EnterpriseStatus.NOT_PROVISIONED: Outcome.NOT_PROVISIONED,
    EnterpriseStatus.NOT_A_MEMBER: Outcome.NOT_A_MEMBER,
    EnterpriseStatus.DIRECTORY_INACTIVE: Outcome.DIRECTORY_INACTIVE,
    EnterpriseStatus.NOT_IN_APP_SCOPE: Outcome.NOT_IN_APP_SCOPE,
    EnterpriseStatus.ACCOUNT_DISABLED: Outcome.ACCOUNT_DISABLED,
    EnterpriseStatus.IDENTITY_CONFLICT: Outcome.IDENTITY_CONFLICT,
    EnterpriseStatus.UNAVAILABLE: Outcome.UNAVAILABLE,
    EnterpriseStatus.CONNECTION_UNAVAILABLE: Outcome.ENTERPRISE_UNAVAILABLE,
}


def _proof(account: PendingAccount) -> FeishuSignInProof:
    return FeishuSignInProof(
        provider=account.provider,
        app_id=account.issuer,
        open_id=account.subject,
        tenant_key=account.tenant_key,
        union_id=account.union_id,
        display_name=account.display_name,
        avatar_url=account.avatar_url,
    )


async def _route_enterprise(
    db: AsyncSession,
    enterprise: EnterpriseLogin | None,
    account: PendingAccount,
    *,
    authenticated_user_id: str | None = None,
) -> EnterpriseSignIn | None:
    """The enterprise connection's answer, or ``None`` when the basic tier applies."""

    if enterprise is None:
        return None
    # The connection works in its own short sessions; hold nothing meanwhile.
    await db.rollback()
    answer = await enterprise.sign_in(_proof(account), authenticated_user_id=authenticated_user_id)
    return None if answer.status is EnterpriseStatus.NOT_ROUTED else answer


async def _enterprise_answer(
    db: AsyncSession,
    store: FlowStore,
    account: PendingAccount,
    answer: EnterpriseSignIn,
    *,
    mode: Literal["login", "link", "password_link"],
    ticket: str | None = None,
) -> WebLoginResult:
    """Turn the enterprise connection's answer into what the sign-in page shows."""

    if answer.status is EnterpriseStatus.SIGNED_IN and answer.user_id is not None:
        user = await _enter_workspace(db, answer.user_id, sign_in=mode != "link")
        if user is None:
            return WebLoginResult(Outcome.ACCOUNT_DISABLED, account=account)
        if mode == "link":
            return WebLoginResult(Outcome.LINKED)
        if mode == "password_link":
            return WebLoginResult(Outcome.LINKED, user=user, account=account)
        return WebLoginResult(Outcome.SIGNED_IN, user=user, account=account, account_created=answer.account_created)
    outcome = _ENTERPRISE_OUTCOMES.get(answer.status, Outcome.ENTERPRISE_UNAVAILABLE)
    if mode == "link" and outcome is Outcome.IDENTITY_CONFLICT:
        outcome = Outcome.IDENTITY_IN_USE
    if outcome is Outcome.LINK_REQUIRED and mode == "login":
        # The organisation admits only existing accounts: prove one with its password.
        if ticket is None:
            try:
                ticket = await store.issue_ticket(account)
            except FlowStoreUnavailable:
                return WebLoginResult(Outcome.UNAVAILABLE)
        return WebLoginResult(outcome, ticket=ticket, registration=RegistrationMode.CLOSED, account=account)
    return WebLoginResult(outcome, account=account)


async def _enter_workspace(db: AsyncSession, user_id: str, *, sign_in: bool) -> User | None:
    """Make sure the account has its own workspace, then (optionally) mark it signed in."""

    from api.db.joint_services.user_account_service import ensure_personal_workspace

    user = await db.get(User, user_id, with_for_update=True)
    if user is None or not _usable(user):
        await db.rollback()
        return None
    nickname = user.nickname or "Feishu user"
    if await db.run_sync(lambda s: ensure_personal_workspace(s, user_id, nickname)):  # TODO(async-phase4)
        logger.info("web_login_event=workspace_created source=enterprise")
    if sign_in:
        _mark_signed_in(user)
    await db.commit()
    return user


def _ready_outcome(settings: FeishuLoginSettings) -> Outcome | None:
    if not settings.enabled:
        return Outcome.DISABLED
    if not settings.configured:
        return Outcome.MISCONFIGURED
    return None


def _tenant_allowed(settings: FeishuLoginSettings, account: PendingAccount) -> bool:
    """The basic tier's allowed organisations; an empty list allows all."""

    return not settings.allowed_tenant_keys or account.tenant_key in settings.allowed_tenant_keys


def client_address_key(host: str | None) -> str:
    """The start-limit bucket of a client address: IPv4 as is, IPv6 by its /64.

    One IPv6 host usually holds a whole /64, so counting single addresses
    would not limit it. Anything that is not an address shares one bucket.
    """

    try:
        address = ipaddress.ip_address(host or "")
    except ValueError:
        return "address:unknown"
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return f"address:{address.ipv4_mapped}"
        return f"address:{ipaddress.IPv6Network((address, 64), strict=False)}"
    return f"address:{address}"


async def start_flow(
    db: AsyncSession,
    store: FlowStore,
    *,
    intent: Literal["login", "link"],
    client: str,
    user_id: str | None = None,
    in_client: bool = False,
) -> tuple[Outcome | None, dict[str, Any]]:
    """Create a one-time flow and return what the page needs to get a code.

    A redirect flow answers the consent URL. An in-client flow answers the
    App ID and ``state`` for ``tt.requestAccess`` inside the Feishu client,
    which needs no consent URL and supports no PKCE. Both answer the flow
    secret the browser keeps.

    ``client`` names who is starting (``client_address_key`` for a sign-in,
    the user for a link); past ``start_limit_per_minute`` starts in a minute
    it gets ``unavailable`` and no flow is stored.
    """

    settings = await load_feishu_settings(db)
    blocked = _ready_outcome(settings)
    if blocked is not None:
        return blocked, {}
    if settings.start_limit_per_minute:
        try:
            started = await store.count_start(client)
        except FlowStoreUnavailable:
            return Outcome.UNAVAILABLE, {}
        if started > settings.start_limit_per_minute:
            logger.warning("web_login_event=start_limited provider=%s intent=%s", settings.provider, intent)
            return Outcome.UNAVAILABLE, {}
    state = new_secret()
    flow_secret = new_secret()
    pkce = None if in_client else new_pkce_pair()
    flow = LoginFlow(
        intent=intent,
        code_verifier=None if pkce is None else pkce.verifier,
        flow_secret_digest=digest(flow_secret),
        app_id=settings.app_id,
        redirect_uri=settings.redirect_uri,
        user_id=user_id,
        kind="redirect" if pkce is not None else "in_client",
    )
    try:
        await store.save_flow(state, flow)
    except FlowStoreUnavailable:
        return Outcome.UNAVAILABLE, {}
    logger.info("web_login_event=flow_started provider=%s intent=%s kind=%s", settings.provider, intent, flow.kind)
    if pkce is None:
        return None, {"state": state, "app_id": settings.app_id, "flow_secret": flow_secret, "expires_in": FLOW_TTL_SECONDS}
    return None, {
        "authorize_url": authorize_url(settings, state=state, code_challenge=pkce.challenge),
        "flow_secret": flow_secret,
        "expires_in": FLOW_TTL_SECONDS,
    }


async def complete_flow(
    db: AsyncSession,
    store: FlowStore,
    client: FeishuOAuthClient,
    *,
    intent: Literal["login", "link"],
    state: str,
    flow_secret: str,
    code: str | None,
    error: str | None,
    current_user_id: str | None = None,
    enterprise: EnterpriseLogin | None = None,
) -> WebLoginResult:
    """Finish a flow started by ``start_flow`` in the same browser.

    An organisation whose enterprise connection is used for web sign-in goes
    only through EIM (EIM-ADR-29 point 5); its people are not subject to the
    basic tier's registration mode or allowed organisations.
    """

    settings = await load_feishu_settings(db)
    blocked = _ready_outcome(settings)
    if blocked is not None:
        return WebLoginResult(blocked)
    try:
        flow = await store.take_flow(state)
    except FlowStoreUnavailable:
        return WebLoginResult(Outcome.UNAVAILABLE)
    if (
        flow is None
        or not secret_matches(flow_secret, flow.flow_secret_digest)
        or flow.intent != intent
        or flow.user_id != current_user_id
        or flow.app_id != settings.app_id
        or flow.redirect_uri != settings.redirect_uri
    ):
        return WebLoginResult(Outcome.EXPIRED)
    if error is not None:
        return WebLoginResult(Outcome.ACCESS_DENIED if error == "access_denied" else Outcome.MISCONFIGURED)
    if not code:
        return WebLoginResult(Outcome.EXPIRED)

    try:
        # The flow's own kind picks the exchange: an in-client code has no verifier.
        token = await client.exchange_code(settings, code=code, code_verifier=flow.code_verifier)
        profile = await client.fetch_profile(settings, token)
    except FeishuOAuthError as exc:
        logger.info("web_login_event=provider_refused provider=%s kind=%s stage=%s code=%s", settings.provider, flow.kind, exc.stage, exc.code)
        return WebLoginResult(_OAUTH_OUTCOMES[exc.failure])
    account = _pending_account(settings, profile)
    if intent == "link" and current_user_id is None:  # start_flow always records the linking user
        return WebLoginResult(Outcome.EXPIRED)
    routed = await _route_enterprise(db, enterprise, account, authenticated_user_id=current_user_id if intent == "link" else None)
    if routed is not None:
        return await _enterprise_answer(db, store, account, routed, mode=intent)
    if not _tenant_allowed(settings, account):
        return WebLoginResult(Outcome.TENANT_NOT_ALLOWED, account=account)

    if intent == "link" and current_user_id is not None:
        return await link_to_user(db, account, current_user_id)
    return await resolve_login(db, store, settings, account)


async def resolve_login(db: AsyncSession, store: FlowStore, settings: FeishuLoginSettings, account: PendingAccount) -> WebLoginResult:
    """Sign in a bound account, or hand out a ticket for an unknown one."""

    identity = await _identity_by_subject(db, account, lock=True)
    if identity is not None:
        return await _sign_in_bound(db, identity, account)
    request_state = await _request_state(db, account)
    await db.rollback()
    try:
        ticket = await store.issue_ticket(account)
    except FlowStoreUnavailable:
        return WebLoginResult(Outcome.UNAVAILABLE)
    outcome = Outcome.ACCOUNT_NOT_FOUND
    if request_state == "pending":
        outcome = Outcome.PENDING_APPROVAL
    elif request_state == "rejected":
        outcome = Outcome.REGISTRATION_REJECTED
    return WebLoginResult(outcome, ticket=ticket, registration=settings.registration, account=account)


async def _ticket_account(store: FlowStore, settings: FeishuLoginSettings, ticket: str, *, consume: bool) -> PendingAccount | None:
    account = await (store.take_ticket(ticket) if consume else store.peek_ticket(ticket))
    if account is None or account.provider != settings.provider or account.issuer != settings.issuer:
        return None
    return account


async def register_with_ticket(db: AsyncSession, store: FlowStore, ticket: str, *, enterprise: EnterpriseLogin | None = None) -> WebLoginResult:
    """Create the account (open) or file a registration request (approval).

    The person's enterprise connection, when it is used for web sign-in,
    decides instead of the registration mode.
    """

    settings = await load_feishu_settings(db)
    blocked = _ready_outcome(settings)
    if blocked is not None:
        return WebLoginResult(blocked)
    try:
        account = await _ticket_account(store, settings, ticket, consume=False)
        if account is None:
            return WebLoginResult(Outcome.EXPIRED)
        routed = await _route_enterprise(db, enterprise, account)
        if routed is not None:
            if routed.status is not EnterpriseStatus.LINK_REQUIRED and await _ticket_account(store, settings, ticket, consume=True) is None:
                return WebLoginResult(Outcome.EXPIRED)
            return await _enterprise_answer(db, store, account, routed, mode="login", ticket=ticket)
        # Checked again: the list may have changed since the ticket was issued,
        # or the ticket came from a connection that has since stopped routing.
        if not _tenant_allowed(settings, account):
            await _ticket_account(store, settings, ticket, consume=True)
            return WebLoginResult(Outcome.TENANT_NOT_ALLOWED, account=account)
        if settings.registration is RegistrationMode.CLOSED:
            # Keep the ticket: linking an existing account is still possible.
            return WebLoginResult(Outcome.REGISTRATION_CLOSED, ticket=ticket, registration=settings.registration, account=account)
        request_state = await _request_state(db, account)
        await db.rollback()
        if request_state == "rejected":
            return WebLoginResult(Outcome.REGISTRATION_REJECTED, ticket=ticket, registration=settings.registration, account=account)
        if await _ticket_account(store, settings, ticket, consume=True) is None:
            return WebLoginResult(Outcome.EXPIRED)
    except FlowStoreUnavailable:
        return WebLoginResult(Outcome.UNAVAILABLE)

    for attempt in range(2):
        identity = await _identity_by_subject(db, account, lock=True)
        if identity is not None:
            return await _sign_in_bound(db, identity, account)
        try:
            if settings.registration is RegistrationMode.OPEN:
                user = await db.run_sync(lambda s: create_identity_user(s, account))  # TODO(async-phase4)
                await _discard_requests(db, account)
                await db.commit()
                return WebLoginResult(Outcome.SIGNED_IN, user=user, account=account, account_created=True)
            await _file_request(db, account)
            await db.commit()
            return WebLoginResult(Outcome.PENDING_APPROVAL, registration=settings.registration, account=account)
        except IntegrityError:
            # A concurrent sign-in of the same account won the race; the
            # retry finds its identity or request instead.
            await db.rollback()
            if attempt:
                raise
    raise AssertionError("unreachable")


async def _file_request(db: AsyncSession, account: PendingAccount) -> None:
    request = await _registration_request(db, account)
    if request is None:
        db.add(
            LoginRegistrationRequest(
                provider=account.provider,
                issuer=account.issuer,
                subject=account.subject,
                union_id=account.union_id,
                tenant_key=account.tenant_key,
                display_name=account.display_name,
                avatar_url=account.avatar_url,
                state="pending",
                requested_at=_now(),
            )
        )
    elif request.state == "approved":
        # Approved earlier, then the identity was unlinked: ask again.
        request.state = "pending"
        request.requested_at = _now()
        request.decided_at = None
        request.decided_by = None
        request.user_id = None
    await db.flush()


async def link_with_password(
    db: AsyncSession,
    store: FlowStore,
    ticket: str,
    *,
    email: str,
    password: str,
    enterprise: EnterpriseLogin | None = None,
) -> WebLoginResult:
    """Bind a ticket's account to an existing password account and sign in."""

    from api.db.services.user_service import UserService

    settings = await load_feishu_settings(db)
    blocked = _ready_outcome(settings)
    if blocked is not None:
        return WebLoginResult(blocked)
    try:
        account = await _ticket_account(store, settings, ticket, consume=False)
        if account is None:
            return WebLoginResult(Outcome.EXPIRED)
        user = await db.run_sync(lambda s: UserService.query_user(s, email, password))  # TODO(async-phase4)
        if user is None:
            await db.rollback()
            if not await store.record_failed_password(ticket):
                return WebLoginResult(Outcome.EXPIRED)
            return WebLoginResult(Outcome.INVALID_CREDENTIALS, ticket=ticket, account=account)
        if not _usable(user):
            await db.rollback()
            return WebLoginResult(Outcome.ACCOUNT_DISABLED)
        user_id = user.id
        await db.rollback()
        if await _ticket_account(store, settings, ticket, consume=True) is None:
            return WebLoginResult(Outcome.EXPIRED)
    except FlowStoreUnavailable:
        return WebLoginResult(Outcome.UNAVAILABLE)
    routed = await _route_enterprise(db, enterprise, account, authenticated_user_id=user_id)
    if routed is not None:
        return await _enterprise_answer(db, store, account, routed, mode="password_link")
    if not _tenant_allowed(settings, account):
        # As in register_with_ticket: the ticket may predate the current list.
        return WebLoginResult(Outcome.TENANT_NOT_ALLOWED, account=account)
    result = await link_to_user(db, account, user_id)
    if result.outcome is not Outcome.LINKED:
        return result
    signed_in = await db.get(User, user_id, with_for_update=True)
    if signed_in is None or not _usable(signed_in):
        await db.rollback()
        return WebLoginResult(Outcome.ACCOUNT_DISABLED)
    _mark_signed_in(signed_in)
    await db.commit()
    return WebLoginResult(Outcome.LINKED, user=signed_in, account=account)


async def link_to_user(db: AsyncSession, account: PendingAccount, user_id: str) -> WebLoginResult:
    """Bind ``account`` to ``user_id``; idempotent for the same pair."""

    user = await db.get(User, user_id, with_for_update=True)
    if user is None or not _usable(user):
        await db.rollback()
        return WebLoginResult(Outcome.ACCOUNT_DISABLED)
    identity = await _identity_by_subject(db, account, lock=True)
    if identity is not None:
        if identity.user_id != user_id:
            await db.rollback()
            return WebLoginResult(Outcome.IDENTITY_IN_USE)
        _refresh_identity(identity, account)
        await db.commit()
        return WebLoginResult(Outcome.LINKED)
    sibling = await db.scalar(
        select(UserLoginIdentity.id).where(
            UserLoginIdentity.user_id == user_id,
            UserLoginIdentity.provider == account.provider,
            UserLoginIdentity.issuer == account.issuer,
        )
    )
    if sibling is not None:
        await db.rollback()
        return WebLoginResult(Outcome.ALREADY_LINKED)
    db.add(_new_identity(user_id, account))
    _promote(user)
    await _discard_requests(db, account)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return WebLoginResult(Outcome.IDENTITY_IN_USE)
    return WebLoginResult(Outcome.LINKED)


def _identity_view(identity: UserLoginIdentity, *, managed: bool = False) -> dict[str, Any]:
    return {
        "id": identity.id,
        "provider": identity.provider,
        "issuer": identity.issuer,
        "display_name": identity.display_name,
        "avatar_url": identity.avatar_url,
        "tenant_key": identity.tenant_key,
        "linked_at": identity.create_time,
        "last_login_at": identity.last_login_at.isoformat() if identity.last_login_at else None,
        # Signed in through the organisation's enterprise connection: unlinking it is the admin's call.
        "managed": managed,
    }


async def _managed_by_organisation(db: AsyncSession, user_id: str, identity: UserLoginIdentity) -> bool:
    """Whether an enterprise connection used for web sign-in has bound this account for this identity."""

    if identity.provider != "feishu" or not identity.tenant_key:
        return False
    found = await db.scalar(
        select(func.count())
        .select_from(ExternalIdentity)
        .join(
            IdentityProviderAccount,
            (IdentityProviderAccount.tenant_id == ExternalIdentity.tenant_id)
            & (IdentityProviderAccount.provider == ExternalIdentity.provider)
            & (IdentityProviderAccount.provider_tenant_key == ExternalIdentity.provider_tenant_key),
        )
        .where(
            ExternalIdentity.user_id == user_id,
            ExternalIdentity.state == "active",
            IdentityProviderAccount.provider == "feishu",
            IdentityProviderAccount.provider_tenant_key == identity.tenant_key,
            IdentityProviderAccount.provider_account_key == identity.issuer,
            IdentityProviderAccount.web_login_enabled.is_(True),
        )
    )
    return bool(found)


async def list_identities(db: AsyncSession, user_id: str) -> dict[str, Any]:
    """The signed-in user's sign-in methods for the settings page."""

    user = await db.get(User, user_id)
    rows = (await db.execute(select(UserLoginIdentity).where(UserLoginIdentity.user_id == user_id).order_by(UserLoginIdentity.create_time))).scalars().all()
    settings = await load_feishu_settings(db)
    return {
        "password": bool(user is not None and user.password and user.account_kind != UserAccountKind.EXTERNAL.value),
        "identities": [_identity_view(row, managed=await _managed_by_organisation(db, user_id, row)) for row in rows],
        "feishu_available": settings.ready,
    }


async def unlink_identity(db: AsyncSession, user_id: str, identity_id: str) -> None:
    """Remove one binding unless it is the account's last way to sign in."""

    user = await db.get(User, user_id, with_for_update=True)
    identity = await db.scalar(select(UserLoginIdentity).where(UserLoginIdentity.id == identity_id, UserLoginIdentity.user_id == user_id).with_for_update())
    if user is None or identity is None:
        await db.rollback()
        raise UnlinkRefused("not_found")
    others = await db.scalar(select(func.count()).select_from(UserLoginIdentity).where(UserLoginIdentity.user_id == user_id, UserLoginIdentity.id != identity_id))
    has_password = bool(user.password) and user.account_kind != UserAccountKind.EXTERNAL.value
    if not has_password and not others:
        await db.rollback()
        raise UnlinkRefused("last_sign_in_method")
    if await _managed_by_organisation(db, user_id, identity):
        # The next sign-in through the connection would bring it straight back.
        await db.rollback()
        raise UnlinkRefused("managed_by_organisation")
    await db.delete(identity)
    if user.account_kind == UserAccountKind.HYBRID.value and not others:
        enterprise = await db.scalar(select(func.count()).select_from(ExternalIdentity).where(ExternalIdentity.user_id == user_id))
        if not enterprise:
            user.account_kind = UserAccountKind.LOCAL.value
    await db.commit()


def registration_request_view(request: LoginRegistrationRequest) -> Mapping[str, Any]:
    """Admin queue row; the subject is shown so admins can match support tickets."""

    return {
        "id": request.id,
        "provider": request.provider,
        "issuer": request.issuer,
        "subject": request.subject,
        "tenant_key": request.tenant_key,
        "display_name": request.display_name,
        "avatar_url": request.avatar_url,
        "state": request.state,
        "requested_at": request.requested_at.isoformat() if request.requested_at else None,
        "decided_at": request.decided_at.isoformat() if request.decided_at else None,
        "decided_by": request.decided_by,
        "user_id": request.user_id,
    }
