"""One-time state for the Feishu web sign-in, kept in Redis.

Two records live here, both keyed by the SHA-256 of a random value the
browser holds, so a Redis dump alone cannot complete or hijack anything:

* a **flow** created by ``start`` and consumed exactly once by ``complete``.
  It keeps the PKCE verifier (redirect flows only) and the digest of a flow
  secret that only the starting browser has (sessionStorage), which is the
  login-CSRF defence when the web and API origins differ and no cookie can
  carry the binding;
* a **ticket** handed back when a Feishu account has no platform binding. It
  lets the same browser either register or prove ownership of an existing
  account by password. A wrong password keeps it alive for a few attempts.

A one-minute counter per client (address, or signed-in user) caps how many
flows it can start, since starting needs no sign-in and each start stores a
flow for ten minutes.

Records are decoded strictly and whole. A field of the wrong type, an
unknown field (say, written by a newer release mid-deploy) or a broken
document reads as no record, so ``complete`` answers ``expired`` instead of
failing.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
from dataclasses import dataclass, field
from typing import Any, Final, Literal, Protocol, runtime_checkable

from pydantic import ConfigDict, TypeAdapter, ValidationError, with_config

from core.utils.redis_conn import REDIS_CONN

FLOW_TTL_SECONDS: Final = 600
TICKET_TTL_SECONDS: Final = 600
TICKET_MAX_PASSWORD_ATTEMPTS: Final = 5
_FLOW_KEY: Final = "web_login:feishu:flow:{}"
_TICKET_KEY: Final = "web_login:feishu:ticket:{}"
_TICKET_ATTEMPTS_KEY: Final = "web_login:feishu:ticket_attempts:{}"
_START_COUNT_KEY: Final = "web_login:feishu:starts:{}"
START_WINDOW_SECONDS: Final = 60


class FlowStoreUnavailable(RuntimeError):
    """Redis could not be reached; the caller answers ``unavailable``."""


def digest(value: str) -> str:
    """SHA-256 hex digest used for keys and the stored flow-secret proof."""

    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def new_secret() -> str:
    """A 256-bit URL-safe random value for states, flow secrets and tickets."""

    return secrets.token_urlsafe(32)


def secret_matches(value: str, expected_digest: str) -> bool:
    """Constant-time comparison of a presented secret against its digest."""

    return hmac.compare_digest(digest(value), expected_digest)


_RECORD_CONFIG: Final = ConfigDict(strict=True, extra="forbid")


@with_config(_RECORD_CONFIG)
@dataclass(frozen=True, slots=True)
class LoginFlow:
    """What ``start`` remembers for ``complete``.

    A ``redirect`` flow sends the browser to Feishu's authorize page with
    PKCE. An ``in_client`` flow gets its code from ``tt.requestAccess`` inside
    the Feishu client, which has no redirect and no PKCE, so it keeps no
    verifier. The kind is decided at ``start``; ``complete`` never takes it
    from the browser.
    """

    intent: Literal["login", "link"]
    code_verifier: str | None = field(repr=False)
    flow_secret_digest: str
    app_id: str
    redirect_uri: str
    user_id: str | None = None
    kind: Literal["redirect", "in_client"] = "redirect"

    def __post_init__(self) -> None:
        if (self.kind == "in_client") != (self.code_verifier is None):
            raise ValueError("a redirect flow needs a PKCE verifier and an in-client flow has none")


@with_config(_RECORD_CONFIG)
@dataclass(frozen=True, slots=True)
class PendingAccount:
    """A verified Feishu account that is not bound to a platform user yet."""

    provider: str
    issuer: str
    subject: str
    union_id: str | None
    tenant_key: str | None
    display_name: str | None
    avatar_url: str | None


_FLOW_RECORD: Final = TypeAdapter(LoginFlow)
_ACCOUNT_RECORD: Final = TypeAdapter(PendingAccount)


@runtime_checkable
class OneTimeStore(Protocol):
    """The Redis operations the flow needs; a fake implements it in tests."""

    async def put(self, key: str, value: str, ttl: int) -> bool: ...

    async def take(self, key: str) -> str | None: ...

    async def peek(self, key: str) -> str | None: ...

    async def discard(self, *keys: str) -> None: ...

    async def bump(self, key: str, ttl: int) -> int: ...


class RedisOneTimeStore:
    """``OneTimeStore`` over the shared synchronous Redis client."""

    @staticmethod
    async def _call(method: str, *args: Any, **kwargs: Any) -> Any:
        client = REDIS_CONN.REDIS
        if client is None:
            raise FlowStoreUnavailable("sign-in state store is unavailable")
        try:
            return await asyncio.to_thread(getattr(client, method), *args, **kwargs)
        except Exception as exc:  # redis raises many unrelated types
            raise FlowStoreUnavailable("sign-in state store is unavailable") from exc

    async def put(self, key: str, value: str, ttl: int) -> bool:
        return bool(await self._call("set", key, value, ex=ttl, nx=True))

    async def take(self, key: str) -> str | None:
        return _text(await self._call("getdel", key))

    async def peek(self, key: str) -> str | None:
        return _text(await self._call("get", key))

    async def discard(self, *keys: str) -> None:
        if keys:
            await self._call("delete", *keys)

    async def bump(self, key: str, ttl: int) -> int:
        count = int(await self._call("incr", key))
        # NX gives the key a TTL only when it has none: the window starts at the
        # first bump, and a counter whose EXPIRE was lost (a crash between the
        # two calls) still expires after the next bump instead of never.
        await self._call("expire", key, ttl, nx=True)
        return count


def _text(value: Any) -> str | None:
    if value is None:
        return None
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


class FlowStore:
    """Typed records over a ``OneTimeStore``."""

    def __init__(self, store: OneTimeStore | None = None) -> None:
        self._store: OneTimeStore = store or RedisOneTimeStore()

    async def save_flow(self, state: str, flow: LoginFlow) -> None:
        stored = await self._store.put(_FLOW_KEY.format(digest(state)), _FLOW_RECORD.dump_json(flow).decode(), FLOW_TTL_SECONDS)
        if not stored:
            # A 256-bit collision means something is badly wrong; refuse.
            raise FlowStoreUnavailable("sign-in state collision")

    async def count_start(self, client: str) -> int:
        """Count one flow start by ``client`` in its current one-minute window."""

        return await self._store.bump(_START_COUNT_KEY.format(digest(client)), START_WINDOW_SECONDS)

    async def take_flow(self, state: str) -> LoginFlow | None:
        """Consume the flow for ``state``; a second call returns ``None``."""

        raw = await self._store.take(_FLOW_KEY.format(digest(state)))
        if raw is None:
            return None
        try:
            return _FLOW_RECORD.validate_json(raw)
        except ValidationError:
            return None

    async def issue_ticket(self, account: PendingAccount) -> str:
        ticket = new_secret()
        stored = await self._store.put(_TICKET_KEY.format(digest(ticket)), _ACCOUNT_RECORD.dump_json(account).decode(), TICKET_TTL_SECONDS)
        if not stored:
            raise FlowStoreUnavailable("sign-in ticket collision")
        return ticket

    async def peek_ticket(self, ticket: str) -> PendingAccount | None:
        """Read a ticket without consuming it (a password check may fail)."""

        return _account(await self._store.peek(_TICKET_KEY.format(digest(ticket))))

    async def take_ticket(self, ticket: str) -> PendingAccount | None:
        """Consume a ticket; only one of two racing requests gets it."""

        key = digest(ticket)
        account = _account(await self._store.take(_TICKET_KEY.format(key)))
        await self._store.discard(_TICKET_ATTEMPTS_KEY.format(key))
        return account

    async def record_failed_password(self, ticket: str) -> bool:
        """Count a wrong password; return ``False`` once the ticket is burnt."""

        key = digest(ticket)
        attempts = await self._store.bump(_TICKET_ATTEMPTS_KEY.format(key), TICKET_TTL_SECONDS)
        if attempts >= TICKET_MAX_PASSWORD_ATTEMPTS:
            await self._store.discard(_TICKET_KEY.format(key), _TICKET_ATTEMPTS_KEY.format(key))
            return False
        return True


def _account(raw: str | None) -> PendingAccount | None:
    if raw is None:
        return None
    try:
        return _ACCOUNT_RECORD.validate_json(raw)
    except ValidationError:
        return None
