"""QQ Bot managed worker descriptor."""

from api.channels.managed import ManagedWorkerProvider
from api.channels.qqbot.channel import _build

WORKER_PROVIDER = ManagedWorkerProvider("qqbot", _build)
