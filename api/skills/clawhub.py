"""Bounded public ClawHub reads. No remote file URL, redirect, token or cookie is used."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from hashlib import sha256
from typing import Any
from urllib.parse import quote, urlencode

import httpx2
from pydantic import ValidationError

from api.skills.package import MAX_FILE_SIZE, MAX_FILES, MAX_TOTAL_SIZE, normalize_path, read_archive
from api.skills.schemas import SkillError, UploadManifest
from common.ssrf_guard import assert_url_is_safe, pin_dns

Json = dict[str, Any]
Manifest = dict[str, tuple[int, str]]
BASE = "https://clawhub.ai/api/v1/"
MAX_REPORT = 2 * 1024 * 1024
HANDLE = r"[a-z0-9][a-z0-9_-]{0,63}"
SLUG = r"[a-z0-9][a-z0-9_-]{0,127}"
PAGE = re.compile(rf"https://clawhub\.ai/({HANDLE})/skills/({SLUG})/?", re.ASCII | re.IGNORECASE)
SHORTHAND = re.compile(rf"@({HANDLE})/({SLUG})", re.ASCII | re.IGNORECASE)
HASH = re.compile("[a-f0-9]{64}")
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,128}")
DIMENSIONS = frozenset({"purpose_capability", "instruction_scope", "install_mechanism", "environment_proportionality", "persistence_privilege"})


@dataclass(frozen=True)
class Release:
    repository: str
    proof: Json
    files: list[tuple[str, bytes]]


def address(locator: str) -> tuple[str, str]:
    match = PAGE.fullmatch(locator) or SHORTHAND.fullmatch(locator)
    if not match:
        raise SkillError(422, "INVALID_CLAWHUB_SOURCE", "Specify a ClawHub publisher and skill")
    return match[1].lower(), match[2].lower()


class _TransientReport(ValueError):
    """Upstream reported temporary unavailability without a retry schedule."""


def _read(client: httpx2.Client, path: str, deadline: float, *, archive: bool = False) -> bytes:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    limit = MAX_TOTAL_SIZE if archive else MAX_REPORT
    accept = "application/zip" if archive else "application/json"
    client.cookies.clear()
    with client.stream("GET", BASE + path, headers={"Accept": accept}, timeout=min(7, remaining)) as response:
        if not archive and response.status_code in (502, 503, 504) and "retry-after" not in response.headers:
            raise _TransientReport
        if response.status_code in (404, 410):
            raise SkillError(404, "IMPORT_NOT_FOUND", "Public skill release not found")
        if response.status_code == 409:
            raise SkillError(409, "IMPORT_REVISION_CHANGED", "Publisher or skill changed")
        if response.status_code == 429:
            raise SkillError(429, "IMPORT_BUSY", "Retry the public snapshot later")
        if (
            response.status_code != 200
            or response.headers.get("content-encoding", "identity").lower() != "identity"
            or response.headers.get("content-type", "").partition(";")[0].strip().lower() != accept
        ):
            raise ValueError
        length = response.headers.get("content-length")
        if length is not None and (not length.isdecimal() or int(length) > limit):
            raise SkillError(413, "PACKAGE_TOO_LARGE", "Public snapshot exceeds limit")
        data = bytearray()
        for chunk in response.iter_raw():
            if time.monotonic() >= deadline:
                raise TimeoutError
            if len(data) + len(chunk) > limit:
                raise SkillError(413, "PACKAGE_TOO_LARGE", "Public snapshot exceeds limit")
            data.extend(chunk)
        if length is not None and len(data) != int(length):
            raise ValueError
        return bytes(data)


def _unique(pairs: list[tuple[str, Any]]) -> Json:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError
    return value


def _reject(value: str) -> Any:
    raise ValueError


def _object(value: Any) -> Json:
    if not isinstance(value, dict):
        raise ValueError
    return value


def _json(raw: bytes) -> Json:
    return _object(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_reject))


def _match(same: bool) -> None:
    if not same:
        raise SkillError(409, "IMPORT_REVISION_CHANGED", "Publisher, release or file evidence does not match")


def _id(value: Any) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError
    return value


def _millis(value: Any) -> int:
    if type(value) is not int or not 0 < value < 10**14:
        raise ValueError
    return value


def _files(entries: Any) -> Manifest:
    if not isinstance(entries, list) or not 1 <= len(entries) < MAX_FILES:
        raise ValueError
    result: Manifest = {}
    total = 0
    for row in entries:
        item = _object(row)
        name, size, digest = item.get("path"), item.get("size"), item.get("sha256")
        if not isinstance(name, str) or type(size) is not int or not isinstance(digest, str) or not HASH.fullmatch(digest):
            raise ValueError
        path = normalize_path(name)
        _match(path not in result and path.casefold() != "_meta.json" and 0 <= size <= MAX_FILE_SIZE)
        total += size
        result[path] = size, digest
    _match("SKILL.md" in result and total <= MAX_TOTAL_SIZE)
    return result


def _status(value: Any) -> str:
    if isinstance(value, str) and value in ("clean", "suspicious", "malicious", "pending", "error"):
        return value
    return "unknown"


def _verdict(overview: Json, version: Json, verification: Json) -> Json:
    # The /verify verdict is derived from ClawScan. SkillSpector is independent
    # and can disagree even when both the overview and /verify look clean.
    moderation = _object(overview["moderation"]) if overview.get("moderation") is not None else None
    moderated = moderation is not None and (moderation.get("isMalwareBlocked") is not False or moderation.get("isSuspicious") is not False or moderation.get("verdict") != "clean")
    security = _object(version.get("security") or {})
    scanners = _object(security.get("scanners") or {})
    llm = _object(scanners.get("llm") or {})
    inspector = _object(scanners.get("skillspector") or {})
    check = _object(verification.get("security") or {})
    verified = verification.get("ok") is True and verification.get("decision") == "pass" and verification.get("reasons") == [] and check.get("passed") is True and check.get("status") == "clean"
    statuses = [_status(s) for s in (security.get("status"), llm.get("normalizedStatus"), inspector.get("normalizedStatus"), check.get("status"))]
    dimensions: set[str] = set()
    for field in llm.get("dimensions") or []:
        if _object(field).get("rating") != "ok":
            name = field.get("name")
            dimensions.add(name if isinstance(name, str) and name in DIMENSIONS else "other")
    if not dimensions and security.get("hasWarnings") is not False:
        dimensions.add("other")
    checked = security.get("checkedAt")
    reason = None
    if moderated or "malicious" in statuses or "moderation.malware_blocked" in (verification.get("reasons") or []):
        reason = "moderation"
    elif "clean" in statuses and "suspicious" in statuses:
        reason = "conflict"
    elif "suspicious" in statuses:
        reason = "suspicious"
    elif security.get("hasScanResult") is not True or not checked or set(statuses) != {"clean"}:
        reason = "incomplete"
    elif not verified:
        reason = "verification"
    reported = security.get("sha256hash")
    if reported is not None and (not isinstance(reported, str) or not HASH.fullmatch(reported)):
        raise ValueError
    return {
        "reason": reason,
        "verified": verified,
        "status": statuses[0],
        "clawscan": statuses[1],
        "skillspector": statuses[2],
        "warnings": sorted(dimensions),
        "checked_at": _millis(checked) if checked is not None else None,
        "reported_sha256": reported,
        "archive_sha256": None,
    }


def _manifest(version: Json, verification: Json) -> tuple[Manifest, Manifest]:
    manifest = _files(version["files"])
    source = _files(_object(verification["artifact"])["files"])
    # Older releases can have a generated card. It must match the registry
    # exactly but is not part of the author's files or installed instructions.
    expected = source.copy()
    card = _object(verification["card"])
    if card.get("available") is True:
        _match(card.get("path") == "skill-card.md" and "skill-card.md" not in source and type(card.get("size")) is int)
        expected["skill-card.md"] = card["size"], card["sha256"]
    _match(expected == manifest)
    return manifest, source


def _unpack(raw: bytes, proof: Json, slug: str, manifest: Manifest, source: Manifest) -> list[tuple[str, bytes]]:
    files = read_archive(raw)
    entries = dict(files)
    _match(len(entries) == len(files) == len(manifest) + 1 and "_meta.json" in entries)
    metadata = _json(entries.pop("_meta.json"))
    _id(metadata["ownerId"])  # Legacy upload identity; distinct from the public publisher.
    _match(
        metadata.get("slug") == slug
        and metadata.get("version") == proof["release"]
        and _millis(metadata.get("publishedAt")) == proof["published_at"]
        and {p: (len(data), sha256(data).hexdigest()) for p, data in entries.items()} == manifest
    )
    proof["archive_sha256"] = sha256(raw).hexdigest()
    return [(path, data) for path, data in entries.items() if path in source]


def _resolve(client: httpx2.Client, deadline: float, owner: str, slug: str, release: str | None) -> Release:
    # A stalled public report is safe to fetch again once, within the same
    # lookup and deadline. Never replay a download, a verdict or an install.
    retried = False

    def report(path: str) -> Json:
        nonlocal retried
        try:
            return _json(_read(client, path, deadline))
        except (httpx2.ConnectTimeout, httpx2.ReadTimeout, _TransientReport):
            if retried or deadline - time.monotonic() < 2:
                raise
            retried = True
            time.sleep(0.25)
            return _json(_read(client, path, deadline))

    name = f"{owner}/{slug}"
    base = f"skills/{slug}"
    query = f"?ownerHandle={owner}"
    record = report(base + query)
    publisher = _object(record["owner"])
    _match(_object(record["skill"]).get("slug") == slug and _id(publisher["handle"]).lower() == owner)
    if not release:
        release = UploadManifest(name="review", version=_object(record["latestVersion"])["version"]).version
    selection = urlencode({"ownerHandle": owner, "version": release})
    exact = report(f"{base}/versions/{quote(release, safe='')}{query}")
    version = _object(exact["version"])
    _match(_object(exact["skill"]).get("slug") == slug and version.get("version") == release)
    verify = report(f"{base}/verify?{selection}")
    created = _millis(version["createdAt"])
    _match(
        verify.get("schema") == "clawhub.skill.verify.v1"
        and verify.get("slug") == slug
        and _id(verify["publisherHandle"]).lower() == owner
        and verify.get("version") == release
        and verify.get("resolvedFrom") == "version"
        and _millis(verify["createdAt"]) == created
    )
    license_name = version.get("license")
    proof = {
        "release": release,
        "published_at": created,
        "publisher_sha256": sha256(_id(publisher["userId"]).encode("ascii")).hexdigest(),
        "license": license_name if isinstance(license_name, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9 +.()-]{0,95}", license_name) else None,
        **_verdict(record, version, verify),
    }
    if proof["reason"]:
        return Release(name, proof, [])
    manifest, source = _manifest(version, verify)
    raw = _read(client, f"download?slug={slug}&{selection}", deadline, archive=True)
    return Release(name, proof, _unpack(raw, proof, slug, manifest, source))


def fetch(locator: str, release: str | None) -> Release:
    owner, slug = address(locator)
    deadline = time.monotonic() + 25
    try:
        if release is not None:
            UploadManifest(name="review", version=release)
        host, ip = assert_url_is_safe(BASE, allowed_schemes=("https",))
        headers = {"Accept-Encoding": "identity", "User-Agent": "Cairvo-Skills/1"}
        with pin_dns(host, ip), httpx2.Client(timeout=7, follow_redirects=False, trust_env=False, headers=headers) as client:
            return _resolve(client, deadline, owner, slug, release)
    except (httpx2.HTTPError, ValidationError, ValueError, KeyError, TypeError, RecursionError, OSError):
        raise SkillError(502, "IMPORT_SOURCE_UNAVAILABLE", "Cannot verify the public release") from None
