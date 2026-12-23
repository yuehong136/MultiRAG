"""Live transcription: a transcription session of OpenAI's Realtime API, relayed over WebSocket.

A caller connects to ``/v1/realtime?intent=transcription``, as it would to
OpenAI, names a model in ``session.update`` and sends audio as it is spoken;
the text comes back while the speaker goes on. The gateway passes the events
of both sides on as they are, with one change: in the caller's
``session.update`` the public model name becomes the upstream model name.

What OpenAI's API leads to here (each measured against the live service on
2026-12-24):

- The model is named inside the session, not in the address, and OpenAI
  refuses an address that names one. So the gateway greets the caller itself,
  holds its events until one names the model, and only then knows whom to
  call. A caller may also name the model in the address (``&model=``), which
  OpenAI's Node SDK always does; its session then opens at the service at once.
- A session keeps the model it began with. Naming another one is answered
  with an ``error`` event and never reaches the service: the key's permission,
  the price and the limits were settled for the first.
- Usage is reported when a piece of audio is committed, as time or as tokens,
  while a live model sends its text before that. When a caller leaves with
  text it was sent and never committed, the gateway commits it, so that the
  service says what it cost.
- A refusal is an ``error`` event followed by a close with a code of its own:
  3000 for a rejected key, 4000 for any other refused request.

Neither side can keep a session by standing still: whoever takes nothing for
as long as a silent stream may last is treated as gone, and a connection that
does not close when asked is cut.
"""

import asyncio
import contextlib
import dataclasses
import json
import logging
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

from api.model_gateway import errors
from api.model_gateway.errors import GatewayError
from api.model_gateway.usage import UNAVAILABLE, Usage, transcription_usage_from_payload, transcriptions_together

logger = logging.getLogger(__name__)

TRANSCRIPTION = "transcription"
# Browsers cannot set headers on a WebSocket, so OpenAI takes the key as one of the subprotocols offered, and answers with this one.
_SUBPROTOCOL = "realtime"
_KEY_SUBPROTOCOL = "openai-insecure-api-key."
# How OpenAI closes a session whose key it does not accept, and one it refused for any other reason.
CLOSE_UNAUTHENTICATED = 3000
CLOSE_REFUSED = 4000
_CLOSE_INTERNAL = 1011
_MAX_REASON_BYTES = 123
# OpenAI takes at most 15 MiB of audio in one event.
_MAX_EVENT_BYTES = 16 << 20
# What a caller may send, and how long it may take, before it names the model.
_MAX_HELD_CHARACTERS = 1 << 20
NAMING_SECONDS = 60.0
# How long the service may take to say what the last of a session cost, once the caller has left.
SETTLE_SECONDS = 5.0
# How long either side may take to hear that the session is over before its connection is cut.
CLOSE_SECONDS = 5.0

_UPDATE = "session.update"
_COMMIT = "input_audio_buffer.commit"
_NOTHING_TO_COMMIT = "input_audio_buffer_commit_empty"


class CallerGone(Exception):
    """The caller's side of the session is closed, or takes nothing any more."""


class ServiceStalled(Exception):
    """The service has stopped taking what it is sent."""


@dataclass(frozen=True, slots=True)
class Event:
    """One of the caller's events: as it came, and what it says."""

    text: str
    said: dict[str, Any]

    @property
    def kind(self) -> Any:
        return self.said.get("type")


def error_event(error: GatewayError, *, answering: Any = None) -> str:
    """A refusal as the event OpenAI sends; ``answering`` is the id the caller gave the refused event."""
    detail = {"type": error.error_type, "code": error.code, "message": error.message, "param": error.param, **error.extra, "event_id": answering if isinstance(answering, str) else None}
    # Escaped: half of an emoji, which JSON can carry and UTF-8 cannot, may stand in anything a caller wrote.
    return json.dumps({"type": "error", "event_id": f"event_{uuid.uuid4().hex}", "error": detail})


def _close_code(error: GatewayError) -> int:
    if error.status_code == 401:
        return CLOSE_UNAUTHENTICATED
    return CLOSE_REFUSED if error.status_code < 500 else _CLOSE_INTERNAL


def _reason(text: str) -> str:
    return text.encode("utf-8", "replace")[:_MAX_REASON_BYTES].decode("utf-8", "ignore")


def _may_send(code: int | None) -> bool:
    """Whether a close code may be written into a close frame; 1005, 1006 and 1015 only say how a connection ended."""
    return code is not None and (3000 <= code < 5000 or (1000 <= code <= 1014 and code not in (1004, 1005, 1006)))


class CallerSocket:
    """The caller's side of a session."""

    def __init__(self, websocket: WebSocket) -> None:
        self._socket = websocket
        self._offered: Sequence[str] = websocket.scope.get("subprotocols") or ()

    @property
    def headers(self) -> Mapping[str, str]:
        return self._socket.headers

    @property
    def query(self) -> Mapping[str, str]:
        return self._socket.query_params

    @property
    def address(self) -> str | None:
        return self._socket.client.host if self._socket.client else None

    @property
    def credential(self) -> str | None:
        """The caller's key as an ``Authorization`` value, wherever a client can put it."""
        if authorization := self.headers.get("authorization"):
            return authorization
        key = self.headers.get("x-api-key") or next((item.removeprefix(_KEY_SUBPROTOCOL) for item in self._offered if item.startswith(_KEY_SUBPROTOCOL)), "")
        return f"Bearer {key}" if key else None

    async def accept(self, headers: Mapping[str, str]) -> None:
        # The key is offered as a subprotocol and must not be sent back as the one chosen.
        chosen = _SUBPROTOCOL if _SUBPROTOCOL in self._offered else None
        try:
            await self._socket.accept(subprotocol=chosen, headers=[(name.encode("latin-1"), value.encode("latin-1")) for name, value in headers.items()])
        except (WebSocketDisconnect, RuntimeError):
            raise CallerGone from None

    async def receive(self) -> Event:
        """The caller's next event. What is not one is answered here and never reaches the service.

        Only text the gateway could read is passed on: the service must not find a model name where the gateway found none.
        """
        while True:
            try:
                message = await self._socket.receive()
            except (WebSocketDisconnect, RuntimeError):
                raise CallerGone from None
            if message["type"] == "websocket.disconnect":
                raise CallerGone
            text = message.get("text")
            if text is None:
                await self.refuse_event(errors.invalid_request("Send events as text messages; audio goes into input_audio_buffer.append as base64.", code="invalid_event"))
                continue
            try:
                said = json.loads(text)
            except (ValueError, RecursionError):
                said = None
            if isinstance(said, dict):
                return Event(text, said)
            await self.refuse_event(errors.invalid_request("The event is not a JSON object.", code="invalid_json"))

    async def send(self, message: str | bytes) -> None:
        try:
            await (self._socket.send_text(message) if isinstance(message, str) else self._socket.send_bytes(message))
        except (WebSocketDisconnect, RuntimeError):
            raise CallerGone from None

    async def refuse_event(self, error: GatewayError, event: Event | None = None) -> None:
        """Answer one event with an error; the session goes on."""
        await self.send(error_event(error, answering=event.said.get("event_id") if event is not None else None))

    async def close(self, code: int, reason: str = "") -> None:
        """Say goodbye. A caller that does not take it is left to the server, which cuts it off (see ``overload``)."""
        with contextlib.suppress(WebSocketDisconnect, RuntimeError, TimeoutError):
            async with asyncio.timeout(CLOSE_SECONDS):
                await self._socket.close(code, _reason(reason))

    async def refuse(self, error: GatewayError) -> None:
        """End the session the way OpenAI refuses one: with the error, then a close that names it."""
        with contextlib.suppress(CallerGone, TimeoutError):
            async with asyncio.timeout(CLOSE_SECONDS):
                await self.send(error_event(error))
        await self.close(_close_code(error), f"{error.error_type}.{error.code}")


def greeting() -> str:
    """What the caller is told before the service of its session is known: OpenAI's first event, without what only the service can say."""
    session = {"type": TRANSCRIPTION, "object": "realtime.transcription_session", "id": f"sess_{uuid.uuid4().hex}"}
    return json.dumps({"type": "session.created", "event_id": f"event_{uuid.uuid4().hex}", "session": session})


def _transcription_of(event: Event) -> dict[str, Any] | None:
    """What a ``session.update`` says of the transcription, the part of it that names the model."""
    found: Any = event.said if event.kind == _UPDATE else None
    for name in ("session", "audio", "input", "transcription"):
        found = found.get(name) if isinstance(found, dict) else None
    return found if isinstance(found, dict) else None


async def naming(caller: CallerSocket) -> tuple[str, list[Event]]:
    """Read the caller's events until one names the model; returns the name and the events, that one last."""
    held: list[Event] = []
    size = 0
    missing = errors.invalid_request(
        "Name the model of the session: send session.update with session.audio.input.transcription.model.", param="session.audio.input.transcription.model", code="missing_model"
    )
    try:
        async with asyncio.timeout(NAMING_SECONDS):
            while True:
                event = await caller.receive()
                held.append(event)
                size += len(event.text)
                named = (_transcription_of(event) or {}).get("model")
                if isinstance(named, str) and named.strip():
                    return named, held
                if size > _MAX_HELD_CHARACTERS:
                    raise missing
    except TimeoutError:
        raise missing from None


async def listening(caller: CallerSocket, held: list[Event]) -> None:
    """Keep what the caller says while its session is being opened, until that is too much to hold.

    Raises ``CallerGone`` when the caller gives up meanwhile, which only reading from it can tell.
    """
    size = sum(len(event.text) for event in held)
    while size <= _MAX_HELD_CHARACTERS:
        event = await caller.receive()
        held.append(event)
        size += len(event.text)


async def hang_up(service: ClientConnection) -> None:
    """Close a connection to a service. One that does not take the farewell is cut, or it would be waited for without end."""
    try:
        async with asyncio.timeout(CLOSE_SECONDS):
            await service.close()
    except TimeoutError:
        service.transport.abort()


class _Connect(connect):
    """``connect`` without redirects: the provider's key goes to the address it was stored with and nowhere else."""

    def process_redirect(self, exc: Exception) -> Exception | str:
        return exc


class ServiceRefused(Exception):
    """The model's service did not open the session. ``status_code`` is its HTTP answer, or the one its error event amounts to."""

    def __init__(self, status_code: int, body: str = "") -> None:
        super().__init__(status_code)
        self.status_code = status_code
        self.body = body

    def as_error(self) -> GatewayError:
        """The refusal as the caller is told it, worded as for any other call."""
        if self.status_code in (401, 403):
            return errors.upstream_auth_error()
        if self.status_code >= 500 or self.status_code < 400:
            return errors.upstream_error(self.status_code)
        found = _error_of(self.body) or {}
        message, kind, code = (found.get(name) for name in ("message", "type", "code"))
        return GatewayError(
            self.status_code,
            str(message or f"The model service refused the session with status {self.status_code}."),
            error_type=str(kind or "upstream_rejected"),
            code=str(code or "upstream_rejected"),
        )


def _error_of(text: str | bytes) -> dict[str, Any] | None:
    try:
        error = json.loads(text).get("error")
    except (ValueError, AttributeError, RecursionError):
        return None
    return error if isinstance(error, dict) else None


def _status_of(error: Mapping[str, Any]) -> int:
    """The HTTP status OpenAI gives the same error on its other endpoints; an event carries none."""
    said = {str(error.get("type")), str(error.get("code"))}
    if said & {"invalid_api_key", "authentication_error"}:
        return 401
    if said & {"permission_error", "permission_denied"}:
        return 403
    if said & {"rate_limit_exceeded", "rate_limit_error", "insufficient_quota"}:
        return 429
    if said & {"model_not_found"}:
        return 404
    return 502 if said & {"server_error", "api_error", "internal_error"} else 400


def kind_of(message: str | bytes) -> str | None:
    """The type of one of the service's events."""
    try:
        event = json.loads(message)
    except (ValueError, RecursionError):
        return None
    return str(event.get("type")) if isinstance(event, dict) else None


def refusal_status(message: str | bytes) -> int | None:
    """The status an ``error`` event of the service amounts to; ``None`` for any other event."""
    error = _error_of(message) if kind_of(message) == "error" else None
    return _status_of(error) if error is not None else None


async def open_session(url: str, headers: Mapping[str, str], *, connect_seconds: float, answer_seconds: float) -> tuple[ClientConnection, str]:
    """Connect to a service and wait for the event that says the session exists.

    OpenAI accepts the connection before it looks at the key, so only this event tells that the service took the call.
    Raises ``ServiceRefused`` when it did not, and a ``GatewayError`` when it could not be reached or did not answer.
    """
    try:
        # A session is text and base64 both ways; compressing it costs the event loop more than it saves.
        connection = await _Connect(url, additional_headers=dict(headers), open_timeout=connect_seconds, compression=None, max_size=_MAX_EVENT_BYTES, user_agent_header=None)
    except InvalidStatus as refused:
        raise ServiceRefused(refused.response.status_code, (refused.response.body or b"").decode("utf-8", "replace")) from None
    except TimeoutError:
        raise errors.upstream_timeout() from None
    except (OSError, WebSocketException):
        raise errors.upstream_unreachable() from None
    try:
        async with asyncio.timeout(answer_seconds):
            first = await connection.recv(decode=True)
        refused_as = refusal_status(first)
        if refused_as is not None:
            raise ServiceRefused(refused_as, first)
        return connection, first
    except BaseException as problem:
        await hang_up(connection)
        if isinstance(problem, TimeoutError):
            raise errors.upstream_timeout() from None
        if isinstance(problem, ConnectionClosed):
            raise ServiceRefused(401 if connection.close_code == CLOSE_UNAUTHENTICATED else 502) from None
        raise


@dataclass(slots=True)
class Ledger:
    """What a session has had transcribed, and what the service has said of its cost."""

    usage: Usage = field(default=UNAVAILABLE)
    # Whether a piece of audio was finished without a word about its cost.
    _unpriced: bool = False
    # Commits the service has not confirmed yet.
    _commits: int = 0
    # Pieces of audio that were committed and whose transcription is not finished.
    _open: set[str] = field(default_factory=set)
    # Pieces whose text the caller was sent before they were committed.
    _uncommitted: set[str] = field(default_factory=set)

    def sent(self, kind: Any) -> None:
        if kind == _COMMIT:
            self._commits += 1

    def received(self, event: Mapping[str, Any]) -> None:
        kind, item = event.get("type"), str(event.get("item_id"))
        if kind == "input_audio_buffer.committed":
            self._commits = max(self._commits - 1, 0)
            self._uncommitted.discard(item)
            self._open.add(item)
        elif kind == "input_audio_buffer.cleared":
            self._uncommitted.clear()
        elif kind == "conversation.item.input_audio_transcription.delta":
            if item not in self._open:
                self._uncommitted.add(item)
        elif kind in ("conversation.item.input_audio_transcription.completed", "conversation.item.input_audio_transcription.failed"):
            self._open.discard(item)
            self._uncommitted.discard(item)
            usage = transcription_usage_from_payload(event)
            self._unpriced = self._unpriced or usage.source == UNAVAILABLE.source
            self.usage = transcriptions_together(self.usage, usage)
        elif kind == "error":
            error = event.get("error")
            if isinstance(error, dict) and error.get("code") == _NOTHING_TO_COMMIT:
                self._commits = max(self._commits - 1, 0)
                self._uncommitted.clear()

    @property
    def uncommitted(self) -> bool:
        """Whether text was sent for audio that no commit covers; one that is still unanswered may."""
        return bool(self._uncommitted) and not self._commits

    @property
    def settled(self) -> bool:
        return not self._commits and not self._open and not self._uncommitted

    @property
    def account(self) -> Usage:
        """The usage to log. What is known is charged; when it is not all, the log and the daily sums say so."""
        if self.settled and not self._unpriced:
            return self.usage
        return dataclasses.replace(self.usage, source=UNAVAILABLE.source)


@dataclass(frozen=True, slots=True)
class Ending:
    """How a session ended when that was not the caller's doing: what the request log says of it."""

    error_type: str | None = None
    error_code: str | None = None


class LiveSession:
    """Carries the events of one session between the caller and the service until either leaves.

    ``patience`` is how many seconds either side may go without taking what it is sent.
    """

    def __init__(self, caller: CallerSocket, service: ClientConnection, *, model: str, upstream_name: str, patience: float) -> None:
        self.ledger = Ledger()
        self._caller = caller
        self._service = service
        self._model = model
        self._upstream_name = upstream_name
        self._patience = patience
        # The code of the last error the service sent; it names the reason when the service then closes.
        self._last_error: str | None = None

    async def run(self, held: Sequence[Event], deadline: float) -> Ending:
        """Send what the caller already said, then relay until the session ends or ``deadline`` (monotonic) has come."""
        receiving = asyncio.create_task(self._from_service())
        sending = asyncio.create_task(self._from_caller(held))
        try:
            await asyncio.wait({sending, receiving}, timeout=max(deadline - time.monotonic(), 0.0), return_when=asyncio.FIRST_COMPLETED)
            if sending.done() and not receiving.done() and isinstance(sending.exception(), ConnectionClosed):
                # The service hung up; what it said before that is still on its way to the caller.
                await asyncio.wait({receiving}, timeout=self._patience)
            service_left = receiving.done() and receiving.exception() is None
            problems = [problem for task in (receiving, sending) if task.done() and (problem := task.exception()) is not None]
        finally:
            for task in (sending, receiving):
                task.cancel()
            await asyncio.gather(sending, receiving, return_exceptions=True)
        if service_left or any(isinstance(problem, ConnectionClosed) for problem in problems):
            return await self._service_left()
        if any(isinstance(problem, CallerGone) for problem in problems):
            await self._settle()
            return Ending()
        if any(isinstance(problem, ServiceStalled) for problem in problems):
            stalled = errors.upstream_timeout()
            await self._caller.refuse(stalled)
            return Ending(stalled.error_type, stalled.code)
        last_words = await self._settle()
        if problems:
            # A fault of the gateway's own; what was transcribed is accounted for all the same.
            raise problems[0]
        with contextlib.suppress(CallerGone, TimeoutError):
            async with asyncio.timeout(CLOSE_SECONDS):
                for message in last_words:
                    await self._caller.send(message)
        await self._caller.refuse(errors.invalid_request("The session reached the longest time this gateway keeps one open.", code="session_expired"))
        return Ending("upstream_error", "upstream_timeout")

    async def _from_caller(self, held: Sequence[Event]) -> None:
        for event in held:
            await self._pass_on(event)
        while True:
            await self._pass_on(await self._caller.receive())

    async def _pass_on(self, event: Event) -> None:
        try:
            text = self._worded(event)
        except GatewayError as error:
            await self._caller.refuse_event(error, event)
            return
        self.ledger.sent(event.kind)
        try:
            async with asyncio.timeout(self._patience):
                await self._service.send(text)
        except TimeoutError:
            raise ServiceStalled from None

    def _worded(self, event: Event) -> str:
        """An event as the service gets it: the model of a ``session.update`` under the service's own name for it."""
        transcription = _transcription_of(event)
        if transcription is None:
            return event.text
        named = transcription.get("model", self._model)
        if named != self._model:
            message = f"This session transcribes with the model '{self._model}'. Open another session to use '{named}'."
            raise errors.invalid_request(message, param="session.audio.input.transcription.model", code="session_model_fixed")
        transcription["model"] = self._upstream_name
        # Escaped, as in ``error_event``: a prompt cut in the middle of an emoji is still JSON.
        return json.dumps(event.said)

    async def _from_service(self) -> None:
        """Read the service until it closes the session. A caller that takes nothing any more ends this with ``CallerGone``."""
        with contextlib.suppress(ConnectionClosed):
            async for message in self._service:
                self._note(message)
                try:
                    async with asyncio.timeout(self._patience):
                        await self._caller.send(message)
                except TimeoutError:
                    raise CallerGone from None

    def _note(self, message: str | bytes) -> None:
        try:
            event = json.loads(message)
        except (ValueError, RecursionError):
            return
        if not isinstance(event, dict):
            return
        self.ledger.received(event)
        error = event.get("error") if event.get("type") == "error" else None
        if isinstance(error, dict):
            self._last_error = str(error.get("code") or error.get("type") or "")[:64] or None

    async def _settle(self) -> list[str | bytes]:
        """Have the service say what the last of the session cost; returns what else it said meanwhile."""
        said: list[str | bytes] = []
        with contextlib.suppress(TimeoutError, ConnectionClosed):
            async with asyncio.timeout(SETTLE_SECONDS):
                while not self.ledger.settled:
                    if self.ledger.uncommitted:
                        self.ledger.sent(_COMMIT)
                        await self._service.send(json.dumps({"type": _COMMIT}))
                    message = await self._service.recv()
                    self._note(message)
                    said.append(message)
        return said

    async def _service_left(self) -> Ending:
        """The service ended the session: the caller is told as the service said it, and the log says why."""
        code, reason = self._service.close_code, self._service.close_reason or ""
        if code is None or code in (1001, 1006, 1011, 1012, 1013, 1014, 1015):
            broken = errors.upstream_closed()
            await self._caller.refuse(broken)
            return Ending(broken.error_type, broken.code)
        await self._caller.close(code if _may_send(code) else 1000, reason)
        # 1000 is an ordinary end and 1005 one without a reason; every other code names something that went wrong.
        return Ending() if code in (1000, 1005) else Ending("upstream_rejected", self._last_error or f"closed_{code}")
