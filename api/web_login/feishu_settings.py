"""Effective settings for the basic Feishu web-login tier (EIM-ADR-29).

Deployment configuration (``authentication.feishu`` in ``service_conf.yaml``
or its environment overrides) wins field by field, and a field it sets is
locked in the admin console. Fields the deployment leaves unset come from
``t_ai_system_settings`` rows named ``auth.feishu.*``; anything still unset
falls back to a closed default (disabled, registration needs approval).

The App Secret is stored only as AES-256-GCM ciphertext under the Channel
secret key ring (``channels.control.secret_encryption_key``). No read path
returns it: the admin view reports only whether one is set.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal

from pydantic import SecretStr, ValidationError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.db.db_models import SystemSettings
from common.app_config import FeishuLoginConfig, get_app_config
from common.channel_secret_crypto import ChannelSecretCipher, ChannelSecretCipherError

logger = logging.getLogger(__name__)

SETTING_PREFIX = "auth.feishu."
EDITABLE_FIELDS: tuple[str, ...] = ("enabled", "app_id", "app_secret", "domain", "redirect_uri", "registration", "allowed_tenant_keys")
_DATA_TYPES: dict[str, str] = {
    "enabled": "bool",
    "app_id": "string",
    "app_secret": "json",
    "domain": "string",
    "redirect_uri": "string",
    "registration": "string",
    "allowed_tenant_keys": "json",
}
# The ciphertext is bound to this boundary, so a copied row cannot decrypt as
# any Channel credential and a Channel credential cannot pose as this one.
_SECRET_TENANT = "platform"
_SECRET_CHANNEL = "login:feishu"
_SECRET_VALUE_KEY = "app_secret"


class RegistrationMode(StrEnum):
    """What happens when an unknown Feishu account signs in."""

    CLOSED = "closed"
    APPROVAL = "approval"
    OPEN = "open"


class FeishuDomain(StrEnum):
    """Feishu (China) or Lark (international); also the identity ``provider``."""

    FEISHU = "feishu"
    LARK = "lark"


class FeishuSettingsError(ValueError):
    """An admin change that cannot be applied; the message is safe to show."""


@dataclass(frozen=True, slots=True)
class FeishuLoginSettings:
    """One resolved view of the Feishu login settings."""

    enabled: bool = False
    app_id: str = ""
    app_secret: str = field(default="", repr=False)
    domain: FeishuDomain = FeishuDomain.FEISHU
    redirect_uri: str = ""
    registration: RegistrationMode = RegistrationMode.APPROVAL
    allowed_tenant_keys: tuple[str, ...] = ()
    token_endpoint_version: Literal["v2", "v3"] = "v2"
    extra_ca_bundle_file: str = ""
    start_limit_per_minute: int = 120
    locked: frozenset[str] = frozenset()
    secret_unreadable: bool = False

    @property
    def configured(self) -> bool:
        """Whether every credential the OAuth flow needs is present."""

        return bool(self.app_id and self.app_secret and self.redirect_uri)

    @property
    def ready(self) -> bool:
        """Whether the sign-in button should be offered."""

        return self.enabled and self.configured

    @property
    def provider(self) -> str:
        """Identity provider name stored with each binding."""

        return self.domain.value

    @property
    def issuer(self) -> str:
        """Identity issuer: open_id values are scoped to one Feishu app."""

        return self.app_id

    def admin_view(self) -> dict[str, Any]:
        """Return the console representation; never contains the secret."""

        return {
            "enabled": self.enabled,
            "app_id": self.app_id,
            "app_secret_set": bool(self.app_secret),
            "app_secret_unreadable": self.secret_unreadable,
            "domain": self.domain.value,
            "redirect_uri": self.redirect_uri,
            "registration": self.registration.value,
            "allowed_tenant_keys": list(self.allowed_tenant_keys),
            "token_endpoint_version": self.token_endpoint_version,
            "locked": sorted(self.locked),
            "ready": self.ready,
            "secret_storage_available": bool(_key_ring()),
        }


def _key_ring() -> list[ChannelSecretCipher]:
    encoded = [key.get_secret_value() for key in get_app_config().channels.control.secret_encryption_key]
    try:
        return [ChannelSecretCipher.from_base64_key(key) for key in encoded]
    except ChannelSecretCipherError:
        # AppConfig validates the shape; a custom source that bypasses it must
        # fail closed for the whole ring, as the Channel secret store does.
        return []


def encrypt_app_secret(value: str) -> str:
    """Encrypt an App Secret for the ``auth.feishu.app_secret`` row."""

    ring = _key_ring()
    if not ring:
        raise FeishuSettingsError("Saving the App Secret needs channels.control.secret_encryption_key")
    encrypted = ring[0].encrypt(tenant_id=_SECRET_TENANT, channel_id=_SECRET_CHANNEL, values={_SECRET_VALUE_KEY: value})
    return json.dumps({"key_id": encrypted.key_id, "ciphertext": encrypted.ciphertext}, separators=(",", ":"))


def _decrypt_app_secret(stored: str) -> str | None:
    try:
        envelope = json.loads(stored)
        key_id = envelope["key_id"]
        ciphertext = envelope["ciphertext"]
    except (ValueError, TypeError, KeyError):
        return None
    cipher = next((item for item in _key_ring() if item.key_id == key_id), None)
    if cipher is None or not isinstance(ciphertext, str):
        return None
    try:
        values = cipher.decrypt(tenant_id=_SECRET_TENANT, channel_id=_SECRET_CHANNEL, ciphertext=ciphertext)
    except ChannelSecretCipherError:
        return None
    return values.get(_SECRET_VALUE_KEY) or None


def _locked_fields(deployment: FeishuLoginConfig) -> frozenset[str]:
    locked = set[str]()
    if deployment.enabled is not None:
        locked.add("enabled")
    if deployment.app_id:
        locked.add("app_id")
    if deployment.app_secret.get_secret_value():
        locked.add("app_secret")
    if deployment.domain is not None:
        locked.add("domain")
    if deployment.redirect_uri:
        locked.add("redirect_uri")
    if deployment.registration is not None:
        locked.add("registration")
    if deployment.allowed_tenant_keys is not None:
        locked.add("allowed_tenant_keys")
    return frozenset(locked)


def _deployment_value(deployment: FeishuLoginConfig, name: str) -> Any:
    value = getattr(deployment, name)
    return value.get_secret_value() if isinstance(value, SecretStr) else value


def _parse_row(name: str, raw: str) -> Any:
    """Decode one stored value; raises ``ValueError`` when it is malformed."""

    match name:
        case "enabled":
            if raw not in {"true", "false"}:
                raise ValueError
            return raw == "true"
        case "allowed_tenant_keys":
            decoded = json.loads(raw)
            if not isinstance(decoded, list) or not all(isinstance(item, str) for item in decoded):
                raise ValueError
            return decoded
        case "domain":
            return FeishuDomain(raw).value
        case "registration":
            return RegistrationMode(raw).value
        case _:
            return raw


def resolve_settings(rows: Mapping[str, str]) -> FeishuLoginSettings:
    """Merge deployment configuration over stored rows over defaults."""

    deployment = get_app_config().authentication.feishu
    locked = _locked_fields(deployment)
    values: dict[str, Any] = {}
    secret_unreadable = False
    for name in EDITABLE_FIELDS:
        if name in locked:
            values[name] = _deployment_value(deployment, name)
            continue
        raw = rows.get(SETTING_PREFIX + name)
        if raw is None:
            continue
        if name == "app_secret":
            secret = _decrypt_app_secret(raw)
            if secret is None:
                secret_unreadable = True
                logger.warning("Stored Feishu login App Secret could not be decrypted; sign-in stays unavailable")
            else:
                values[name] = secret
            continue
        try:
            values[name] = _parse_row(name, raw)
        except ValueError:
            logger.warning("Ignoring malformed Feishu login setting %s", SETTING_PREFIX + name)

    # Stored rows passed the same checks when written; re-validate anyway so a
    # hand-edited row cannot put an unchecked redirect URI into the flow.
    try:
        checked = FeishuLoginConfig.model_validate({key: value for key, value in values.items() if key != "app_secret"})
    except ValidationError:
        logger.warning("Ignoring invalid stored Feishu login settings")
        checked = deployment
        values = {name: _deployment_value(deployment, name) for name in locked}
    return FeishuLoginSettings(
        enabled=bool(checked.enabled),
        app_id=checked.app_id,
        app_secret=str(values.get("app_secret") or ""),
        domain=FeishuDomain(checked.domain or FeishuDomain.FEISHU.value),
        redirect_uri=checked.redirect_uri,
        registration=RegistrationMode(checked.registration or RegistrationMode.APPROVAL.value),
        allowed_tenant_keys=tuple(checked.allowed_tenant_keys or ()),
        token_endpoint_version=deployment.token_endpoint_version,
        extra_ca_bundle_file=deployment.extra_ca_bundle_file,
        start_limit_per_minute=deployment.start_limit_per_minute,
        locked=locked,
        secret_unreadable=secret_unreadable,
    )


def _settings_query() -> Any:
    return select(SystemSettings.name, SystemSettings.value).where(SystemSettings.name.startswith(SETTING_PREFIX, autoescape=True))


async def load_feishu_settings(db: AsyncSession) -> FeishuLoginSettings:
    """Resolve the effective settings inside an async request."""

    result = await db.execute(_settings_query())
    return resolve_settings({row.name: row.value for row in result})


def load_feishu_settings_sync(db: Session) -> FeishuLoginSettings:
    """Resolve the effective settings for the synchronous admin server."""

    result = db.execute(_settings_query())
    return resolve_settings({row.name: row.value for row in result})


def _encode_row(name: str, value: Any) -> str:
    if name == "enabled":
        return "true" if value else "false"
    if name == "allowed_tenant_keys":
        return json.dumps(list(value), ensure_ascii=False, separators=(",", ":"))
    return str(value)


def save_admin_settings(db: Session, changes: Mapping[str, Any], *, clear_app_secret: bool = False) -> FeishuLoginSettings:
    """Stage an admin edit in the caller's transaction and return the result.

    ``changes`` holds only the fields being edited. A locked field is refused;
    ``app_secret`` is write-only and ``clear_app_secret`` removes it. The
    caller commits.
    """

    unknown = set(changes) - set(EDITABLE_FIELDS)
    if unknown:
        raise FeishuSettingsError(f"Unknown Feishu login settings: {', '.join(sorted(unknown))}")
    if any(value is None for value in changes.values()):
        raise FeishuSettingsError("Feishu login settings cannot be set to null")
    current = load_feishu_settings_sync(db)
    touched = set(changes) | ({"app_secret"} if clear_app_secret else set())
    locked = touched & current.locked
    if locked:
        raise FeishuSettingsError(f"Managed by deployment configuration: {', '.join(sorted(locked))}")
    if clear_app_secret and "app_secret" in changes:
        raise FeishuSettingsError("Set or clear the App Secret, not both")

    secret = changes.get("app_secret")
    if secret is not None and (not isinstance(secret, str) or not secret.strip() or secret != secret.strip()):
        raise FeishuSettingsError("App Secret must be a non-empty trimmed value")
    candidate = {
        "enabled": current.enabled,
        "app_id": current.app_id,
        "domain": current.domain.value,
        "redirect_uri": current.redirect_uri,
        "registration": current.registration.value,
        "allowed_tenant_keys": list(current.allowed_tenant_keys),
    }
    candidate.update({key: value for key, value in changes.items() if key != "app_secret"})
    try:
        checked = FeishuLoginConfig.model_validate(candidate)
    except ValidationError as exc:
        fields = sorted({str(error["loc"][0]) for error in exc.errors() if error.get("loc")})
        raise FeishuSettingsError(f"Invalid Feishu login settings: {', '.join(fields) or 'value'}") from None
    effective_secret = "" if clear_app_secret else (secret or current.app_secret)
    if checked.enabled and not (checked.app_id and effective_secret and checked.redirect_uri):
        raise FeishuSettingsError("Enabling Feishu login needs the App ID, App Secret and redirect URI")
    if checked.app_id != current.app_id and secret is None and current.app_secret and "app_secret" not in current.locked:
        # A secret belongs to one app; keeping it under another App ID would
        # only fail later at the token endpoint with a confusing error.
        raise FeishuSettingsError("Changing the App ID needs the matching App Secret")

    for name in EDITABLE_FIELDS:
        if name == "app_secret":
            continue
        if name in changes:
            _upsert(db, name, _encode_row(name, getattr(checked, name)))
    if secret is not None:
        _upsert(db, "app_secret", encrypt_app_secret(secret))
    elif clear_app_secret:
        db.execute(delete(SystemSettings).where(SystemSettings.name == SETTING_PREFIX + "app_secret"))
    db.flush()
    return load_feishu_settings_sync(db)


def _upsert(db: Session, name: str, value: str) -> None:
    row = db.get(SystemSettings, SETTING_PREFIX + name)
    if row is None:
        db.add(SystemSettings(name=SETTING_PREFIX + name, source="admin", data_type=_DATA_TYPES[name], value=value))
    else:
        row.value = value
        row.data_type = _DATA_TYPES[name]
