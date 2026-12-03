"""Which deployment a conversation stays with.

A model service caches the prompt prefix of a conversation where it answered
it: the next request of that conversation is cheaper and faster on the same
deployment, and starts cold on any other. So when a name has several
deployments, a request that belongs to a known conversation prefers the
deployment that answered it last. Whether that deployment may lead is still
the router's decision (``Router.plan``): health and ``order`` come first.

What tells conversations apart, the first of these a request has:

- the client's own session, as its headers name it (see ``clients``);
- ``prompt_cache_key``, OpenAI's name for "requests that share a prefix";
- for a request that continues a conversation, how the conversation began:
  its instructions and its first turn. OpenRouter keeps a conversation on one
  provider the same way.

A request that opens a conversation and names no session has nothing to stay
with, so traffic made of single requests keeps the split the weights give it.
"""

import hashlib
import json
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from typing import Any, Protocol, runtime_checkable

# As long as the longest prompt cache lives (Anthropic's extended cache; OpenAI's and DashScope's are shorter).
DEFAULT_AFFINITY_SECONDS = 3600.0
# Conversations remembered in one process; those answered longest ago go first.
_CAPACITY = 100_000
# How often at most a conversation that stays where it is renews its shared record.
_SHARE_EVERY_SECONDS = 60.0
_SYSTEM_ROLES = ("system", "developer")


@runtime_checkable
class SharedAffinity(Protocol):
    """Where the processes of one deployment of the gateway tell each other."""

    async def get(self, key: str) -> str | None: ...

    async def put(self, key: str, model_id: str, seconds: float) -> None: ...


def _digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:32]


def _opening(payload: Mapping[str, Any]) -> str | None:
    """How a conversation that is already under way began, or ``None`` for a request that begins one."""
    messages = payload.get("messages")
    if isinstance(messages, list):
        turns = [message for message in messages if not (isinstance(message, dict) and message.get("role") in _SYSTEM_ROLES)]
        if len(turns) < 2:
            return None
        preamble = [message for message in messages if isinstance(message, dict) and message.get("role") in _SYSTEM_ROLES]
        return _digest(payload.get("system"), preamble, turns[0])
    items = payload.get("input")
    if isinstance(items, list) and len(items) > 1:
        # The Responses API: instructions, then the items of the conversation so far.
        return _digest(payload.get("instructions"), items[0])
    return None


def conversation_key(*, tenant_id: str, key_id: str, model: str, session_id: str | None, payload: Mapping[str, Any]) -> str | None:
    """A name for the conversation a request belongs to, or ``None`` when nothing says which.

    The caller's key and the name called are part of it: a conversation is
    one caller's exchange with one model, and two callers that happen to open
    alike are not sent to one deployment for it.
    """
    cache_key = payload.get("prompt_cache_key")
    if session_id:
        marker = f"s:{session_id}"
    elif isinstance(cache_key, str) and cache_key:
        marker = f"k:{cache_key}"
    else:
        opening = _opening(payload)
        if opening is None:
            return None
        marker = f"o:{opening}"
    return _digest(tenant_id, key_id, model, marker)


class Affinity:
    """Remembers which deployment answered each conversation last.

    ``seconds`` is how long a conversation is remembered after its last
    answer; 0 turns the whole thing off. With ``shared``, the other processes
    of the data plane find the same deployment.
    """

    def __init__(self, *, seconds: float = DEFAULT_AFFINITY_SECONDS, shared: SharedAffinity | None = None, capacity: int = _CAPACITY, clock: Callable[[], float] = time.monotonic) -> None:
        self._seconds = float(seconds)
        self._shared = shared
        self._capacity = capacity
        self._clock = clock
        # key -> (deployment, forgotten at, shared at)
        self._known: OrderedDict[str, tuple[str, float, float]] = OrderedDict()

    @property
    def enabled(self) -> bool:
        return self._seconds > 0

    async def preferred(self, key: str) -> str | None:
        """The deployment that answered this conversation last, if it is still remembered."""
        if not self.enabled:
            return None
        now = self._clock()
        known = self._known.get(key)
        if known is not None:
            if known[1] > now:
                return known[0]
            del self._known[key]
        if self._shared is None:
            return None
        model_id = await self._shared.get(key)
        if model_id:
            # Another process answered it; how long ago is not known here, so it is kept for a full term.
            self._keep(key, model_id, now, shared_at=now)
        return model_id or None

    async def remember(self, key: str, model_id: str) -> None:
        """This deployment just answered the conversation."""
        if not self.enabled:
            return
        now = self._clock()
        known = self._known.get(key)
        moved = known is None or known[0] != model_id
        shared_at = known[2] if known is not None and not moved else float("-inf")
        share = self._shared is not None and now - shared_at >= min(_SHARE_EVERY_SECONDS, self._seconds / 4)
        self._keep(key, model_id, now, shared_at=now if share else shared_at)
        if share and self._shared is not None:
            await self._shared.put(key, model_id, self._seconds)

    def _keep(self, key: str, model_id: str, now: float, *, shared_at: float) -> None:
        self._known[key] = (model_id, now + self._seconds, shared_at)
        self._known.move_to_end(key)
        while len(self._known) > self._capacity:
            self._known.popitem(last=False)
