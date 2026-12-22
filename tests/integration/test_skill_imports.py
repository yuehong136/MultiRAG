"""Session HTTP through the real asset queue, object store and read-time resolver."""

import io
import json
import zipfile
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
import requests
from sqlalchemy import func, select

from api.db.db_models import SkillOperation, SkillVersion
from api.skills import clawhub, import_sources
from common.app_config import get_app_config
from tests.support.skills_http import bootstrapped_engine as bootstrapped_engine
from tests.support.skills_http import image_http_api as image_http_api
from tests.support.skills_http import image_http_database as image_http_database
from tests.support.skills_http import image_resources as image_resources
from tests.support.skills_http import skill_complete, skill_request
from tests.support.skills_http import skill_http as skill_http

pytestmark = pytest.mark.integration
Json = dict[str, Any]
SHA = "e" * 40


class Studio:
    def __init__(self, env: Json, patch: pytest.MonkeyPatch) -> None:
        self.env = env
        self.flags = get_app_config().skill_use
        self.tenant = env["ids"]["owner"]
        self.patch = patch
        self.id = skill_request(env, "POST", "/spaces", body={"name": "Private skills"})["id"]
        self.base = "/spaces/" + self.id

    def enable(self) -> None:
        for flag in ("discovery", "activation", "imports", "suggest"):
            self.patch.setattr(self.flags, flag, frozenset([self.tenant, self.env["ids"]["other"]]))

    def request(self, suffix: str, source: Json | None = None, files: list[bytes] | None = None, *, key: str = "", role: str = "owner", status: int = 200) -> Json:
        token = self.env["skill_api_token"] if role == "key" else self.env["tokens"][role]
        headers = {"Authorization": "Bearer " + token}
        if key:
            headers["Idempotency-Key"] = key
        parts: list[Any] = [("source", (None, json.dumps(source)))] if source else []
        for data in files or []:
            parts.append(("file", ("upload", data)))
        r = requests.request("POST" if source else "GET", self.env["base"] + "/api/v1/skill-assets" + self.base + suffix, headers=headers, files=parts, timeout=60)
        assert r.status_code == status, (r.status_code, r.text[:180])
        assert "no-store" in r.headers["Cache-Control"] and r.headers["X-Skills-Protocol"] == "multirag-assets-v1"
        return r.json()["data"]

    def activate(self, result: Json, key: str, active: bool = True) -> None:
        url = self.base + "/skills/" + result["skill_id"]
        skill = skill_request(self.env, "GET", url)["skill"]
        body = {"version_id": result["version_id"] if active else None, "revision": skill["revision"]}
        op = skill_request(self.env, "PUT", url + "/active-version", body=body, key=key, expected=202)
        skill_complete(self.env, op)
        assert skill_request(self.env, "GET", url)["skill"]["active_version_id"] == body["version_id"]

    def discover(self) -> list[Json]:
        body = {"host": "agent", "provider": "assets", "space_id": self.id, "query": ""}
        r = requests.post(self.env["base"] + "/api/v1/skill-use/discover", headers={"Authorization": "Bearer " + self.env["tokens"]["owner"]}, json=body, timeout=30)
        assert r.status_code == 200
        return r.json()["data"]["items"]


def pinned(spec: Json, report: Json) -> Json:
    return {**spec, "revision": report["revision"], "root": report["selected"], "expected": report["review"]["receipt"]}


def test_public_repo_replays_one_pin_not_siblings_and_does_not_grant_use(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    w = Studio(skill_http, monkeypatch)
    spec = {"kind": "github", "locator": "star/game"}
    paths = ["skills/lan", "skills/lan/pose", "skills/teal"]
    calls: list[str] = []

    def github(repo: import_sources.Repository) -> bytes:
        calls.append(repo.ref)
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as z:
            z.comment = SHA.encode()
            for path in paths:
                name = path.rpartition("/")[2]
                z.writestr(f"game/{path}/SKILL.md", f"---\nname: {name}\ndescription: Test asset\n---\n{name} instruction")
            z.writestr("game/skills/lan/references/look.md", "Teal")
        return data.getvalue()

    monkeypatch.setattr(import_sources, "_download", github)
    show = "/imports/preview"
    add = "/imports/install"
    w.request(show, spec, status=403)
    w.enable()
    w.request(show, spec, role="other", status=404)
    w.request(show, spec, role="key", status=403)
    w.request(add, spec, key="no-preview", status=422)
    assert not calls
    catalog = w.request(show, spec)
    assert catalog["revision"] == SHA and not catalog["review"] and [i["path"] for i in catalog["choices"]] == paths
    pick = {**spec, "revision": SHA, "root": paths[0]}
    report = w.request(show, pick)
    details = report["review"]
    assert details["inspection"]["revision"] == SHA and details["difference"]["added"] == ["SKILL.md", "references/look.md"]
    assert details["inspection"]["guidance"] and details["inspection"]["decision"] == "text"
    assert not list(skill_http["client"].list_objects(skill_http["bucket"], recursive=True))
    submit = pinned(spec, report)
    w.request(add, {**submit, "root": paths[1]}, key="swapped", status=409)
    w.request(add, {**submit, "locator": "other/game"}, key="swapped-repo", status=409)
    assert calls == ["HEAD", SHA, SHA, SHA]
    with ThreadPoolExecutor(2) as pool:
        first, again = pool.map(lambda _: w.request(add, submit, key="same-click", status=202), range(2))
    assert first["operation_id"] == again["operation_id"]
    assert w.request(add, {**submit, "version": "1.0.1"}, key="same-click", status=409)["error_code"] == "IDEMPOTENCY_CONFLICT"
    done = skill_complete(w.env, first)["result"]
    assert not w.discover()
    vid = done["version_id"]
    receipt = f"/versions/{vid}/inspection"
    assert w.request(receipt)["inspection"] == details["inspection"]
    w.request(receipt, role="other", status=404)
    assert not w.env["skill_calls"]
    with skill_http["engine"].connect() as db:
        assert db.scalar(select(func.count()).select_from(SkillOperation).where(SkillOperation.space_id == w.id)) == 1
        version = db.execute(select(SkillVersion.manifest, SkillVersion.content_digest).where(SkillVersion.id == vid)).one()
        assert version.content_digest == details["digest"] and version.manifest["inspection"] == details["inspection"]
        assert "instruction" not in str(version.manifest)
    w.activate(done, "manual")
    assert [x["name"] for x in w.discover()] == ["lan"]
    assert w.request(add, submit, key="same-click", status=202)["operation_id"] == first["operation_id"]
    assert w.request(show, pick)["review"]["conflict"]
    download = skill_request(w.env, "GET", w.base + f"/versions/{vid}/download")
    with zipfile.ZipFile(io.BytesIO(download)) as archive:
        assert sorted(archive.namelist()) == ["SKILL.md", "references/look.md"] and archive.read("references/look.md") == b"Teal"
    skill_complete(w.env, skill_request(w.env, "DELETE", w.base, key="remove", expected=202))
    w.request(receipt, status=404)
    assert not list(w.env["client"].list_objects(w.env["bucket"], recursive=True))


def test_changed_media_and_dependency_baselines_require_review(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    w = Studio(skill_http, monkeypatch)
    w.enable()
    show, add = "/imports/preview", "/imports/install"
    spec = {"kind": "markdown"}
    first = b"---\nname: lan\ndescription: actor\nrequires-skills: [pose]\n---\nfirst"
    pending = w.request(show, spec, [first])
    assert pending["review"]["related"][0]["status"] == "missing"
    pick = pinned(spec, pending)
    w.request(add, pick, [first + b"changed"], key="race", status=409)
    created = skill_complete(w.env, w.request(add, pick, [first], key="first", status=202))["result"]
    w.activate(created, "manual-lan")
    other = b"---\nname: pose\ndescription: pose\nrequires-skills: [lan]\n---\nsecond"
    dep = pinned(spec, w.request(show, spec, [other]))
    dependent = skill_complete(w.env, w.request(add, dep, [other], key="pose", status=202))["result"]
    changed = {"kind": "directory", "paths": ["folder/SKILL.md", "folder/scripts/card.py"], "version": "1.0.1"}
    files = [first.replace(b"[pose]", b"[pose, pose@3.0.0]"), b"import PIL\n"]
    stale = w.request(show, changed, files)
    w.activate(dependent, "manual-pose")
    w.request(add, pinned(changed, stale), files, key="stale", status=409)
    fresh = w.request(show, changed, files)
    detail = fresh["review"]
    assert {e["status"] for e in detail["related"]} == {"found", "cycle", "mismatch"}
    diff = detail["difference"]
    assert diff["changed"] == ["SKILL.md"] and diff["added"] == ["scripts/card.py"]
    assert diff["previous"]["id"] == created["version_id"] and "python:PIL" in diff["new_requirements"]
    assert "script" in diff["new_findings"] and diff["source_changed"]
    sample = {"kind": "directory", "paths": ["folder/SKILL.md", "folder/scripts/export.sh"], "version": "1.0.1"}
    safe = w.request(show, sample, [first, b'rm -r build > "$HOME" # $ART'])
    assert safe["review"]["inspection"]["decision"] == "review"
    dynamic = [first, b'rm --rec build 2>&1 "$ART"']
    flagged = w.request(show, sample, dynamic)
    assert flagged["review"]["inspection"]["decision"] == "blocked" and "$ART" not in str(flagged)
    assert w.request(add, pinned(sample, flagged), dynamic, key="blocked", status=422)["error_code"] == "IMPORT_BLOCKED"
    danger = w.request(show, changed, [first, b"rm -rf ~"])
    assert danger["review"]["inspection"]["decision"] == "blocked"
    assert w.request(add, pinned(changed, danger), [first, b"rm -rf ~"], key="no", status=422)["error_code"] == "IMPORT_BLOCKED"
    result = skill_complete(w.env, w.request(add, pinned(changed, fresh), files, key="new", status=202))["result"]
    assert result["skill_id"] == created["skill_id"] and result["version_id"] != created["version_id"]
    assert next(it for it in w.discover() if it["name"] == "lan")["version"] == "1.0.0"
    w.activate(created, "deactivate-lan", False)
    assert not any(it["name"] == "lan" for it in w.discover())


def test_inactive_comparison_never_resolves_dependencies_and_is_part_of_approval(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    w = Studio(skill_http, monkeypatch)
    w.enable()
    show, add = "/imports/preview", "/imports/install"
    first = {"kind": "markdown", "version": "1.0.0"}
    one = b"---\nname: pose\ndescription: hand pose\n---\nRecord the wrist."
    two = one + b" Mark the occluded fingertip."
    approval = pinned(first, w.request(show, first, [one]))
    v1 = skill_complete(w.env, w.request(add, approval, [one], key="initial-pose", status=202))["result"]
    next_spec = {**first, "version": "2.0.0"}
    other = b"---\nname: hero\ndescription: actor\nrequires-skills: [pose]\n---\nReference."
    assert w.request(show, first, [other])["review"]["related"][0]["status"] == "missing"
    assert not any(it["name"] == "pose" for it in w.discover())
    a = w.request(show, next_spec, [two])
    changes = a["review"]["difference"]
    assert changes["previous"]["id"] == v1["version_id"] and changes["previous"]["active"] is False
    assert changes["changed"] == ["SKILL.md"] and not changes["added"]
    w.activate(v1, "changed-status")
    w.request(add, pinned(next_spec, a), [two], key="obsolete-baseline", status=409)
    b = w.request(show, next_spec, [two])
    assert b["review"]["difference"]["previous"].get("active", True)
    assert a["review"]["receipt"] != b["review"]["receipt"]
    v2 = skill_complete(w.env, w.request(add, pinned(next_spec, b), [two], key="new-pose", status=202))["result"]
    future = {**first, "version": "3.0.0"}
    assert w.request(show, future, [two])["review"]["difference"]["previous"]["id"] == v1["version_id"]
    w.activate(v1, "disable-pose", False)
    assert w.request(show, future, [one])["review"]["difference"]["previous"]["id"] == v2["version_id"]
    assert w.request(show, first, [other])["review"]["related"][0]["status"] == "missing"


def test_registry_rechecks_release_and_uses_the_existing_install_receipt(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    w = Studio(skill_http, monkeypatch)
    spec: Json = {"kind": "clawhub", "locator": "@studio/lan", "version": "1.0.0"}
    loc = "/imports/preview"
    add = "/imports/install"
    calls: list[str | None] = []
    entry = b"---\nname: lan\ndescription: Compare a held camera pose.\n---\nHold six frames."
    proof: Json = {
        "release": "3.1.1",
        "published_at": 1797134498242,
        "license": "MIT-0",
        "verified": True,
        "clawscan": "clean",
        "status": "clean",
        "skillspector": "clean",
        "warnings": ["install_mechanism"],
        "checked_at": 1797134666735,
        "reason": None,
        "archive_sha256": "e" * 64,
        "publisher_sha256": "7" * 64,
        "reported_sha256": "1" * 64,
    }

    def fetch(locator: str, release: str | None) -> clawhub.Release:
        assert locator == "@studio/lan"
        calls.append(release)
        return clawhub.Release("studio/lan", proof.copy(), [] if proof["reason"] else [("SKILL.md", entry)])

    monkeypatch.setattr(clawhub, "fetch", fetch)
    w.request(loc, spec, status=403)
    w.enable()
    w.request(loc, spec, role="other", status=404)
    w.request(loc, spec, role="key", status=403)
    w.request(loc, spec, [entry], status=422)
    w.request(loc, {**spec, "revision": SHA}, status=422)
    w.request(loc, {**spec, "locator": "lan"}, status=422)
    assert not calls
    result = w.request(loc, spec)
    review = result["review"]
    assert result["repository"] == "studio/lan" and result["selected"] == "."
    assert review["inspection"]["registry"] == proof and review["version"] == "1.0.0"
    assert not result["revision"] and "rejected" not in result
    missing = pinned(spec, result)
    w.request(add, missing, key="floating", status=422)
    assert calls == [None]
    submit = {**missing, "release": "3.1.1"}
    for key in ("publisher_sha256", "archive_sha256", "reported_sha256", "checked_at"):
        old = proof[key]
        proof[key] = 1797134666740 if key == "checked_at" else "5" * 64
        assert w.request(add, submit, key="changed-" + key, status=409)["error_code"] == "IMPORT_CHANGED"
        proof[key] = old
    proof.update({"reason": "conflict", "skillspector": "suspicious", "archive_sha256": None})
    rejected = w.request(loc, {**spec, "release": "3.1.1"})
    assert rejected["rejected"] == proof and not rejected["choices"] and not rejected["selected"] and not rejected["review"]
    assert w.request(add, submit, key="blocked", status=422)["error_code"] == "IMPORT_BLOCKED"
    assert not list(skill_http["client"].list_objects(skill_http["bucket"], recursive=True))
    with skill_http["engine"].connect() as db:
        assert not db.scalar(select(func.count()).select_from(SkillOperation).where(SkillOperation.space_id == w.id))
    proof.update({"reason": None, "skillspector": "clean", "archive_sha256": "e" * 64})
    first = w.request(add, submit, key="install", status=202)
    installed = skill_complete(w.env, first)["result"]
    assert not w.discover()
    receipt = f"/versions/{installed['version_id']}/inspection"
    assert w.request(receipt)["inspection"] == review["inspection"]
    w.request(receipt, role="other", status=404)
    assert w.request(add, submit, key="install", status=202)["operation_id"] == first["operation_id"]
    assert set(calls[1:]) == {"3.1.1"}
    proof.update({"publisher_sha256": "3" * 64})
    changed = w.request(loc, {**spec, "version": "1.1.0"})
    assert changed["review"]["difference"]["source_changed"]
    assert not skill_http["skill_calls"]
