"""H0-05.1 pure request, lookup and key-rotation boundaries. Synthetic inputs only."""

import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError

from api.run_platform.commands import (
    CancelRun,
    CreateRun,
    Refused,
    Rejection,
    RetryRun,
    SubmitInteraction,
    binding_from,
    canonical,
    check_window,
    command_binding,
    decode,
    unavailable,
)
from api.run_platform.tickets import KeyMaterial, Keyring

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "run_platform" / "v2" / "admission.json"
_ISSUED = datetime(2026, 12, 23, 23, 59, 58, tzinfo=UTC)
_ACTOR = "tenant-a:user:synthetic-private-actor"
_UNAVAILABLE = "RUN_CONTROL_PLANE_UNAVAILABLE"


def _material() -> KeyMaterial:
    return KeyMaterial(Fernet(Fernet.generate_key()), secrets.token_bytes(32))


@contextmanager
def _refused(status: int, code: str, *redacted: str) -> Iterator[None]:
    with pytest.raises(Refused) as exc:
        yield
    reply = exc.value.reply()
    assert reply.status == status and reply.location is None
    assert isinstance(reply.body, Rejection)
    error = reply.body.error
    assert error.code == code and error.trace_id and error.details == {}
    assert str(exc.value) == code
    public = reply.body.model_dump_json()
    assert all(value not in public for value in (*redacted, _ACTOR))


def test_literal_backslash_u0000_is_text_not_a_database_nul() -> None:
    payload = {r"literal\u0000": [{"value": r"\u0000"}]}
    assert decode(canonical(payload)) == payload


@pytest.mark.parametrize("wire_version", [True, 1.0, "1", None, 2])
def test_original_rejects_wrong_ticket_schema_version(wire_version: object) -> None:
    # Simulate a trusted issuer using an incompatible wire definition.
    material = _material()
    ring = Keyring("g1", "v1", {"v1": material})
    data = ["reservation", wire_version, "g1", _ACTOR, _ISSUED.date().isoformat(), uuid4().hex]
    original = "v1." + material.box.encrypt(canonical({"ticket": data})).decode("ascii")
    with _refused(404, "RUN_NOT_FOUND", original):
        ring.original(original, _ACTOR)


def test_unreadable_stored_fingerprint_gives_a_safe_lookup_error() -> None:
    ring = Keyring("g1", "v1", {"v1": _material()})
    ref = uuid4().hex
    key, _, sealed = ring.issue(ref)
    with _refused(503, _UNAVAILABLE, key, sealed, ref):
        ring.recover("v1", ref, "损" * 64, sealed)


@pytest.mark.parametrize(
    "raw",
    [
        b'{"id":"private-value","id":"other"}',
        rb'{"operation":"cancel","oper\u0061tion":"cancel"}',
        rb'{"a":[{"b":{"name":"private-value","\u006eame":"other"}}]}',
        rb'{"data":[{"x":{"v":NaN}}]}',
        b'{"x":Infinity}',
        b'{"x":-Infinity}',
        b'{"x":1e999}',
        b'{"x":1e-999}',
        b'{"x":3.1415926535897932384626}',
        rb'{"x":"before\u0000after"}',
        rb'{"a":[{"\u0000":"value"}]}',
        b'{"x":"\x00"}',
        rb'{"x":"\ud800"}',
        b'{"x":"\xff"}',
        b'{"x":1,}',
        b"[]",
        b"null",
    ],
)
def test_decode_rejects_ambiguous_or_unstorable_json(raw: bytes) -> None:
    with _refused(400, "RUN_REQUEST_INVALID", "private-value"):
        decode(raw)


def test_repeated_names_are_compared_within_each_object_even_in_arrays() -> None:
    valid = b'{"x":' + b"[" * 18 + rb'{"i":1},{"\u0069":2}' + b"]" * 18 + b"}"
    assert decode(valid)["x"]
    duplicate = valid.replace(b"},{", b",")
    with _refused(400, "RUN_REQUEST_INVALID"):
        decode(duplicate)
    with _refused(400, "RUN_REQUEST_INVALID"):
        decode(b'{"x":' + b"[" * 24 + b"0" + b"]" * 24 + b"}")


def test_request_limit_is_inclusive_and_measures_utf8_bytes() -> None:
    raw = canonical({"x": "字" * 21842 + "ab"})
    assert len(raw) == 65536
    assert canonical(decode(raw)) == raw
    with _refused(400, "RUN_REQUEST_INVALID"):
        decode(raw + b" ")


def test_binding_for_every_documented_command() -> None:
    samples = decode(_FIXTURE.read_bytes())
    registrations = [binding_from(entry) for entry in samples["bindings"]]
    for message in registrations[:3]:
        command = CreateRun.model_validate({**samples["create"], **message.model_dump(exclude_unset=True)})
        assert command_binding(command, None) == message
    answer = SubmitInteraction.model_validate(samples["answer"])
    cancel = CancelRun.model_validate(samples["cancel"])
    retry = RetryRun.model_validate(samples["retry"])
    assert [command_binding(command, "run1") for command in (answer, cancel, retry)] == registrations[3:]
    for action in (answer, cancel, retry):
        with _refused(400, "RUN_REQUEST_INVALID"):
            command_binding(action, None)
    with _refused(422, "RUN_OPERATION_UNSUPPORTED"):
        binding_from({"operation": "regenerate"})


@pytest.mark.parametrize("parts", [[], [{"type": "file", "text": "x"}], [{"type": "text", "text": ""}], [{"type": "text", "text": 0}], [{"type": "text", "text": "x"}] * 2])
def test_create_requires_one_typed_text_part(parts: list[dict[str, Any]]) -> None:
    create = decode(_FIXTURE.read_bytes())["create"]
    with pytest.raises(ValidationError):
        CreateRun.model_validate({**create, "input": {"parts": parts}})


@pytest.mark.parametrize(
    "changed",
    [
        {"revision": "release"},
        {"thread_id": None},
        {"owner": _ACTOR},
        {"mode": "published"},
        {"mode": "published", "revision": None},
        {"mode": "session"},
        {"mode": "session", "thread_id": "thread", "revision": "release"},
        {"mode": "session", "thread_id": "other/actor"},
        {"mode": "session", "thread_id": 2},
    ],
)
def test_target_never_accepts_extra_or_wrong_authority_fields(changed: dict[str, Any]) -> None:
    target = {"type": "multirag.canvas", "mode": "draft", "id": "canvas1", **changed}
    with _refused(400, "RUN_REQUEST_INVALID"):
        binding_from({"operation": "message", "history_revision": 0, "target": target})


@pytest.mark.parametrize("version", [True, False, None, "8", 8.0, -1, 0, 2**53])
def test_positive_integer_versions_are_strict(version: object) -> None:
    with _refused(400, "RUN_REQUEST_INVALID"):
        binding_from({"operation": "interaction", "revision": version, "interaction_id": "wait1", "run_id": "run1"})
    with pytest.raises(ValidationError):
        CancelRun.model_validate({"reason_code": "user_requested", "observed_run_version": version})


def test_cancel_observation_belongs_to_the_command_only() -> None:
    omitted = CancelRun(reason_code="user_requested")
    explicit = CancelRun(reason_code="user_requested", observed_run_version=8)
    binding = command_binding(omitted, "run1")
    assert command_binding(explicit, "run1") == binding
    assert omitted.model_dump(exclude_unset=True) == {"reason_code": "user_requested"}
    assert explicit.model_dump(exclude_unset=True) == {"reason_code": "user_requested", "observed_run_version": 8}
    with _refused(400, "RUN_REQUEST_INVALID"):
        binding_from({**binding.model_dump(), "observed_run_version": 8})
    with pytest.raises(ValidationError):
        CancelRun.model_validate({"reason_code": "user_requested", "principal": _ACTOR})


def test_material_binds_the_domain_and_preserves_wire_types() -> None:
    material = _material()
    original = {"a": 0, "b": False}
    expected = material.digest("command", original)
    assert material.digest("command", {"b": False, "a": 0}) == expected
    assert material.digest("command", {"a": False, "b": 0}) != expected
    assert material.digest("request-key", original) != expected


@pytest.mark.parametrize("accepted", [False, True])
def test_use_and_replay_close_at_the_exact_boundary(accepted: bool) -> None:
    first = _ISSUED + timedelta(minutes=10)
    replay = _ISSUED + timedelta(days=1)
    boundary = replay if accepted else first
    tick = timedelta(microseconds=1)
    with _refused(503, _UNAVAILABLE):
        check_window(_ISSUED, first, replay, accepted, _ISSUED - tick)
    for now in (_ISSUED, _ISSUED + timedelta(seconds=3), boundary - tick):
        check_window(_ISSUED, first, replay, accepted, now)
    for now in (boundary, boundary + tick):
        with _refused(410, "REQUEST_KEY_CLOSED"):
            check_window(_ISSUED, first, replay, accepted, now)
    if accepted:
        check_window(_ISSUED, first, replay, accepted, first)


def test_pending_is_a_distinct_read_only_instruction() -> None:
    expected = decode(_FIXTURE.read_bytes())["pending"]
    with pytest.raises(Refused) as exc:
        unavailable(pending=True)
    reply = exc.value.reply()
    assert isinstance(reply.body, Rejection)
    error = reply.body.error
    assert {"http": reply.status, "code": error.code, "details": error.details} == expected
    assert error.message == "Request outcome pending."
    assert set(error.model_dump()) == {"message", "code", "trace_id", "details"}


def test_original_ticket_is_opaque_subject_bound_and_survives_reader_rotation() -> None:
    old, new = _material(), _material()
    issuer = Keyring("g1", "v1", {"v1": old})
    day = _ISSUED.date()
    ticket = issuer.ticket(_ACTOR, day)
    first = issuer.original(ticket, _ACTOR)
    assert first.batch == day and first.nonce
    assert first != issuer.original(issuer.ticket(_ACTOR, day), _ACTOR)
    assert all(value not in ticket for value in (_ACTOR, first.nonce, day.isoformat()))
    dual = Keyring("g1", "v2", {"v1": old, "v2": new})
    assert dual.original(ticket, _ACTOR) == first
    assert dual.ticket(_ACTOR, day).startswith("v2.")
    for actor in ("tenant-a:admin:synthetic-private-actor", "tenant-b:user:synthetic-private-actor"):
        with _refused(404, "RUN_NOT_FOUND", ticket, actor):
            dual.original(ticket, actor)
    with _refused(503, _UNAVAILABLE, ticket):
        Keyring("g2", "v1", {"v1": old}).original(ticket, _ACTOR)
    with _refused(503, _UNAVAILABLE, ticket):
        Keyring("g1", "v2", {"v2": new}).original(ticket, _ACTOR)


def test_ticket_and_business_key_are_not_interchangeable() -> None:
    ring = Keyring("g1", "v1", {"v1": _material()})
    ticket = ring.ticket(_ACTOR, _ISSUED.date())
    key, _, _ = ring.issue(uuid4().hex)
    with _refused(404, "RUN_NOT_FOUND", ticket):
        ring.reference(ticket)
    with _refused(404, "RUN_NOT_FOUND", key):
        ring.original(key, _ACTOR)


def test_business_key_is_only_recoverable_from_its_own_receipt() -> None:
    old, new = _material(), _material()
    writer = Keyring("g1", "v1", {"v1": old})
    reader = Keyring("g1", "v2", {"v1": old, "v2": new})
    ref = uuid4().hex
    key, fp, sealed = writer.issue(ref)
    assert writer.reference(key) == ref and key not in sealed
    assert reader.recover("v1", ref, fp, sealed) == key
    other_key, other_fp, other_seal = reader.issue(uuid4().hex)
    for version, expected_ref, fingerprint, blob in [
        ("v1", ref, fp, None),
        ("v1", ref, fp, "unreadable"),
        ("v1", ref, other_fp, sealed),
        ("v1", reader.reference(other_key), fp, sealed),
        ("v2", ref, fp, other_seal),
        ("v2", ref, fp, sealed),
        ("missing", ref, fp, sealed),
    ]:
        with _refused(503, _UNAVAILABLE, key, fp, sealed, other_key, other_fp, other_seal):
            reader.recover(version, expected_ref, fingerprint, blob)


def test_invalid_issuer_configuration_is_never_filled_with_defaults() -> None:
    with pytest.raises(ValueError):
        KeyMaterial(Fernet(Fernet.generate_key()), secrets.token_bytes(31))
    with pytest.raises(ValueError):
        Keyring("g1", "retired", {"v1": _material()})
    with pytest.raises(ValueError):
        Keyring("bad generation", "v1", {"v1": _material()})
