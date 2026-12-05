"""Pure WeCom management specification (CHN-P15)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from api.channel_providers.spec import FieldOption, FormField, ProviderCapabilities, ProviderForm, ProviderSpec, resolve_path


class WeComCredentialInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    connection_type: Literal["webhook", "websocket"] = "webhook"
    bot_id: str | None = Field(default=None, min_length=1, max_length=128)
    secret: SecretStr | None = Field(default=None, min_length=1, json_schema_extra={"writeOnly": True})
    corp_id: str | None = Field(default=None, min_length=1, max_length=128)
    agent_id: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[1-9][0-9]*$")
    corp_secret: SecretStr | None = Field(default=None, json_schema_extra={"writeOnly": True})
    callback_token: SecretStr | None = Field(default=None, json_schema_extra={"writeOnly": True})
    aes_key: SecretStr | None = Field(default=None, json_schema_extra={"writeOnly": True}, min_length=43, max_length=43)


class WeComConfigInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    credential: WeComCredentialInput = Field(default_factory=WeComCredentialInput)
    allowed_user_ids: list[str] = Field(default_factory=list, max_length=1000)


class WeComConfigPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    credential: WeComCredentialInput | None = None
    allowed_user_ids: list[str] | None = Field(default=None, max_length=1000)


class WeComSpec(ProviderSpec):
    def account_identity(self, public_config: Any) -> str | None:
        if resolve_path(public_config, "credential.connection_type") == "websocket":
            bot_id = resolve_path(public_config, "credential.bot_id")
            return f"websocket:{bot_id}" if isinstance(bot_id, str) and bot_id else None
        return super().account_identity(public_config)


_WEBHOOK = {"credential.connection_type": "webhook"}
_WEBSOCKET = {"credential.connection_type": "websocket"}
PROVIDER_SPEC = WeComSpec(
    name="wecom",
    display_name="WeCom",
    description="Connect an enterprise application by encrypted callback or a smart bot by WebSocket.",
    description_i18n_key="channel.providers.wecom.description",
    form=ProviderForm(
        version=2,
        fields=[
            FormField(
                path="credential.connection_type",
                i18n_key="channel.providers.wecom.fields.connectionType",
                kind="select",
                label="Connection type",
                required=True,
                default="webhook",
                options=[FieldOption(value="webhook", label="Webhook"), FieldOption(value="websocket", label="WebSocket")],
            ),
            FormField(path="credential.bot_id", i18n_key="channel.providers.wecom.fields.botId", kind="text", label="Bot ID", required=True, visible_when=_WEBSOCKET),
            FormField(path="credential.secret", i18n_key="channel.providers.wecom.fields.secret", kind="password", label="Bot secret", required=True, secret=True, visible_when=_WEBSOCKET),
            FormField(path="credential.corp_id", i18n_key="channel.providers.wecom.fields.corpId", kind="text", label="Corp Id", required=True, visible_when=_WEBHOOK),
            FormField(path="credential.agent_id", i18n_key="channel.providers.wecom.fields.agentId", kind="text", label="Agent Id", required=True, visible_when=_WEBHOOK),
            FormField(path="credential.corp_secret", i18n_key="channel.providers.wecom.fields.corpSecret", kind="password", label="Corp Secret", required=True, secret=True, visible_when=_WEBHOOK),
            FormField(
                path="credential.callback_token", i18n_key="channel.providers.wecom.fields.callbackToken", kind="password", label="Callback Token", required=True, secret=True, visible_when=_WEBHOOK
            ),
            FormField(path="credential.aes_key", i18n_key="channel.providers.wecom.fields.aesKey", kind="password", label="Aes Key", required=True, secret=True, visible_when=_WEBHOOK),
            FormField(path="allowed_user_ids", kind="string_list", label="Allowed user IDs", i18n_key="channel.fields.allowed_user_ids", max_items=1000),
        ],
    ),
    capabilities=ProviderCapabilities(private_chat=True, group_chat=True, text=True, files=False, images=False, streaming_cards=False, threaded_reply=False),
    config_model=WeComConfigInput,
    config_patch_model=WeComConfigPatch,
    credential_paths=frozenset(
        {
            "credential.connection_type",
            "credential.bot_id",
            "credential.secret",
            "credential.corp_id",
            "credential.agent_id",
            "credential.corp_secret",
            "credential.callback_token",
            "credential.aes_key",
        }
    ),
    secret_paths=frozenset({"credential.secret", "credential.corp_secret", "credential.callback_token", "credential.aes_key"}),
    account_identity_path="credential.corp_id",
    account_identity_components=("credential.corp_id", "credential.agent_id"),
)
