"""One non-executable reservation ticket and a separately sampled business key.

Versioned secrets are provided by the host, never derived from an actor,
credential, DB record, or a startup default. No persistent key lookup by hash.
"""

from __future__ import annotations

import base64
import hmac
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from types import MappingProxyType
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken

from api.run_platform.commands import Refused, canonical, decode, hidden, unavailable

_VERSION = re.compile(r"[A-Za-z0-9_-]{1,32}")
_REF = re.compile(r"[0-9a-f]{32}")
_SECRET = re.compile(r"[A-Za-z0-9_-]{43}")


@dataclass(frozen=True, slots=True)
class KeyMaterial:
    box: Fernet = field(repr=False)
    mac_key: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if len(self.mac_key) < 32:
            raise ValueError("A dedicated integrity key is required")

    def digest(self, domain: str, value: object) -> str:
        return hmac.digest(self.mac_key, canonical([domain, value]), "sha256").hex()


@dataclass(frozen=True, slots=True)
class Original:
    batch: date
    nonce: str


class Keyring:
    def __init__(self, generation: str, current: str, keys: Mapping[str, KeyMaterial], *, canonical_version: int = 1) -> None:
        if not _VERSION.fullmatch(generation) or current not in keys or not all(_VERSION.fullmatch(k) for k in keys):
            raise ValueError("Invalid authority configuration")
        if type(canonical_version) is not int or canonical_version not in {1, 2}:
            raise ValueError("Unsupported command digest format")
        self.canonical_version = canonical_version
        self.generation = generation
        self.current = current
        self.keys = MappingProxyType(dict(keys))

    def material(self, version: str) -> KeyMaterial:
        key = self.keys.get(version)
        if key is None:
            unavailable()
        return key

    def ticket(self, actor: str, batch: date) -> str:
        data = ["reservation", 1, self.generation, actor, batch.isoformat(), uuid4().hex]
        return self.current + "." + self.material(self.current).box.encrypt(canonical({"ticket": data})).decode("ascii")

    def original(self, token: str, actor: str) -> Original:
        version, _, sealed = token.partition(".")
        if not _VERSION.fullmatch(version) or not re.fullmatch(r"[A-Za-z0-9_-]{96,2000}={0,2}", sealed):
            hidden()
        material = self.material(version)
        try:
            raw = sealed.encode("ascii")
            if base64.urlsafe_b64encode(base64.urlsafe_b64decode(raw)) != raw:
                hidden()
            purpose, wire, generation, subject, day, nonce = decode(material.box.decrypt(raw))["ticket"]
            if type(wire) is not int or (purpose, wire, subject) != ("reservation", 1, actor) or not _REF.fullmatch(nonce):
                hidden()
            original = Original(date.fromisoformat(day), nonce)
        except (InvalidToken, KeyError, ValueError, TypeError, Refused):
            hidden()
        if generation != self.generation:
            unavailable()
        return original

    def issue(self, ref: str) -> tuple[str, str, str]:
        material = self.material(self.current)
        key = f"{ref}.{secrets.token_urlsafe(32)}"
        sealed = material.box.encrypt(key.encode("ascii")).decode("ascii")
        return key, material.digest("request-key", key), sealed

    def recover(self, version: str, ref: str, fp: str, sealed: str | None) -> str:
        if not sealed:
            unavailable()
        material = self.material(version)
        try:
            key = material.box.decrypt(sealed.encode("ascii")).decode("ascii")
        except (InvalidToken, ValueError):
            unavailable()
        if not key.startswith(ref + ".") or not re.fullmatch(r"[0-9a-f]{64}", fp) or not hmac.compare_digest(material.digest("request-key", key), fp):
            unavailable()
        try:
            self.reference(key)
        except Refused:
            unavailable()
        return key

    @staticmethod
    def reference(key: str) -> str:
        ref, _, nonce = key.partition(".")
        if not _REF.fullmatch(ref) or not _SECRET.fullmatch(nonce):
            hidden()
        return ref
