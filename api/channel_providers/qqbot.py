"""QQ Bot management specification (CHN-P16)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from api.channel_providers.spec import FormField, ProviderCapabilities, ProviderForm, ProviderSpec


class QQBotCredentialInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    app_id: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[0-9]+$")
    client_secret: SecretStr | None = Field(default=None, json_schema_extra={"writeOnly": True})


class QQBotConfigInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    credential: QQBotCredentialInput = Field(default_factory=QQBotCredentialInput)
    allowed_user_ids: list[str] = Field(default_factory=list, max_length=1000)


class QQBotConfigPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    credential: QQBotCredentialInput | None = None
    allowed_user_ids: list[str] | None = Field(default=None, max_length=1000)


PROVIDER_SPEC = ProviderSpec(
    name="qqbot",
    display_name="QQ Bot",
    description="Connect a QQ bot over WebSocket to receive and reply to text messages.",
    description_i18n_key="channel.providers.qqbot.description",
    form=ProviderForm(
        fields=[
            FormField(path="credential.app_id", kind="text", label="App ID", i18n_key="channel.providers.qqbot.fields.appId", required=True, max_length=128),
            FormField(path="credential.client_secret", kind="password", label="Client Secret", i18n_key="channel.providers.qqbot.fields.clientSecret", required=True, secret=True),
            FormField(path="allowed_user_ids", kind="string_list", label="Allowed user IDs", i18n_key="channel.providers.qqbot.fields.allowedUserIds", max_items=1000),
        ]
    ),
    capabilities=ProviderCapabilities(private_chat=True, group_chat=True, text=True, files=False, images=False, streaming_cards=False, threaded_reply=True),
    config_model=QQBotConfigInput,
    config_patch_model=QQBotConfigPatch,
    credential_paths=frozenset({"credential.app_id", "credential.client_secret"}),
    secret_paths=frozenset({"credential.client_secret"}),
    account_identity_path="credential.app_id",
)
