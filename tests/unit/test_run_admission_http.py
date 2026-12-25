"""H0-05.1 ingress only. Isolated ASGI, synthetic identities, no database or network."""

from __future__ import annotations

import json
import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from unittest.mock import AsyncMock, Mock

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import get_async_db
from api.run_platform.access import Access
from api.run_platform.commands import Refused, Rejection
from api.run_platform.http import create_admission_app
from api.run_platform.live import Live
from api.run_platform.tickets import KeyMaterial, Keyring

_ROOT = "/api/v2/runs"
_ACTOR = "tenant:admission-private:actor"
_AUTH = ("Authorization", "Bearer synthetic.session")
_JSON = ("Content-Type", "application/json")
_CANCEL = b'{"reason_code":"user_requested"}'
_RETRY = b'{"operation":"retry"}'
_BIND = b'{"operation":"cancel","run_id":"run1"}'
_CREATE = b'{"operation":"message","history_revision":0,"target":{"type":"multirag.canvas","mode":"draft","id":"canvas1"},"input":{"parts":[{"type":"text","text":"admission-private"}]}}'
_ANSWER = b'{"interaction_id":"wait1","revision":1,"response":{"UserFillUp:first":{"approved":false}}}'
_REF = ("Run-Request-Ref", "request1")
_OP = ("Run-Operation", "cancel")
_INVALID = "RUN_REQUEST_INVALID"


@dataclass(repr=False)
class _Ingress:
    client: TestClient
    db: AsyncMock
    authenticate: AsyncMock
    ring: Keyring
    key: str
    ticket: str

    def check(self, response: Response, status: int = 400, code: str = _INVALID) -> str:
        assert response.status_code == status
        assert response.headers.get("cache-control") == "no-store"
        assert "location" not in response.headers
        assert "access-control-allow-origin" not in response.headers
        assert "access-control-allow-credentials" not in response.headers
        if status == 401:
            assert response.headers.get("www-authenticate") == "Bearer"
        wire = response.text + str(response.headers)
        assert all(value not in wire for value in (self.key, self.ticket, "synthetic.session", "admission-private", _ROOT))
        # Invalid input and failed authentication may never commit a business change.
        self.db.add.assert_not_called()
        self.db.flush.assert_not_awaited()
        self.db.commit.assert_not_awaited()
        error = Rejection.model_validate(response.json()).error
        assert error.code == code
        assert error.trace_id and error.details == {}
        return error.trace_id

    def post(self, suffix: str, body: bytes, *, key: str | None = None) -> Response:
        return self.client.post(_ROOT + suffix, headers=[_AUTH, _JSON, ("Idempotency-Key", key or self.key)], content=body)


@pytest.fixture
def ingress(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Ingress]:
    # This transport-only fixture supplies an authorized key. Real denial and
    # precedence are also exercised without stubs by the two-server suite.
    monkeypatch.setattr("api.run_platform.admission.require_cancel_access", AsyncMock(return_value=None))
    ring = Keyring("generation", "v1", {"v1": KeyMaterial(Fernet(Fernet.generate_key()), secrets.token_bytes(32))})
    secret, _, _ = ring.issue("a" * 32)
    ticket = ring.ticket(_ACTOR, date(2026, 12, 23))
    db = AsyncMock(spec=AsyncSession)
    authenticate = AsyncMock(return_value=Access(_ACTOR, AsyncMock(return_value=True)))

    async def session() -> AsyncSession:
        return db

    app = create_admission_app(ring, authenticate)
    app.dependency_overrides[get_async_db] = session
    with TestClient(app, raise_server_exceptions=False, follow_redirects=False) as client:
        yield _Ingress(client, db, authenticate, ring, secret, ticket)


@pytest.mark.parametrize("value", [None, "Basic synthetic.session", "Bearer", "Bearer synthetic.session extra"], ids=["missing", "scheme", "empty", "extra"])
def test_only_one_bearer_is_accepted(ingress: _Ingress, value: str | None) -> None:
    headers = {} if value is None else {"Authorization": value}
    ingress.check(ingress.client.post(_ROOT + "/reservation-tickets", headers=headers), 401, "AUTHENTICATION_REQUIRED")
    ingress.authenticate.assert_not_awaited()


@pytest.mark.parametrize(
    ("extra", "value"),
    [
        ("Cookie", "session=admission-private"),
        ("X-API-Key", "admission-private"),
        ("Proxy-Authorization", "Bearer admission-private"),
        ("X-Forwarded-Authorization", "Bearer admission-private"),
        ("X-Access-Token", "admission-private"),
        ("Origin", "https://admission-private.invalid"),
        ("Origin", "null"),
        ("Run-Request-Key", "admission-private"),
        ("Run-Unknown", "admission-private"),
        ("Idempotency_Key", "admission-private"),
        ("Run-Operation", "message"),
        ("Idempotency-Key", "admission-private"),
        ("Run-Request-Ref", "request1"),
        ("Run-Reservation", "admission-private"),
    ],
    ids=["cookie", "api-key", "proxy", "forwarded", "other-token", "origin", "opaque-origin", "unspecified", "unknown", "underscore", "operation", "key", "ref", "ticket"],
)
def test_issue_ticket_rejects_mixed_credentials_origins_and_unexpected_controls(ingress: _Ingress, extra: str, value: str) -> None:
    ingress.check(ingress.client.post(_ROOT + "/reservation-tickets", headers=[_AUTH, (extra, value)]))


_SAME = ("Sec-Fetch-Site", "same-origin")


@pytest.mark.parametrize(
    ("headers", "allowed"),
    [
        ([], True),
        ([("Origin", "http://testserver")], True),
        ([("Origin", "https://testserver")], True),
        ([_SAME, ("Origin", "http://testserver")], True),
        # A proxy that rewrites the host cannot make a browser's own judgement wrong.
        ([_SAME, ("Origin", "https://public.invalid")], True),
        ([("Sec-Fetch-Site", "cross-site"), ("Origin", "http://testserver")], False),
        ([("Sec-Fetch-Site", "same-site")], False),
        ([("Sec-Fetch-Site", "none")], False),
        ([("Origin", "http://testserver:8080")], False),
        ([("Origin", "http://testserver.evil.invalid")], False),
        ([("Origin", "null")], False),
        ([("Origin", "")], False),
        ([("Origin", "http://[broken")], False),
        ([("Origin", "http://testserver"), ("Origin", "http://testserver")], False),
        ([_SAME, _SAME], False),
        ([_SAME, ("Cookie", "session=admission-private")], False),
    ],
)
def test_only_a_page_of_this_site_may_ask(ingress: _Ingress, headers: list[tuple[str, str]], allowed: bool) -> None:
    ingress.db.scalar.side_effect = RuntimeError("reached the ledger")
    response = ingress.client.post(_ROOT + "/reservation-tickets", headers=[_AUTH, *headers])
    assert (response.status_code != 400) == allowed and ingress.authenticate.await_count == int(allowed)
    assert not [name for name in response.headers if name.startswith("access-control-")]


@pytest.mark.parametrize("combined", [False, True], ids=["second-field", "merged-value"])
@pytest.mark.parametrize("header", ["Authorization", "Idempotency-Key", "Run-Request-Ref", "Run-Operation", "Run-Reservation", "Content-Type"])
def test_duplicate_controls_even_identical_and_different_case(ingress: _Ingress, combined: bool, header: str) -> None:
    if header == "Run-Reservation":
        method, route, body, fields = "GET", "/request-keys/receipt", None, [_AUTH, ("Run-Reservation", ingress.ticket)]
    elif header in {"Run-Operation", "Run-Request-Ref"}:
        method, route, body, fields = "GET", "/receipt", None, [_AUTH, _OP, _REF]
    else:
        method, route, body, fields = "POST", "/run1:cancel", _CANCEL, [_AUTH, _JSON, ("Idempotency-Key", ingress.key)]
    index = next(i for i, pair in enumerate(fields) if pair[0] == header)
    value = fields[index][1]
    if combined:
        fields[index] = (header, f"{value}, {value}")
    else:
        fields.append((header.lower(), value))
    ingress.check(ingress.client.request(method, _ROOT + route, content=body, headers=fields))


@pytest.mark.parametrize(
    ("method", "route", "other", "body"),
    [
        ("POST", "/request-keys", [_JSON], _BIND),
        ("POST", "", [_JSON], _CREATE),
        ("POST", "/run1:cancel", [_JSON], _CANCEL),
        ("POST", "/run1:retry", [_JSON], _RETRY),
        ("POST", "/run1/interactions", [_JSON], _ANSWER),
        ("GET", "/receipt", [_OP], None),
        ("GET", "/receipt", [_REF], None),
        ("GET", "/request-keys/receipt", [], None),
        ("POST", "/request-keys/request1:abandon", [], None),
    ],
    ids=["register", "create", "cancel", "retry", "answer", "no-ref", "no-operation", "reservation", "abandon"],
)
def test_missing_control_is_not_inferred(ingress: _Ingress, method: str, route: str, other: list[tuple[str, str]], body: bytes | None) -> None:
    ingress.check(ingress.client.request(method, _ROOT + route, headers=[_AUTH, *other], content=body))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("Run-Operation", "CANCEL"),
        ("Run-Operation", "regenerate"),
        ("Run-Request-Ref", "x" * 33),
        ("Run-Request-Ref", "foo.bar"),
        ("Run-Request-Ref", "ref/extra"),
        ("Run-Reservation", "a" * 2049),
        ("Run-Reservation", "a" * 2047 + "=="),
        ("Run-Reservation", "invalid/token"),
        ("Idempotency-Key", "a" * 2049),
        ("Idempotency-Key", "a" * 2048 + "="),
        ("Idempotency-Key", "a b"),
    ],
    ids=["operation-case", "operation-unknown", "ref-length", "ref-dot", "ref-slash", "ticket-length", "ticket-padded-length", "ticket-slash", "key-length", "key-padded-length", "key-space"],
)
def test_malformed_control_values(ingress: _Ingress, field: str, value: str) -> None:
    if field == "Idempotency-Key":
        response = ingress.post("/run1:cancel", _CANCEL, key=value)
    elif field == "Run-Reservation":
        response = ingress.client.get(_ROOT + "/request-keys/receipt", headers=[_AUTH, (field, value)])
    else:
        other = _OP if field == "Run-Request-Ref" else _REF
        response = ingress.client.get(_ROOT + "/receipt", headers=[_AUTH, other, (field, value)])
    ingress.check(response)


@pytest.mark.parametrize("suffix", ["/run.1", "/admission-private%20run", "/" + "r" * 33, "/run%31"], ids=["dot", "space", "length", "encoded-id"])
def test_invalid_run_path_ids(ingress: _Ingress, suffix: str) -> None:
    ingress.check(ingress.client.get(_ROOT + suffix, headers=[_AUTH]))


@pytest.mark.parametrize("query", ["?ref=admission-private", "?access_token=admission-private", "?stream=true", "?x=1&x=1"], ids=["ref", "token", "stream", "repeated"])
def test_no_query_parameters_even_when_authenticated(ingress: _Ingress, query: str) -> None:
    ingress.check(ingress.client.get(_ROOT + "/receipt" + query, headers=[_AUTH, _REF, _OP]))


@pytest.mark.parametrize(
    "path",
    [
        "",
        "?agent_id=",
        "?agent_id=a.b",
        "?agent_id=a%31",
        "?agent_id=a&agent_id=a",
        "?agent_id=a&limit=0",
        "?agent_id=a&limit=101",
        "?agent_id=a&limit=-1",
        "?agent_id=a&limit=1_0",
        "?agent_id=a&offset=1",
        "/targets/a?agent_id=a",
        "/targets/a.b",
        "/run1/events?after=-1",
        "/run1/events?after=9007199254740992",
        "/run1/events?limit=201",
        "/run1/events?before=run1",
        "/run1/actions?after=1",
        "/run1?after=1",
        "/run1/stream?limit=1",
        "/run1/stream?access_token=admission-private",
    ],
)
def test_reads_take_only_their_own_query_parameters(ingress: _Ingress, path: str) -> None:
    ingress.check(ingress.client.get(_ROOT + path, headers=[_AUTH]))


def test_a_stream_belongs_to_an_assembled_pilot(ingress: _Ingress) -> None:
    ingress.check(ingress.client.get(_ROOT + "/run1/stream", headers=[_AUTH]), 503, "RUN_CONTROL_PLANE_UNAVAILABLE")
    ingress.check(ingress.client.get(_ROOT + "/run1/stream"), 401, "AUTHENTICATION_REQUIRED")
    ingress.authenticate.assert_not_awaited()


@pytest.mark.parametrize(
    ("query", "header", "expected"),
    [
        ("", None, 0),
        ("?after=7", None, 7),
        ("", "7", 7),
        ("?after=7", "7", 7),
        ("?after=7", "8", "CURSOR_CONFLICT"),
        ("?after=0", "8", "CURSOR_CONFLICT"),
        ("", "x", _INVALID),
        ("?after=x", None, _INVALID),
    ],
)
def test_both_ways_to_give_a_cursor_must_agree(ingress: _Ingress, query: str, header: str | None, expected: int | str) -> None:
    opened = AsyncMock(side_effect=Refused(404, "RUN_NOT_FOUND"))
    app = create_admission_app(ingress.ring, ingress.authenticate, live=Mock(spec=Live, open=opened))
    with TestClient(app, raise_server_exceptions=False) as client:
        answer = client.get(_ROOT + "/run1/stream" + query, headers=[_AUTH, *([("Last-Event-ID", header)] if header else [])])
    if isinstance(expected, str):
        ingress.check(answer, 400, expected)
        opened.assert_not_awaited()
    else:
        ingress.check(answer, 404, "RUN_NOT_FOUND")
        assert opened.await_args is not None and opened.await_args.args[:2] == ("run1", expected)


@pytest.mark.parametrize(
    ("method", "route"),
    [
        ("POST", "/reservation-tickets"),
        ("POST", "/request-keys/request1:abandon"),
        ("GET", "/receipt"),
        ("GET", "/request-keys/receipt"),
        ("GET", "/run1"),
    ],
    ids=["ticket", "abandon", "receipt", "reservation", "snapshot"],
)
def test_empty_body_routes_reject_even_one_byte(ingress: _Ingress, method: str, route: str) -> None:
    controls = {
        "/request-keys/request1:abandon": [_OP],
        "/receipt": [_REF, _OP],
        "/request-keys/receipt": [("Run-Reservation", ingress.ticket)],
    }
    ingress.check(ingress.client.request(method, _ROOT + route, headers=[_AUTH, *controls.get(route, [])], content=b" "))


@pytest.mark.parametrize("media_type", [None, "text/plain", "application/json; charset=latin-1", "application/x-www-form-urlencoded"])
def test_json_commands_require_utf8_json_media_type(ingress: _Ingress, media_type: str | None) -> None:
    fields = [_AUTH, ("Idempotency-Key", ingress.key)]
    if media_type is not None:
        fields.append(("Content-Type", media_type))
    ingress.check(ingress.client.post(_ROOT + "/run1:cancel", headers=fields, content=_CANCEL))


@pytest.mark.parametrize(
    ("route", "raw"),
    [
        ("/run1:cancel", b""),
        ("/run1:cancel", b"\xff" + _CANCEL),
        ("/run1:cancel", _CANCEL + b"{}"),
        ("/run1:cancel", _CANCEL.ljust(65537, b" ")),
        ("/run1:cancel", b'{"reason_code":"admission-private","reason_\\u0063ode":"user_requested"}'),
        ("/run1:cancel", b'{"reason_code":"user_requested","actor":"admission-private"}'),
        ("/run1/interactions", _ANSWER.replace(b"false", b"1e400")),
        ("/run1/interactions", _ANSWER.replace(b"false", b"NaN")),
        ("/run1/interactions", _ANSWER.replace(b"false", b'true,"approved":false')),
        ("/run1:retry", b'{"operation":"retry","force":true}'),
        ("/request-keys", b'{"operation":"cancel","run_id":"run1","observed_run_version":8}'),
        ("", _CREATE.replace(b'"mode"', b'"role":"admission-private","mode"')),
        ("", _CREATE.replace(b'"text":"admission-private"', b'"text":"admission-private","text":"last"')),
    ],
    ids=[
        "empty",
        "bad-utf8",
        "two-documents",
        "size",
        "escaped-duplicate",
        "actor-override",
        "overflow",
        "nan",
        "repeated-answer",
        "retry-override",
        "reservation-observation",
        "role-override",
        "repeated-input",
    ],
)
def test_no_lossy_body_parsing_before_validation(ingress: _Ingress, route: str, raw: bytes) -> None:
    ingress.check(ingress.post(route, raw, key=ingress.ticket if route == "/request-keys" else ingress.key))


@pytest.mark.parametrize("observed", [None, True, False, "8", 8.0, 0, -1, 2**53])
def test_cancel_version_is_strict_on_the_wire(ingress: _Ingress, observed: object) -> None:
    raw = json.dumps({"reason_code": "user_requested", "observed_run_version": observed}).encode()
    ingress.check(ingress.post("/run1:cancel", raw))


@pytest.mark.parametrize("status,code", [(401, "AUTHENTICATION_REQUIRED"), (404, "RUN_NOT_FOUND"), (503, "RUN_CONTROL_PLANE_UNAVAILABLE")])
def test_adapter_denial_or_crash_is_redacted_and_server_traced(ingress: _Ingress, status: int, code: str, caplog: pytest.LogCaptureFixture) -> None:
    ingress.authenticate.side_effect = RuntimeError(f"admission-private {ingress.ticket}") if status == 503 else Refused(status, code)
    traces = set()
    for _ in range(2):
        response = ingress.client.get(
            _ROOT + "/request-keys/receipt",
            headers=[_AUTH, ("Run-Reservation", ingress.ticket), ("X-Trace-Id", "admission-private"), ("X-Request-ID", "admission-private")],
        )
        traces.add(ingress.check(response, status, code))
    assert len(traces) == 2
    assert ingress.authenticate.await_count == 2
    assert ingress.authenticate.await_args is not None
    assert ingress.authenticate.await_args.args[1] is ingress.db
    assert all(
        record.exc_info is None and "admission-private" not in record.getMessage() and ingress.ticket not in record.getMessage()
        for record in caplog.records
        if record.name.startswith("api.run_platform")
    )


def test_failure_before_ticket_issuance_gives_no_misleading_lookup_or_diagnostic(ingress: _Ingress, caplog: pytest.LogCaptureFixture) -> None:
    ingress.db.execute.side_effect = RuntimeError("admission-private: SQL failed")
    ingress.db.rollback.side_effect = RuntimeError("admission-private: rollback failed")
    ingress.check(ingress.client.post(_ROOT + "/reservation-tickets", headers=[_AUTH]), 503, "RUN_CONTROL_PLANE_UNAVAILABLE")
    ingress.db.rollback.assert_awaited_once()
    assert "admission-private" not in caplog.text


@pytest.mark.parametrize(
    ("suffix", "payload"),
    [("/run.1:cancel", _CANCEL), ("/run.1:retry", _RETRY), ("/run.1/interactions", _ANSWER), ("/request-keys/ref.1:abandon", None)],
    ids=["cancel", "retry", "answer", "abandon"],
)
def test_writes_also_validate_identifiers(ingress: _Ingress, suffix: str, payload: bytes | None) -> None:
    if payload is None:
        ingress.check(ingress.client.post(_ROOT + suffix, headers=[_AUTH, _OP]))
    else:
        ingress.check(ingress.post(suffix, payload))


@pytest.mark.parametrize(
    ("extra", "value"),
    [("Content-Encoding", "gzip"), ("Content-Length", "not-a-number"), ("Content-Length", "1"), ("Transfer-Encoding", "chunked")],
    ids=["encoding", "invalid-length", "mismatched-length", "length-and-transfer"],
)
def test_ambiguous_framing_is_rejected(ingress: _Ingress, extra: str, value: str) -> None:
    headers = [_AUTH, _JSON, ("Idempotency-Key", ingress.key), (extra, value)]
    if extra == "Transfer-Encoding":
        headers.append(("Content-Length", str(len(_CANCEL))))
    ingress.check(ingress.client.post(_ROOT + "/run1:cancel", content=_CANCEL, headers=headers))
    ingress.authenticate.assert_not_awaited()


def test_unknown_length_overflow_is_bounded_before_authentication(ingress: _Ingress) -> None:
    headers = [_AUTH, _JSON, ("Idempotency-Key", ingress.key)]
    content = iter([_CANCEL, b" " * (65536 - len(_CANCEL)), b" "])
    ingress.check(ingress.client.post(_ROOT + "/run1:cancel", content=content, headers=headers))
    ingress.authenticate.assert_not_awaited()


def test_exact_transport_limits_reach_authentication_but_never_run_a_command(ingress: _Ingress) -> None:
    ingress.authenticate.side_effect = Refused(401, "AUTHENTICATION_REQUIRED")
    headers = [_AUTH, ("Content-Type", "application/json; charset=UTF-8"), ("Idempotency-Key", "a" * 2046 + "==")]
    response = ingress.client.post(_ROOT + "/run1:cancel", content=_CANCEL.ljust(65536, b" "), headers=headers)
    ingress.check(response, 401, "AUTHENTICATION_REQUIRED")
    ingress.authenticate.assert_awaited_once()


@pytest.mark.parametrize(
    ("method", "suffix"),
    [("POST", "/"), ("POST", "/reservation-tickets/"), ("GET", "/receipt/"), ("POST", "/run1:cancel/"), ("GET", "/run1/admission-private")],
    ids=["root", "ticket", "receipt", "cancel", "other"],
)
def test_no_redirect_or_uri_echo_for_other_paths(ingress: _Ingress, method: str, suffix: str) -> None:
    response = ingress.client.request(method, _ROOT + suffix, headers=[_AUTH])
    assert response.status_code in {404, 405}
    assert "location" not in response.headers and "access-control-allow-origin" not in response.headers
    assert response.headers.get("cache-control") == "no-store"
    assert "admission-private" not in response.text and _ROOT not in response.text


def test_browser_preflight_never_enables_cross_origin_admission(ingress: _Ingress) -> None:
    response = ingress.client.options(
        _ROOT + "/receipt",
        headers={
            "Origin": "https://admission-private.invalid",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization,run-request-ref,run-operation",
        },
    )
    assert response.status_code in {400, 401, 404, 405}
    assert response.headers.get("cache-control") == "no-store"
    assert all(not key.startswith("access-control-allow-") for key in response.headers)
    assert "admission-private" not in response.text
    ingress.authenticate.assert_not_awaited()
