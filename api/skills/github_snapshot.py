"""Bounded GitHub reads for a small, explicitly selected skill at a full commit ID."""

from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
from dataclasses import dataclass
from typing import Any

import httpx2

from api.skills.package import MAX_FILE_SIZE, MAX_FILES, MAX_TOTAL_SIZE, normalize_path
from api.skills.schemas import SkillError
from common.ssrf_guard import assert_url_is_safe, pin_dns

MAX_TREE_BYTES = 2 * 1024 * 1024
MAX_BLOBS = 6
OBJECT = re.compile("[0-9a-f]{40}")
ROOT = "https://api.github.com/repos/"


@dataclass(frozen=True)
class Blob:
    name: str
    oid: str
    size: int


def _mismatch() -> SkillError:
    return SkillError(409, "IMPORT_REVISION_CHANGED", "GitHub returned an incomplete or mismatched snapshot")


def _read(client: httpx2.Client, url: str, limit: int, deadline: float, *, binary: bool = False) -> bytes:
    if time.monotonic() >= deadline:
        raise TimeoutError
    client.cookies.clear()
    accept = "application/vnd.github.raw+json" if binary else "application/vnd.github+json"
    with client.stream("GET", url, headers={"Accept": accept}) as response:
        if response.status_code == 404:
            raise SkillError(404, "IMPORT_NOT_FOUND", "Public directory or revision not found")
        if response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity":
            raise ValueError
        if int(response.headers.get("content-length", "0")) > limit:
            raise _mismatch()
        data = bytearray()
        for chunk in response.iter_raw():
            if time.monotonic() >= deadline:
                raise TimeoutError
            if len(data) + len(chunk) > limit:
                raise _mismatch()
            data.extend(chunk)
        return bytes(data)


def _plan(tree: Any, ref: str, path: str) -> list[Blob]:
    if not isinstance(tree, dict) or tree.get("sha") != ref or tree.get("truncated") is not False or not isinstance(tree.get("tree"), list):
        raise _mismatch()
    prefix = path + "/" if path != "." else ""
    children: list[Blob] = []
    nested: set[str] = set()
    seen: set[str] = set()
    for item in tree["tree"]:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise _mismatch()
        raw = item["path"]
        if not raw.startswith(prefix):
            continue
        name = normalize_path(raw)
        canonical = unicodedata.normalize("NFKC", name).casefold()
        if canonical in seen or raw != name:
            raise SkillError(422, "DUPLICATE_PATH", "Conflicting portable paths")
        seen.add(canonical)
        if item.get("type") == "tree" and item.get("mode") == "040000":
            continue
        if item.get("type") != "blob" or item.get("mode") not in ("100644", "100755"):
            raise SkillError(422, "INVALID_ARCHIVE", "Special entries are not allowed")
        size, oid = item.get("size"), item.get("sha")
        if type(size) is not int or size < 0 or not isinstance(oid, str) or not OBJECT.fullmatch(oid):
            raise _mismatch()
        children.append(Blob(name, oid, size))
        if name.endswith("/SKILL.md") and name != prefix + "SKILL.md":
            nested.add(name.removesuffix("SKILL.md"))
        if len(children) > MAX_FILES:
            raise SkillError(413, "TOO_MANY_FILES", "Too many files in this directory")
    if not any(b.name == prefix + "SKILL.md" for b in children):
        raise SkillError(422, "IMPORT_PATH_MISSING", "Select a directory with its own SKILL.md")
    selected = [b for b in children if not any(b.name.startswith(folder) for folder in nested)]
    if any(b.size > MAX_FILE_SIZE for b in selected) or sum(b.size for b in selected) > MAX_TOTAL_SIZE:
        raise SkillError(413, "PACKAGE_TOO_LARGE", "Selected files exceed package limits")
    return selected


def selected_files(slug: str, ref: str, path: str) -> list[tuple[str, bytes]] | None:
    """Never follow URLs in metadata. The caller uses the archive path for larger packages."""
    if not OBJECT.fullmatch(ref) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}", slug) or slug.split("/")[1] in (".", ".."):
        raise SkillError(422, "INVALID_IMPORT_SOURCE", "A pinned public repository is required")
    base = ROOT + slug + "/git/"
    url = base + "trees/" + ref + "?recursive=1"
    deadline = time.monotonic() + 30
    try:
        host, ip = assert_url_is_safe(url, allowed_schemes=("https",))
        headers = {"Accept-Encoding": "identity", "User-Agent": "Cairvo-Skills/1"}
        with pin_dns(host, ip), httpx2.Client(timeout=7, follow_redirects=False, trust_env=False, headers=headers) as client:
            tree = json.loads(_read(client, url, MAX_TREE_BYTES, deadline))
            entries = _plan(tree, ref, path)
            if len(entries) > MAX_BLOBS:
                return None
            files = []
            for blob in entries:
                raw = _read(client, base + "blobs/" + blob.oid, blob.size, deadline, binary=True)
                # Git object IDs check transport fidelity. Package identity remains the SHA-256 manifest.
                if len(raw) != blob.size or hashlib.sha1(f"blob {len(raw)}\0".encode() + raw, usedforsecurity=False).hexdigest() != blob.oid:
                    raise _mismatch()
                files.append((blob.name, raw))
            return files
    except (httpx2.HTTPError, ValueError, OSError, RecursionError) as exc:
        raise SkillError(502, "IMPORT_SOURCE_UNAVAILABLE", "Cannot retrieve a public snapshot") from exc
