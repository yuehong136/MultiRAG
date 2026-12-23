"""OpenAI-shaped errors returned by the gateway data plane.

Clients retry what looks passing. The OpenAI and Anthropic SDKs, and Claude Code with them, ask ten times
over some minutes before a 401, a spent quota or a 5xx reaches the person waiting. ``x-should-retry: false``
is those SDKs' own header for "asking again will not help": every refusal that only a change of the request,
the key or the gateway's settings can cure carries it. What may pass by itself (a rate limit, an upstream
that failed or could not be reached) does not, and names its wait in ``retry-after`` where it knows one.
"""

from datetime import datetime, timedelta
from typing import Any

# Read by the OpenAI and Anthropic SDKs before their own rules about which statuses to retry.
FINAL = {"x-should-retry": "false"}


class GatewayError(Exception):
    """A request outcome that maps to one HTTP status and one error body.

    ``extra`` holds what a client reads from the error object beyond OpenAI's four fields.
    """

    def __init__(self, status_code: int, message: str, *, error_type: str, code: str, param: str | None = None, headers: dict[str, str] | None = None, extra: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.error_type = error_type
        self.code = code
        self.param = param
        self.headers = dict(headers or {})
        self.extra = dict(extra or {})

    def body(self) -> dict[str, Any]:
        return {"error": {"message": self.message, "type": self.error_type, "param": self.param, "code": self.code, **self.extra}}


def invalid_api_key() -> GatewayError:
    return GatewayError(401, "Incorrect API key provided.", error_type="invalid_request_error", code="invalid_api_key", headers=FINAL)


def api_key_disabled() -> GatewayError:
    return GatewayError(401, "This API key has been disabled or revoked.", error_type="invalid_request_error", code="api_key_disabled", headers=FINAL)


def api_key_expired() -> GatewayError:
    return GatewayError(401, "This API key has expired.", error_type="invalid_request_error", code="api_key_expired", headers=FINAL)


def invalid_request(message: str, *, param: str | None = None, code: str = "invalid_request") -> GatewayError:
    return GatewayError(400, message, error_type="invalid_request_error", code=code, param=param, headers=FINAL)


def request_too_large(limit: int) -> GatewayError:
    return GatewayError(413, f"Request body exceeds the {limit} byte limit.", error_type="invalid_request_error", code="request_too_large", headers=FINAL)


def unsupported_media_type(expected: str) -> GatewayError:
    return GatewayError(415, f"This endpoint takes a {expected} request body.", error_type="invalid_request_error", code="unsupported_media_type", headers=FINAL)


def model_not_allowed(model: str) -> GatewayError:
    message = f"This API key is not allowed to use the model '{model}'. The key's owner can add the model to it; GET /v1/models lists what it may call now."
    return GatewayError(403, message, error_type="invalid_request_error", code="model_not_allowed", param="model", headers=FINAL)


def model_not_found(model: str) -> GatewayError:
    message = f"The model '{model}' does not exist or is not open on this gateway. GET /v1/models lists the models this key can call."
    return GatewayError(404, message, error_type="invalid_request_error", code="model_not_found", param="model", headers=FINAL)


def model_unavailable(model: str) -> GatewayError:
    """The model is registered but switched off, or its provider cannot be relayed.

    A matter of settings, not of load, so it is not a 503: clients take that
    for an overloaded service and keep asking (Claude Code ten times over two
    and a half minutes, whatever the headers say). To the caller it is a model
    it cannot have, and 404 is what clients treat as exactly that.
    """
    message = f"The model '{model}' is not available on this gateway: it is switched off or its provider is not supported. GET /v1/models lists the models this key can call."
    return GatewayError(404, message, error_type="invalid_request_error", code="model_unavailable", param="model", headers=FINAL)


def compaction_unavailable(model: str) -> GatewayError:
    """The model's service offers the Responses API without ``/responses/compact``."""
    message = f"The model '{model}' cannot compact a conversation: its service does not offer POST /responses/compact. Shorten the input yourself, or use a model whose service does."
    return GatewayError(400, message, error_type="invalid_request_error", code="compaction_unavailable", param="model", headers=FINAL)


def upstream_auth_error() -> GatewayError:
    """The gateway's own credential was rejected upstream; the caller's key is fine."""
    message = "The model service rejected the gateway's own credentials for it. Your API key is fine; the gateway's administrator has to renew the provider's key."
    return GatewayError(502, message, error_type="upstream_error", code="upstream_auth_error", headers=FINAL)


def upstream_error(status_code: int) -> GatewayError:
    return GatewayError(502, f"The model service failed with status {status_code}.", error_type="upstream_error", code="upstream_error")


def upstream_unreachable() -> GatewayError:
    return GatewayError(502, "The model service could not be reached.", error_type="upstream_error", code="upstream_unreachable")


def upstream_timeout() -> GatewayError:
    return GatewayError(504, "The model service did not respond in time.", error_type="upstream_error", code="upstream_timeout")


def upstream_closed() -> GatewayError:
    """A live session the service broke off; its text so far reached the caller."""
    return GatewayError(502, "The model service ended the session unexpectedly.", error_type="upstream_error", code="upstream_stream_error")


def rate_limit_exceeded(subject: str, unit: str, limit: int, retry_after: int, *, remaining: int = 0) -> GatewayError:
    """A per-minute limit on requests, images or tokens is reached until the window ends."""
    headers = {"retry-after": str(retry_after), f"x-ratelimit-limit-{unit}": str(limit), f"x-ratelimit-remaining-{unit}": str(remaining)}
    return GatewayError(429, f"Rate limit reached for {subject}: {limit} {unit} per minute.", error_type=unit, code="rate_limit_exceeded", headers=headers)


def concurrency_limit_exceeded(subject: str, limit: int) -> GatewayError:
    return GatewayError(429, f"Too many concurrent requests for {subject}: the limit is {limit}.", error_type="requests", code="concurrency_limit_exceeded", headers={"retry-after": "1"})


def _wait(delta: timedelta) -> str:
    """A wait as its two largest units: "2 h 17 min", "3 d 4 h", "40 min"."""
    minutes = max(int(delta.total_seconds() + 59) // 60, 1)
    days, hours, minutes = minutes // 1440, minutes % 1440 // 60, minutes % 60
    parts = [f"{value} {unit}" for value, unit in ((days, "d"), (hours, "h"), (minutes, "min")) if value]
    return " ".join(parts[:2])


def insufficient_quota(allowance: str, window: str, resets_at: datetime | None = None, now: datetime | None = None) -> GatewayError:
    """The key's quota for the window is spent; asking again before it starts over cannot help.

    ``allowance`` is what the quota allows, in words: "20000 tokens", or "$50.00" for a budget.

    The message is what Claude Code shows as it is, so it says when to come back, as a wait and as a time.
    Codex shows none of it: from the type ``usage_limit_reached`` and ``resets_at`` it words the same thing
    itself, where OpenAI's own type for a spent quota gets "check your plan and billing details". The code
    is OpenAI's, which is what callers of its SDKs look at.
    """
    message = f"This API key has used its quota of {allowance} {'every 5 hours' if window == '5h' else f'for the current {window}'}."
    extra: dict[str, Any] = {}
    if resets_at is not None:
        wait = f"in {_wait(resets_at - now)}, " if now is not None and resets_at > now else ""
        message += f" The quota starts over {wait}at {resets_at:%Y-%m-%d %H:%M} UTC."
        extra["resets_at"] = int(resets_at.timestamp())
    return GatewayError(429, message, error_type="usage_limit_reached", code="insufficient_quota", headers=FINAL, extra=extra)


def loop_detected(model: str) -> GatewayError:
    """Every deployment of the name already carried this call; the gateway is its own upstream."""
    return GatewayError(
        508,
        f"The model '{model}' is served by a connection that points back at this gateway, and no other deployment is left to answer.",
        error_type="server_error",
        code="loop_detected",
        param="model",
    )


def gateway_overloaded(limit: int) -> GatewayError:
    """The process holds as many caller connections as it may; the caller should come back shortly."""
    return GatewayError(503, f"The gateway is at its limit of {limit} connections. Try again shortly.", error_type="server_error", code="gateway_overloaded", headers={"retry-after": "1"})


def not_found() -> GatewayError:
    return GatewayError(404, "Unknown request URL.", error_type="invalid_request_error", code="not_found", headers=FINAL)


def method_not_allowed() -> GatewayError:
    return GatewayError(405, "Method not allowed for this URL.", error_type="invalid_request_error", code="method_not_allowed", headers=FINAL)


def internal_error() -> GatewayError:
    return GatewayError(500, "The gateway failed to process the request.", error_type="server_error", code="internal_error")
