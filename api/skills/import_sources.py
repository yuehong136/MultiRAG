"""Resolve public skill snapshots. No shell, local filesystem paths, credentials or client-supplied fetch URLs."""

from __future__ import annotations

import io
import re
import time
import unicodedata
import zipfile
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Self
from urllib.parse import unquote

import httpx2
from pydantic import Field, model_validator

from api.skills import clawhub
from api.skills.github_snapshot import selected_files
from api.skills.package import MAX_FILE_SIZE, MAX_FILES, MAX_TOTAL_SIZE, normalize_path, read_archive
from api.skills.schemas import SkillError, StrictModel, UploadManifest
from common.ssrf_guard import assert_url_is_safe, pin_dns

FileBytes = list[tuple[str, bytes]]
Revision = Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
REPO = r"(?P<owner>[a-zA-Z0-9][a-zA-Z0-9-]{0,38})/(?P<repo>[a-zA-Z0-9_.-]{1,100})"
GH = re.compile(r"(?:https://github\.com/)?" + REPO + r"(?:/(?:tree|blob)/(?P<ref>[a-zA-Z0-9_.-]{1,128})(?:/(?P<path>[^?#]+))?)?/?")
CATALOG = re.compile(r"https://skills\.sh/" + REPO + r"/(?P<slug>[a-zA-Z0-9_-]{1,128})/?")
MAX_CHOICES = 100
MAX_DEPTH = 32


def invalid() -> SkillError:
    return SkillError(422, "INVALID_IMPORT_SOURCE", "Choose a public repository or one local package")


class ImportSpec(StrictModel):
    kind: Literal["github", "clawhub", "zip", "directory", "markdown"]
    locator: str | None = Field(default=None, min_length=3, max_length=768)
    revision: Revision | None = None
    release: str | None = Field(default=None, min_length=1, max_length=128)
    paths: list[str] = Field(default_factory=list, max_length=MAX_FILES)
    root: str | None = Field(default=None, min_length=1, max_length=512)
    version: str = Field(default="1.0.0", min_length=1, max_length=128)
    expected: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def fields(self) -> Self:
        if (
            (self.kind in {"github", "clawhub"}) != bool(self.locator)
            or (self.kind == "directory") != bool(self.paths)
            or (self.revision and self.kind != "github")
            or (self.release and self.kind != "clawhub")
            or (self.kind == "clawhub" and self.root not in (None, "."))
        ):
            raise invalid()
        if self.kind == "clawhub":
            clawhub.address(self.locator or "")
            if self.release:
                UploadManifest(name="review", version=self.release)
        if self.root and self.root != ".":
            normalize_path(self.root)
        UploadManifest(name="review", version=self.version)
        return self


@dataclass(frozen=True)
class Repository:
    slug: str
    ref: str
    preferred: str | None
    catalog_slug: str | None


def resolve(locator: str, revision: str | None) -> Repository:
    catalog = CATALOG.fullmatch(locator)
    match = catalog or GH.fullmatch(locator)
    if not match:
        raise invalid()
    owner, repo = match["owner"], match["repo"]
    if repo in {".", ".."} or owner.endswith("-") or "--" in owner:
        raise invalid()
    hint = match.groupdict().get("ref")
    if hint in {".", ".."} or (hint and revision and re.fullmatch("[0-9a-f]{40}", hint) and revision != hint):
        raise invalid()
    path = match.groupdict().get("path")
    if path:
        try:
            path = unquote(path, errors="strict").rstrip("/")
        except UnicodeDecodeError:
            raise invalid() from None
        path = normalize_path(path)
        if path.endswith("/SKILL.md") or path == "SKILL.md":
            path = path.rpartition("/")[0] or "."
    return Repository(f"{owner}/{repo}", revision or hint or "HEAD", path, catalog["slug"] if catalog else None)


def _download(source: Repository) -> bytes:
    """Construct a single HTTPS request, pin its public address and reject redirects and compression."""
    url = f"https://codeload.github.com/{source.slug}/zip/{source.ref}"
    deadline = time.monotonic() + 20
    try:
        host, ip = assert_url_is_safe(url, allowed_schemes=("https",))
        headers = {"Accept-Encoding": "identity", "User-Agent": "Cairvo-Skills/1"}
        with pin_dns(host, ip), httpx2.Client(timeout=7, follow_redirects=False, trust_env=False, headers=headers) as http, http.stream("GET", url) as response:
            if response.status_code == 404:
                raise SkillError(404, "IMPORT_NOT_FOUND", "Public repository or revision not found")
            if response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity":
                raise ValueError
            if int(response.headers.get("content-length", "0")) > MAX_TOTAL_SIZE:
                raise SkillError(413, "PACKAGE_TOO_LARGE", "Repository snapshot exceeds byte limit")
            data = bytearray()
            for chunk in response.iter_raw():
                if time.monotonic() > deadline:
                    raise TimeoutError
                if len(data) + len(chunk) > MAX_TOTAL_SIZE:
                    raise SkillError(413, "PACKAGE_TOO_LARGE", "Repository snapshot exceeds byte limit")
                data.extend(chunk)
            return bytes(data)
    except (httpx2.HTTPError, ValueError, OSError) as exc:
        raise SkillError(502, "IMPORT_SOURCE_UNAVAILABLE", "Cannot retrieve a public snapshot") from exc


def github(source: Repository) -> tuple[str, FileBytes]:
    raw = _download(source)
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            commit = archive.comment.decode("ascii")
    except (zipfile.BadZipFile, ValueError) as exc:
        raise invalid() from exc
    if not re.fullmatch("[0-9a-f]{40}", commit) or (re.fullmatch("[0-9a-f]{40}", source.ref) and commit != source.ref):
        raise SkillError(409, "IMPORT_REVISION_CHANGED", "The snapshot is not the requested commit")
    files = read_archive(raw)
    if len({name.partition("/")[0] for name, _ in files}) != 1:
        raise invalid()
    return commit, [(normalize_path(name.partition("/")[2]), data) for name, data in files]


@dataclass(frozen=True)
class Snapshot:
    provider: str
    repository: str | None
    commit: str | None
    roots: dict[str, FileBytes]
    selected: str | None
    registry: dict[str, Any] | None = None

    def choices(self) -> list[dict[str, str | int]]:
        return [{"path": root, "files": len(items), "bytes": sum(len(v) for _, v in items)} for root, items in sorted(self.roots.items())]


def collect(files: FileBytes) -> dict[str, FileBytes]:
    """Each file belongs only to its nearest SKILL.md. Sibling and nested skills stay separate."""
    if len(files) > MAX_FILES:
        raise SkillError(413, "TOO_MANY_FILES", "Too many files")
    entries: dict[str, bytes] = {}
    paths: set[str] = set()
    total = 0
    for name, data in files:
        path = normalize_path(name)
        canonical = unicodedata.normalize("NFKC", path).casefold()
        if canonical in paths:
            raise SkillError(422, "DUPLICATE_PATH", "Conflicting portable paths")
        if path.count("/") >= MAX_DEPTH or any(part.endswith((" ", ".")) or ":" in part for part in path.split("/")):
            raise invalid()
        total += len(data)
        if len(data) > MAX_FILE_SIZE or total > MAX_TOTAL_SIZE:
            raise SkillError(413, "PACKAGE_TOO_LARGE", "Package exceeds byte limit")
        entries[path] = data
        paths.add(canonical)
    roots: dict[str, FileBytes] = {name.rpartition("/")[0] or ".": [] for name in entries if name.rpartition("/")[2] == "SKILL.md"}
    if not roots:
        raise SkillError(422, "IMPORT_NO_SKILL", "No SKILL.md at a package root")
    if len(roots) > MAX_CHOICES:
        raise SkillError(413, "IMPORT_TOO_MANY_SKILLS", "Please select a smaller archive")
    for path, data in entries.items():
        parts = path.split("/")
        parent = "."
        for i in range(1, len(parts)):
            prefix = "/".join(parts[:i])
            if unicodedata.normalize("NFKC", prefix).casefold() in paths:
                raise SkillError(422, "DUPLICATE_PATH", "File and directory paths conflict")
            if prefix in roots:
                parent = prefix
        if parent in roots:
            roots[parent].append((path if parent == "." else path[len(parent) + 1 :], data))
    return roots


def snapshot(spec: ImportSpec, uploads: list[bytes]) -> Snapshot:
    repo = commit = None
    provider: str = spec.kind
    selected = spec.root
    source = None
    if uploads and spec.kind in {"github", "clawhub"}:
        raise invalid()
    if spec.kind == "clawhub":
        release = clawhub.fetch(spec.locator or "", spec.release)
        if release.proof["reason"]:
            return Snapshot(provider, release.repository, None, {}, None, release.proof)
        roots = collect(release.files)
        if set(roots) != {"."}:
            raise invalid()
        return Snapshot(provider, release.repository, None, roots, ".", release.proof)
    if spec.kind == "github":
        source = resolve(spec.locator or "", spec.revision)
        repo = source.slug
        if source.catalog_slug:
            provider = "skills.sh"
        if source.preferred and selected and source.preferred != selected:
            raise invalid()
        selected = selected or source.preferred
        # Explicit subdirectory links do not need a catalog of siblings. A repository
        # picker still needs that catalog to switch to another skill at the same pin.
        subset = selected_files(repo, source.ref, source.preferred) if source.preferred and re.fullmatch("[0-9a-f]{40}", source.ref) else None
        if subset is None:
            commit, files = github(source)
        else:
            commit, files = source.ref, subset
    elif spec.kind == "directory":
        if len(uploads) != len(spec.paths):
            raise invalid()
        files = list(zip(spec.paths, uploads, strict=True))
    else:
        if len(uploads) != 1:
            raise invalid()
        files = read_archive(uploads[0]) if spec.kind == "zip" else [("SKILL.md", uploads[0])]
    roots = collect(files)
    if source and source.catalog_slug:
        roots = {path: members for path, members in roots.items() if path.rpartition("/")[2] == source.catalog_slug}
    if not roots or (selected and selected not in roots):
        raise SkillError(422, "IMPORT_PATH_MISSING", "Select a directory with its own SKILL.md")
    if not selected and len(roots) == 1:
        selected = next(iter(roots))
    return Snapshot(provider, repo, commit, roots, selected)
