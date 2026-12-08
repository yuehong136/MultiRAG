"""Admin view of enterprise connections for Feishu web sign-in (EIM-ADR-29 point 5).

A platform admin chooses which enterprise connections take over the web
sign-in of their organisation. Only an installation of the login app itself
can: ``open_id`` means nothing outside the app that issued it. The view never
shows a tenant key or App ID.
"""

from __future__ import annotations

from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db.db_models import ChatChannel, IdentityProviderAccount, IdentityProviderChannelLink, IdentityTenantPolicy, Tenant
from api.web_login.feishu_settings import FeishuLoginSettings

Unusable = Literal["login_not_configured", "lark_login", "other_app"]


class EnterpriseConnectionError(Exception):
    """A change the admin service refuses; the message is safe to show."""

    def __init__(self, reason: Literal["not_found", "other_app"]) -> None:
        super().__init__(reason)
        self.reason = reason


def _unusable(settings: FeishuLoginSettings, account: IdentityProviderAccount) -> Unusable | None:
    if not settings.app_id:
        return "login_not_configured"
    if settings.provider != "feishu":
        return "lark_login"
    if account.provider != "feishu" or account.provider_account_key != settings.app_id:
        return "other_app"
    return None


def _view(db: Session, settings: FeishuLoginSettings, account: IdentityProviderAccount) -> dict[str, Any]:
    organisation = db.scalar(select(Tenant.name).where(Tenant.id == account.tenant_id))
    mode = db.scalar(select(IdentityTenantPolicy.mode).where(IdentityTenantPolicy.tenant_id == account.tenant_id))
    channels = db.scalars(
        select(ChatChannel.name)
        .join(IdentityProviderChannelLink, IdentityProviderChannelLink.channel_id == ChatChannel.id)
        .where(IdentityProviderChannelLink.provider_account_id == account.id)
        .order_by(ChatChannel.name)
    ).all()
    return {
        "id": account.id,
        "organisation": organisation,
        "channels": list(channels),
        "health": account.identity_health_state,
        "provisioning_mode": mode,
        "web_login_enabled": bool(account.web_login_enabled),
        "unusable": _unusable(settings, account),
    }


def list_enterprise_connections(db: Session, settings: FeishuLoginSettings) -> list[dict[str, Any]]:
    """Every Feishu enterprise connection, with whether it can serve web sign-in."""

    accounts = db.scalars(select(IdentityProviderAccount).where(IdentityProviderAccount.provider == "feishu").order_by(IdentityProviderAccount.create_time)).all()
    return [_view(db, settings, account) for account in accounts]


def set_web_login(db: Session, settings: FeishuLoginSettings, account_id: str, enabled: bool) -> dict[str, Any]:
    """Turn web sign-in through one connection on or off; the caller commits.

    Turning it off is always allowed and hands the organisation back to the
    basic tier. Turning it on needs the connection to be the login app.
    """

    account = db.scalar(select(IdentityProviderAccount).where(IdentityProviderAccount.id == account_id, IdentityProviderAccount.provider == "feishu").with_for_update())
    if account is None:
        raise EnterpriseConnectionError("not_found")
    if enabled and _unusable(settings, account) is not None:
        raise EnterpriseConnectionError("other_app")
    account.web_login_enabled = enabled
    db.flush()
    return _view(db, settings, account)


__all__ = ["EnterpriseConnectionError", "list_enterprise_connections", "set_web_login"]
