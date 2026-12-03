"""Keeps a call from going through the same deployment twice.

A registered connection may point at the gateway itself: the address of the
data plane with one of its own keys, for example to let another part of the
system call models through it. Its models are then deployments of the gateway
like any other, and a call routed to one comes straight back in. If the router
picks that deployment again, the call nests without end, each level holding a
caller connection and an upstream connection.

So every upstream request names the deployments the call has been sent to, in
``VISITED_HEADER``, and a request that arrives with the header is not routed
to any of them again. It is the idea of ``Via`` (RFC 9110) and ``CDN-Loop``
(RFC 8586). A model service that is not this gateway ignores the header; what
it sees is a digest, not the id of a registered model.
"""

import hashlib
import re
from collections.abc import Mapping

VISITED_HEADER = "x-multirag-gateway-visited"
# A chain cannot be longer than the deployments it passes, and nobody registers this many gateways in a row.
_MAX_MARKS = 32
_MARK = re.compile(r"[0-9a-f]{16}")


def mark(model_id: str) -> str:
    """What stands for a deployment in the header: the same in every data plane process, and not its id."""
    return hashlib.sha256(model_id.encode()).hexdigest()[:16]


def visited(headers: Mapping[str, str]) -> frozenset[str] | None:
    """The marks of the deployments this call already went through; ``None`` when there are more than a chain can have."""
    marks = [item.strip() for item in headers.get(VISITED_HEADER, "").split(",") if item.strip()]
    if len(marks) > _MAX_MARKS:
        return None
    return frozenset(item for item in marks if _MARK.fullmatch(item))


def visiting(headers: Mapping[str, str], model_id: str) -> str:
    """The header for a request to this deployment: what the call went through before, and this one."""
    before = visited(headers) or frozenset()
    return ",".join(sorted(before | {mark(model_id)}))
