"""Accept only generation-bound credentials issued by the private API."""

from collections.abc import Mapping

from api.channel_runtime.schemas import RuntimeCredential
from api.channels.provider import ChannelWorkerError, ManagedChannelPlan, WorkerTuning
from api.channels.whatsapp.channel import _build
from common.app_config import AppConfig


class WhatsAppWorkerProvider:
    name = "whatsapp"

    def tuning(self, app_config: AppConfig) -> WorkerTuning:
        del app_config
        return WorkerTuning(100, 3, 4, 86_400, 86_400, 30, 10, 8_000, 4_000, 120.0)

    def build_managed(self, *, credential: RuntimeCredential, public_config: Mapping[str, object]) -> ManagedChannelPlan:
        if public_config or set(credential.fields) != {"session_key", "gateway_token"}:
            raise ChannelWorkerError("CHANNEL_RUNTIME_CONFIG_INVALID")
        account = credential.value("session_key")
        return ManagedChannelPlan(channel=_build(account, credential.fields), account_id=account, allowed_sender_ids=frozenset())


WORKER_PROVIDER = WhatsAppWorkerProvider()
