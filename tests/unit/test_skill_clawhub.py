"""Public ClawHub contract. All HTTP bodies here are synthetic and no script is run."""

import io
import json
import zipfile
from hashlib import sha256
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from pydantic import ValidationError

from api.skills import clawhub as hub
from api.skills.import_review import inspect
from api.skills.import_sources import ImportSpec, snapshot
from api.skills.schemas import SkillError

Json = dict[str, Any]
LOCATOR = "https://clawhub.ai/atelier/skills/camera"
RELEASE = "2.1.0-rc.2+board"
CREATED = 1797134498242
DETAIL = "skills/camera?ownerHandle=atelier"
FIXED = "ownerHandle=atelier&version=2.1.0-rc.2%2Bboard"
EXACT = "skills/camera/versions/2.1.0-rc.2%2Bboard?ownerHandle=atelier"
VERIFY = "skills/camera/verify?" + FIXED
ZIP = "download?slug=camera&" + FIXED
ENTRY = b"---\nname: camera\ndescription: Test moving camera.\n---\nHold one frame."


def listed(path: str, raw: bytes) -> Json:
    return {"path": path, "size": len(raw), "sha256": sha256(raw).hexdigest()}


class Public:
    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self.visits: list[str] = []
        self.files = {"SKILL.md": ENTRY, "skill-card.md": b"Generated"}
        self.meta = {"ownerId": "legacy-user", "version": RELEASE, "slug": "camera", "publishedAt": CREATED}
        self.owner: Json = {
            "owner": {"handle": "Atelier", "userId": "registry-user"},
            "skill": {"slug": "camera"},
            "moderation": None,
            "latestVersion": {"version": RELEASE},
        }
        self.security: Json = {
            "status": "clean",
            "hasScanResult": True,
            "hasWarnings": True,
            "checkedAt": CREATED + 1,
            "sha256hash": "e" * 64,
            "scanners": {
                "llm": {"normalizedStatus": "clean", "dimensions": [{"name": "install_mechanism", "rating": "note", "detail": "untrusted"}]},
                "skillspector": {"normalizedStatus": "clean"},
            },
        }
        self.exact: Json = {
            "skill": {"slug": "camera"},
            "version": {"version": RELEASE, "createdAt": CREATED, "license": "MIT-0", "security": self.security, "files": [listed(k, v) for k, v in self.files.items()]},
        }
        self.verify: Json = {
            "schema": "clawhub.skill.verify.v1",
            "ok": True,
            "decision": "pass",
            "reasons": [],
            "slug": "camera",
            "publisherHandle": "atelier",
            "version": RELEASE,
            "resolvedFrom": "version",
            "createdAt": CREATED,
            "card": {"available": True, **listed("skill-card.md", b"Generated")},
            "artifact": {"files": [listed("SKILL.md", ENTRY)]},
            "security": {"passed": True, "status": "clean", "scannerReports": {"aig": "untrusted"}},
        }
        self.responses: dict[str, Json] = {DETAIL: self.owner, EXACT: self.exact, VERIFY: self.verify}
        self.headers: dict[str, str] = {}
        self.status = 200
        self.failures: dict[int, Exception | int] = {}
        self.raw: bytes | None = None
        client = httpx2.Client

        def new_client(**kw: Any) -> httpx2.Client:
            assert kw["follow_redirects"] is False and kw["trust_env"] is False
            return client(transport=httpx2.MockTransport(self.respond), **kw)

        def resolve(url: str, **kw: Any) -> tuple[str, str]:
            assert url == "https://clawhub.ai/api/v1/" and kw["allowed_schemes"] == ("https",)
            return "clawhub.ai", "203.0.113.1"

        patch.setattr(hub, "assert_url_is_safe", resolve)
        patch.setattr(hub.httpx2, "Client", new_client)

    def respond(self, req: httpx2.Request) -> httpx2.Response:
        assert req.method == "GET" and str(req.url).startswith(hub.BASE)
        assert not ({"authorization", "cookie"} & set(req.headers)) and req.headers["accept-encoding"] == "identity"
        route = str(req.url).removeprefix(hub.BASE)
        self.visits.append(route)
        mime = "application/zip" if route == ZIP else "application/json"
        assert req.headers["accept"] == mime
        failure = self.failures.get(len(self.visits))
        if isinstance(failure, Exception):
            raise failure
        if failure:
            return httpx2.Response(failure, headers={"Set-Cookie": "a=1; Path=/"})
        if route == ZIP:
            out = io.BytesIO()
            with zipfile.ZipFile(out, "w") as arc:
                arc.writestr("_meta.json", json.dumps(self.meta))
                for name, data in self.files.items():
                    arc.writestr(name, data)
            raw = out.getvalue()
        else:
            raw = json.dumps(self.responses[route]).encode()
        headers = {"Content-Type": mime, "Set-Cookie": "a=1; Path=/", **self.headers}
        return httpx2.Response(self.status, headers=headers, stream=httpx2.ByteStream(self.raw if self.raw is not None else raw))


@pytest.fixture
def public(monkeypatch: pytest.MonkeyPatch) -> Public:
    return Public(monkeypatch)


def test_pinned_source_different_from_local_version(public: Public) -> None:
    source = snapshot(ImportSpec(kind="clawhub", locator=LOCATOR), [])
    assert public.visits == [DETAIL, EXACT, VERIFY, ZIP]
    assert source.repository == "atelier/camera" and source.commit is None
    assert source.roots == {".": [("SKILL.md", ENTRY)]}
    result = inspect(source, "9.0.0")
    assert result.package.version == "9.0.0" and result.metadata["decision"] == "review"
    assert result.metadata["findings"] == [{"code": "registry_warning", "file": "SKILL.md", "level": "review"}]
    proof = result.metadata["registry"]
    assert proof["release"] == RELEASE and proof["archive_sha256"] != proof["reported_sha256"]
    assert proof["warnings"] == ["install_mechanism"]
    assert all(x not in json.dumps(proof) for x in ("untrusted", "legacy-user", "registry-user"))
    public.owner["latestVersion"]["version"] = "9.0.0"
    public.security["hasWarnings"] = False
    public.security["scanners"]["llm"]["dimensions"] = []
    public.verify["card"] = {"available": False}
    public.files.pop("skill-card.md")
    public.exact["version"]["files"].pop()
    fixed = snapshot(ImportSpec(kind="clawhub", locator="@Atelier/CAMERA", release=RELEASE, root="."), [])
    assert fixed.registry and fixed.registry["release"] == RELEASE and fixed.registry["warnings"] == []
    assert inspect(fixed, "1.0.0").metadata["decision"] == "text"


@pytest.mark.parametrize(
    "locator",
    [
        "camera",
        "atelier/camera",
        "@atelier/camera?version=2",
        "@x/../camera",
        "@x/@camera",
        LOCATOR + "/x",
        LOCATOR + "#inline",
        LOCATOR + "?ownerHandle=x",
        LOCATOR.replace("https", "http"),
        LOCATOR.replace(".ai/", ".ai.invalid/"),
        LOCATOR.replace(".ai/", ".ai:443/"),
        LOCATOR.replace(".ai/", ".ai@other/"),
        LOCATOR.replace("/skills/", "/%2f/"),
        "@K/slug",
    ],
)
def test_public_addresses_only(locator: str, public: Public) -> None:
    with pytest.raises(SkillError, match="publisher"):
        hub.fetch(locator, None)
    assert not public.visits


@pytest.mark.parametrize(
    "fields",
    [
        {"revision": "e" * 40},
        {"root": "../other"},
        {"root": "nested"},
        {"paths": ["SKILL.md"]},
        {"release": "stable"},
        {"release": "1.0.0?tag=latest"},
        {"kind": "github", "release": "1.0.0"},
    ],
)
def test_sources_cannot_mix(fields: Json) -> None:
    with pytest.raises((SkillError, ValidationError)):
        ImportSpec.model_validate({"kind": "clawhub", "locator": LOCATOR, **fields})


@pytest.mark.parametrize(
    ("signal", "reason"),
    [
        ("conflict", "conflict"),
        ("missing", "incomplete"),
        ("unknown", "incomplete"),
        ("pending", "incomplete"),
        ("unchecked", "incomplete"),
        ("absent", "incomplete"),
        ("contradiction", "verification"),
        ("moderated", "moderation"),
        ("malicious", "moderation"),
        ("suspicious", "suspicious"),
    ],
)
def test_unresolved_versions_stop_before_download(public: Public, signal: str, reason: str) -> None:
    match signal:
        case "conflict":
            public.security["scanners"]["skillspector"]["normalizedStatus"] = "suspicious"
        case "suspicious":
            public.security["status"] = "suspicious"
            for entry in public.security["scanners"].values():
                entry["normalizedStatus"] = "suspicious"
            public.verify["security"]["status"] = "suspicious"
            public.verify["ok"] = False
        case "absent":
            public.exact["version"]["security"] = None
        case "moderated":
            public.owner["moderation"] = {"isMalwareBlocked": True}
        case "unchecked":
            public.security["hasScanResult"] = False
        case "contradiction":
            public.verify["reasons"] = ["unrecognized"]
        case "missing":
            del public.security["scanners"]["llm"]
        case _:
            public.security["status"] = signal
    src = snapshot(ImportSpec(kind="clawhub", locator=LOCATOR), [])
    assert src.registry and src.registry["reason"] == reason
    assert not src.registry["archive_sha256"] and not src.roots and not src.selected and ZIP not in public.visits


@pytest.mark.parametrize("change", ["owner", "slug", "release", "timestamp", "card", "card_size", "source", "source_path", "extra", "missing", "wrong_meta", "tampered", "nested"])
def test_identity_and_all_three_file_lists_must_match(public: Public, change: str) -> None:
    match change:
        case "owner":
            public.verify["publisherHandle"] = "second"
        case "slug":
            public.owner["skill"]["slug"] = "camera2"
        case "release":
            public.exact["version"]["version"] = "99.0.0"
        case "timestamp":
            public.verify["createdAt"] += 1
        case "card":
            public.verify["card"]["available"] = False
        case "card_size":
            public.verify["card"]["size"] = True
        case "source":
            public.verify["artifact"]["files"][0]["sha256"] = "a" * 64
        case "source_path":
            public.verify["artifact"]["files"].append(listed("SKILL.md", ENTRY))
        case "extra":
            public.files["unlisted.md"] = b"extra"
        case "missing":
            del public.files["skill-card.md"]
        case "wrong_meta":
            public.meta["version"] = "1.1.1"
        case "tampered":
            public.files["SKILL.md"] = ENTRY[:-1] + b"!"
        case "nested":
            public.files["hidden/SKILL.md"] = ENTRY
            for manifest in (public.verify["artifact"], public.exact["version"]):
                manifest["files"].append(listed("hidden/SKILL.md", ENTRY))
    with pytest.raises(SkillError) as e:
        snapshot(ImportSpec(kind="clawhub", locator=LOCATOR), [])
    assert e.value.code == ("INVALID_IMPORT_SOURCE" if change == "nested" else "IMPORT_REVISION_CHANGED")


@pytest.mark.parametrize(
    ("status", "headers", "data", "code"),
    [
        (404, {}, None, "IMPORT_NOT_FOUND"),
        (410, {}, None, "IMPORT_NOT_FOUND"),
        (429, {}, None, "IMPORT_BUSY"),
        (503, {"Retry-After": "60"}, None, "IMPORT_SOURCE_UNAVAILABLE"),
        (409, {}, None, "IMPORT_REVISION_CHANGED"),
        (302, {"Location": "https://other.invalid"}, None, "IMPORT_SOURCE_UNAVAILABLE"),
        (200, {"Content-Type": "text/html"}, None, "IMPORT_SOURCE_UNAVAILABLE"),
        (200, {"Content-Encoding": "gzip"}, None, "IMPORT_SOURCE_UNAVAILABLE"),
        (200, {"Content-Length": "999999999"}, None, "PACKAGE_TOO_LARGE"),
        (200, {"Content-Length": "1"}, None, "IMPORT_SOURCE_UNAVAILABLE"),
        (200, {}, b'{"owner":null,"owner":null}', "IMPORT_SOURCE_UNAVAILABLE"),
        (200, {}, b'{"x":NaN}', "IMPORT_SOURCE_UNAVAILABLE"),
        (200, {}, b"\xff", "IMPORT_SOURCE_UNAVAILABLE"),
        (200, {}, b"[]", "IMPORT_SOURCE_UNAVAILABLE"),
    ],
)
def test_request_failures_are_bounded_and_sanitized(public: Public, status: int, headers: dict[str, str], data: bytes | None, code: str) -> None:
    public.status, public.headers, public.raw = status, headers, data
    with pytest.raises(SkillError) as e:
        hub.fetch(LOCATOR, RELEASE)
    assert e.value.code == code and public.visits == [DETAIL]


def test_cumulative_limits(public: Public, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hub, "MAX_REPORT", 8)
    with pytest.raises(SkillError) as e:
        hub.fetch(LOCATOR, None)
    assert e.value.status == 413
    with httpx2.Client(follow_redirects=False, trust_env=False) as client, pytest.raises(TimeoutError):
        hub._read(client, DETAIL, 0.0)
    assert public.visits == [DETAIL]


@pytest.mark.parametrize(
    ("step", "issue"),
    [(1, httpx2.ConnectTimeout("private")), (2, httpx2.ReadTimeout("private")), (3, 502), (1, 503), (2, 504)],
)
def test_once_per_resolution_retry_only_the_missing_report(public: Public, monkeypatch: pytest.MonkeyPatch, step: int, issue: Exception | int) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(hub, "time", SimpleNamespace(monotonic=lambda: 0.0, sleep=sleeps.append))
    public.failures[step] = issue
    result = hub.fetch(LOCATOR, None)
    visits = [DETAIL, EXACT, VERIFY, ZIP]
    visits.insert(step, visits[step - 1])
    assert public.visits == visits and sleeps == [0.25]
    assert result.proof["release"] == RELEASE and result.files == [("SKILL.md", ENTRY)]


@pytest.mark.parametrize(
    ("failures", "visits"),
    [
        ({1: 502, 2: 503}, [DETAIL, DETAIL]),
        ({1: 504, 4: httpx2.ReadTimeout("private")}, [DETAIL, DETAIL, EXACT, VERIFY]),
        ({2: httpx2.ConnectTimeout("private"), 4: 502}, [DETAIL, EXACT, EXACT, VERIFY]),
        ({4: httpx2.ReadTimeout("private")}, [DETAIL, EXACT, VERIFY, ZIP]),
        ({4: 503}, [DETAIL, EXACT, VERIFY, ZIP]),
    ],
)
def test_no_new_budget_per_report_and_no_download_retry(public: Public, monkeypatch: pytest.MonkeyPatch, failures: dict[int, Exception | int], visits: list[str]) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(hub, "time", SimpleNamespace(monotonic=lambda: 0.0, sleep=sleeps.append))
    public.failures = failures
    with pytest.raises(SkillError) as e:
        hub.fetch(LOCATOR, RELEASE)
    assert e.value.status == 502 and "private" not in str(e.value)
    assert public.visits == visits and sleeps == ([0.25] if len(failures) > 1 else [])


def test_stop_when_remaining_budget_is_too_short(public: Public, monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = iter([0.0, 22.0, 23.1])
    sleeps: list[float] = []
    monkeypatch.setattr(hub, "time", SimpleNamespace(monotonic=lambda: next(ticks), sleep=sleeps.append))
    public.failures[1] = httpx2.ReadTimeout("private")
    with pytest.raises(SkillError) as e:
        hub.fetch(LOCATOR, RELEASE)
    assert e.value.status == 502 and public.visits == [DETAIL] and not sleeps
