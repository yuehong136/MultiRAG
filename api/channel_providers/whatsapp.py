"""QR pairing has no administrator-supplied connection settings."""

from pydantic import BaseModel, ConfigDict

from api.channel_providers.spec import ProviderCapabilities, ProviderForm, ProviderSpec


class WhatsAppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")


PROVIDER_SPEC = ProviderSpec(
    name="whatsapp",
    display_name="WhatsApp",
    capabilities=ProviderCapabilities(private_chat=True, group_chat=True, text=True, files=False, images=False, streaming_cards=False),
    form=ProviderForm(),
    config_model=WhatsAppConfig,
    config_patch_model=WhatsAppConfig,
    credential_paths=frozenset(),
    secret_paths=frozenset(),
    account_identity_path=None,
    description="Pair WhatsApp Web by scanning a QR code after enabling the channel.",
    description_i18n_key="channel.providers.whatsapp.description",
    pairing="qr",
)
