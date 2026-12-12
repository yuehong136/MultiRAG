"""What the Feishu web sign-in asks of an enterprise connection (EIM-ADR-29 point 5).

An organisation whose enterprise connection is used for web sign-in goes only
through EIM: binding, directory check, provisioning policy and Principal. The
sign-in service depends on this narrow protocol; the composition over EIM
lives in :mod:`api.identity_adapters.web_login`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol, runtime_checkable


class EnterpriseStatus(StrEnum):
    """How an enterprise connection answered one Feishu web sign-in."""

    NOT_ROUTED = "not_routed"  # no connection used for web sign-in: the basic tier applies
    SIGNED_IN = "signed_in"
    LINK_REQUIRED = "link_required"  # link_only: prove an existing account first
    NOT_PROVISIONED = "not_provisioned"  # preprovisioned: an admin has not set this person up
    NOT_A_MEMBER = "not_a_member"  # the account is not a member of the organisation
    DIRECTORY_INACTIVE = "directory_inactive"  # left, frozen or not activated in the directory
    NOT_IN_APP_SCOPE = "not_in_app_scope"  # outside the app's contact range
    ACCOUNT_DISABLED = "account_disabled"
    IDENTITY_CONFLICT = "identity_conflict"  # bound, or signing in, as another account
    UNAVAILABLE = "unavailable"  # try again
    CONNECTION_UNAVAILABLE = "connection_unavailable"  # an admin must fix the connection


@dataclass(frozen=True, slots=True)
class FeishuSignInProof:
    """The person Feishu OAuth just verified for the login app."""

    provider: str
    app_id: str = field(repr=False)
    open_id: str = field(repr=False)
    tenant_key: str | None = field(default=None, repr=False)
    union_id: str | None = field(default=None, repr=False)
    display_name: str | None = field(default=None, repr=False)
    avatar_url: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class EnterpriseSignIn:
    status: EnterpriseStatus
    user_id: str | None = field(default=None, repr=False)
    account_created: bool = False


@runtime_checkable
class EnterpriseLogin(Protocol):
    async def sign_in(
        self,
        proof: FeishuSignInProof,
        *,
        authenticated_user_id: str | None = None,
    ) -> EnterpriseSignIn:
        """Sign in (or link ``authenticated_user_id``) through the person's enterprise connection.

        Answers ``NOT_ROUTED`` when no connection of the person's organisation
        is used for web sign-in with this app.
        """
        ...


__all__ = ["EnterpriseLogin", "EnterpriseSignIn", "EnterpriseStatus", "FeishuSignInProof"]
