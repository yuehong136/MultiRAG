"""Exercise the porting tools with isolated Git repositories and actual receipt files."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import ragflow_batch as batch
from scripts.ragflow_source import PIN, PORTING_MAP, Record, commit, git, history, read_object, replay, source


def save(path: Path, data: Record) -> None:
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(batch.encode(data), encoding="utf-8")


def repository(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "Batch Test")
    git(path, "config", "user.email", "batch@example.invalid")
    git(path, "config", "commit.gpgSign", "false")
    git(path, "config", "core.hooksPath", str(path / "no-hooks"))
    return path


def change(repo: Path, title: str, name: str, text: str) -> str:
    path = repo / name
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", title)
    return commit(repo, "HEAD")


def test_frozen_merge_rename_history_and_revert(tmp_path: Path) -> None:
    upstream = repository(tmp_path / "upstream")
    base = change(upstream, "start", "old name.go", "package old\n")
    git(upstream, "checkout", "-qb", "feature")
    side = change(upstream, "side", "web/app.ts", "initial")
    git(upstream, "checkout", "-q", "main")
    git(upstream, "mv", "old name.go", "new name.go")
    renamed = change(upstream, "move", "extra.py", "pass")
    git(upstream, "merge", "--no-ff", "-qm", "merge web", "feature")
    merged = commit(upstream, "HEAD")
    fixed = change(upstream, "fix: follow-up", "new name.go", "package new")
    reverted = change(upstream, f"Revert change\n\nThis reverts commit {renamed}.", "other", "reverted")
    change(upstream, "after freeze", "extra.py", "changed")
    with pytest.raises(ValueError, match="first-parent"):
        source(upstream, side, reverted, 2)
    with pytest.raises(ValueError, match="positive"):
        source(upstream, base, reverted, 0)
    frozen = source(upstream, base, reverted, 2)
    assert [item["sha"] for item in frozen["items"]] == [renamed, merged]
    assert ["R100", "old name.go", "new name.go"] in frozen["items"][0]["paths"]
    assert frozen["items"][0]["reviewSplit"]
    assert frozen["items"][1]["paths"] == [["A", "web/app.ts"]]
    assert frozen["items"][1]["parent"] == renamed
    assert batch.changed_files(upstream, merged) == {"web/app.ts"}
    assert source(upstream, base, reverted, 20)["sharedPaths"] == {"new name.go": [1, 3]}
    assert source(upstream, reverted, reverted, 20)["items"] == []
    later = batch.later_changes(upstream, frozen)
    assert [(x["sha"], x["reason"]) for x in later[renamed]] == [(fixed, "possible-fix"), (reverted, "reference")]
    ledger = tmp_path / "docs/ragflow-porting/batch.md"
    ledger.parent.mkdir(parents=True)
    ledger.write_text(f"延期到 {renamed[:8]}\n{merged} 兼容退出\n", encoding="utf-8")
    assert history(tmp_path, [renamed, merged])[renamed][0]["line"] == 1
    assert history(tmp_path, [merged])[merged][0]["line"] == 2


@dataclass
class Case:
    upstream: Path
    backend: Path
    web: Path
    folder: Path
    dispatch: Record
    decisions: Record

    def reviews(self, n: int, name: str = "main") -> Record:
        return self.decisions["items"][n - 1]["capabilities"][name]["reviews"]

    def check(self) -> Record:
        save(self.folder / "dispatch.json", self.dispatch)
        save(self.folder / "acceptance.json", self.decisions)
        return batch.check(self.upstream, self.backend, self.web, self.folder)


@pytest.fixture
def case(tmp_path: Path) -> Case:
    upstream, backend, web = (repository(tmp_path / name) for name in ("upstream", "backend", "web"))
    pin = change(web, "web", "page.ts", "hello")
    change(web, "development", "page.ts", "new")
    go = change(backend, "run", "internal/service.go", "package service")
    python = change(backend, "resume", "core/worker.py", "def resume(): pass")
    tested = change(backend, "backend", PIN, json.dumps({"ref": pin}))
    start = change(upstream, "base", "start", "initial")
    change(upstream, "new capability", "internal/service.go", "new feature")
    change(upstream, "fix behavior", "internal/service.go", "fix")
    upper = change(upstream, "consumer", "web/page.ts", "new")
    (upstream / "internal/service.go").write_text("uncommitted", encoding="utf-8")
    frozen = batch.plan(upstream, backend, web, start, upper, 20)
    assert frozen["versions"]["consumerPin"] == pin != frozen["versions"]["web"]["head"]
    assert frozen["items"][0]["reviewPythonFromGo"]
    folder = tmp_path / "batch"
    batch.initialize(folder, frozen)
    dispatch = read_object(folder / "dispatch.json")
    decisions = read_object(folder / "acceptance.json")
    dispatch["dispatchedLast"] = upper
    for item in dispatch["items"]:
        item["work"][0]["owner"] = "A"
    assert dispatch["schema"] == decisions["schema"] == frozen["schema"] == 3
    assert dispatch["items"][0]["work"][0]["retirement"] == {"scope": "", "candidates": {}}
    assert decisions["items"][0]["capabilities"]["main"]["retirement"] == {"reason": "", "evidence": [], "items": {}}
    dispatch["items"][1]["work"].append({**dispatch["items"][1]["work"][0], "capability": "resume", "owner": "B", "writes": ["backend/core/worker.py"], "requires": ["main"]})
    for item in dispatch["items"]:
        for work in item["work"]:
            work["retirement"] = {"scope": "Check worker routes and UI defaults", "candidates": {}}
    decisions["items"][1]["capabilities"]["resume"] = batch.capability_template(frozen["items"][1])
    for owner in ("A", "B"):
        receipt = batch.handoff(dispatch, owner)
        for job in receipt["items"]:
            candidate = go if owner == "A" else python
            job.update(state="ready", evidence=["run.log"], backend=[candidate] if job["n"] != 3 else [], web=[pin] if job["n"] == 3 else [])
        save(folder / "handoffs" / f"{owner}.json", receipt)
    (folder / "run.log").write_text("fixture evidence", encoding="utf-8")
    for decision in decisions["items"]:
        decision.update(state="accepted", note="reviewed", evidence=["run.log"], testedBackend=tested, testedWeb=pin if decision["n"] == 3 else "")
        for name, cap in decision["capabilities"].items():
            cap["upstream"] = "worker." + name
            cap["retirement"].update(reason="No replaced worker routes or defaults", evidence=["run.log"])
            if "syncCost" in cap:
                cap["syncCost"] = "Check worker retry on changes to service cancellation"
            for stack, review in cap["reviews"].items():
                if stack == "web" and decision["n"] != 3:
                    review.update(state="not-applicable", reason="internal worker, no UI or API change", evidence=["run.log"])
                    continue
                existing = stack == ("go" if name == "resume" else "python")
                target = {"go": "internal/service.go", "python": "core/worker.py", "web": "page.ts"}[stack]
                review.update(state="verified-existing" if existing else "implemented", targets=[target], regression="cancel during " + name, reason="reviewed behavior", evidence=["run.log"])
    return Case(upstream, backend, web, folder, dispatch, decisions)


def test_independent_cursors_and_recovery(case: Case) -> None:
    second = case.decisions["items"][1]
    second["state"] = "partial"
    report = case.check()
    assert report["continuousCount"] == 1
    assert report["continuousLocalAcceptanceLast"] == case.dispatch["items"][0]["sha"]
    assert report["gaps"] == [2] and report["acceptedAfterGap"] == [3]
    assert report["dispatchedLast"] == case.dispatch["items"][2]["sha"]
    second["state"] = "accepted"
    assert case.check()["continuousCount"] == 3
    assert report["remoteCi"] == "unverified"


def test_additions_also_require_independent_retirement_evidence(case: Case) -> None:
    scope = read_object(case.folder / "scope.json")
    assert scope["items"][0]["paths"] == [["A", "internal/service.go"]]
    assert scope["retirementReview"] == {"required": "per-capability", "oldPaths": {}}
    job = case.dispatch["items"][0]["work"][0]
    job["retirement"]["scope"] = " "
    with pytest.raises(ValueError, match="missing retirement scope"):
        batch.handoff(case.dispatch, "A")
    with pytest.raises(ValueError, match="missing retirement scope"):
        case.check()
    job["retirement"]["scope"] = "old worker defaults"
    decision = case.decisions["items"][1]
    review = decision["capabilities"]["resume"].pop("retirement")
    with pytest.raises(ValueError, match="resume retirement: missing review"):
        case.check()
    decision["capabilities"]["resume"]["retirement"] = review
    review["evidence"] = []
    with pytest.raises(ValueError, match="resume retirement: missing evidence"):
        case.check()
    decision["state"] = "blocked"
    report = case.check()
    assert report["continuousCount"] == 1 and report["gaps"] == [2] and report["acceptedAfterGap"] == [3]


def review_legacy(case: Case, candidate: Record, state: str) -> Record:
    job = case.dispatch["items"][1]["work"][1]
    job["retirement"] = {"scope": "model registration, defaults and consumers", "candidates": {"legacy": candidate}}
    assert batch.handoff(case.dispatch, "B")["items"][0]["retirement"] == {"legacy": "pending"}
    path = case.folder / "handoffs/B.json"
    receipt = read_object(path)
    receipt["items"][0]["retirement"] = {"legacy": state}
    save(path, receipt)
    review = case.decisions["items"][1]["capabilities"]["resume"]["retirement"]
    review["reason"] = "model service closure notice and registered consumer inventory"
    result = {"state": state, "evidence": ["run.log"], "regression": "reject old registration, existing jobs read the replacement", "migration": "no active bindings or stored vectors"}
    review["items"]["legacy"] = result
    return result


def test_retirement_matches_dispatch_and_receipt_per_capability(case: Case) -> None:
    old = {"stack": "python", "path": "core/obsolete.py"}
    result = review_legacy(case, old, "verified-absent")
    assert case.check()["continuousCount"] == 3
    old["path"] = "core/worker.py"
    with pytest.raises(ValueError, match="verified-absent conflicts"):
        case.check()
    old["path"] = "../worker.py"
    with pytest.raises(ValueError, match="invalid retirement path"):
        case.check()
    old["path"] = "core/obsolete.py"
    result["state"] = "retained"
    with pytest.raises(ValueError, match="inconsistent disposition"):
        case.check()
    result["state"] = "verified-absent"
    result["evidence"] = ["absent.log"]
    with pytest.raises(ValueError, match="legacy: unavailable evidence"):
        case.check()
    case.decisions["items"][1]["capabilities"]["resume"]["retirement"]["items"].clear()
    with pytest.raises(ValueError, match="candidates must match"):
        case.check()


def test_each_retirement_candidate_requires_its_own_decision_and_regression(case: Case) -> None:
    review_legacy(case, {"stack": "python", "path": "core/obsolete.py"}, "verified-absent")
    case.dispatch["items"][1]["work"][1]["retirement"]["candidates"]["old-go"] = {"stack": "go", "path": "internal/service.go", "entry": "func StartV1("}
    path = case.folder / "handoffs/B.json"
    receipt = read_object(path)
    receipt["items"][0]["retirement"]["old-go"] = "pending"
    save(path, receipt)
    review = case.decisions["items"][1]["capabilities"]["resume"]["retirement"]
    review["items"]["old-go"] = {"state": "pending", "evidence": ["run.log"], "migration": "no v1 consumers"}
    with pytest.raises(ValueError, match="old-go: unresolved"):
        case.check()
    receipt["items"][0]["retirement"]["old-go"] = review["items"]["old-go"]["state"] = "verified-absent"
    save(path, receipt)
    with pytest.raises(ValueError, match="old-go: missing regression"):
        case.check()
    review["items"]["old-go"]["regression"] = "no v1 start, current worker starts once"
    assert case.check()["continuousCount"] == 3


@pytest.mark.parametrize("whole_file", [True, False])
def test_retired_driver_or_catalog_entry_requires_actual_removal_and_no_reintroduction(case: Case, whole_file: bool) -> None:
    name = "core/retired.py" if whole_file else "configs/providers.json"
    old: Record = {"stack": "python", "path": name}
    if not whole_file:
        old["entry"] = '"old-model"'
    previous = change(case.backend, "old model", name, '["old-model", "current"]')
    if whole_file:
        (case.backend / name).unlink()
        removed = change(case.backend, "remove obsolete driver", "core/worker.py", "def resume(): return True")
    else:
        removed = change(case.backend, "drop one registration", name, '["current"]')
    for item in case.decisions["items"]:
        item["testedBackend"] = removed
    review = case.reviews(2, "resume")["python"]
    review["targets"].append(name)
    result = review_legacy(case, old, "removed")
    path = case.folder / "handoffs/B.json"
    receipt = read_object(path)
    receipt["items"][0]["backend"].append(previous)
    save(path, receipt)
    with pytest.raises(ValueError, match="no candidate removed"):
        case.check()
    receipt["items"][0]["backend"].append(removed)
    save(path, receipt)
    result["migration"] = ""
    with pytest.raises(ValueError, match="missing migration"):
        case.check()
    result["migration"] = "tenant defaults switched and no index bindings remain"
    assert case.check()["continuousCount"] == 3
    receipt["items"][0]["retirement"]["legacy"] = result["state"] = "verified-absent"
    save(path, receipt)
    with pytest.raises(ValueError, match="cannot be verified-absent"):
        case.check()
    receipt["items"][0]["retirement"]["legacy"] = result["state"] = "removed"
    save(path, receipt)
    change(case.backend, "silently restore obsolete registration", name, '["old-model"]')
    for item in case.decisions["items"]:
        item["reuse"] = "prior combination"
    with pytest.raises(ValueError, match="removed conflicts"):
        case.check()


def test_retained_consumer_needs_evidence_exit_and_reporting(case: Case) -> None:
    old = {"stack": "python", "path": "core/worker.py", "entry": "def resume("}
    result = review_legacy(case, old, "retained")
    result["consumer"] = "deployed private workers still resume stored jobs"
    with pytest.raises(ValueError, match="missing consumer or exitWhen"):
        case.check()
    result["exitWhen"] = "drain last v1 queue"
    result["regression"] = "replay stored v1 job, disallow new v1 jobs"
    report = case.check()
    assert report["limits"] == [{"n": 2, "capability": "resume", "stack": "python", "candidate": "legacy", "state": "retained", "reason": result["consumer"], "exitWhen": result["exitWhen"]}]
    old["entry"] = "missing"
    with pytest.raises(ValueError, match="retained conflicts"):
        case.check()


def test_web_retirement_checks_pin_instead_of_development_head(case: Case) -> None:
    old = {"stack": "web", "path": "page.ts", "entry": "hello"}
    review_legacy(case, old, "verified-absent")
    with pytest.raises(ValueError, match="missing testedWeb"):
        case.check()
    case.decisions["items"][1]["testedWeb"] = case.decisions["items"][2]["testedWeb"]
    with pytest.raises(ValueError, match="verified-absent conflicts"):
        case.check()
    old["entry"] = "new"
    assert case.check()["continuousCount"] == 3


def test_go_only_source_requires_python_decision(case: Case) -> None:
    reviews = case.reviews(1)
    reviews["python"]["state"] = "pending"
    with pytest.raises(ValueError, match="python: unresolved"):
        case.check()
    reviews["python"].update(state="not-applicable", reason="")
    with pytest.raises(ValueError, match="python: unresolved"):
        case.check()
    del reviews["python"]
    with pytest.raises(ValueError, match="incomplete stack"):
        case.check()


def test_same_file_capabilities_cannot_share_a_commit_level_review(case: Case) -> None:
    decision = case.decisions["items"][1]
    decision["reviews"] = case.reviews(2)
    resume = decision["capabilities"].pop("resume")
    with pytest.raises(ValueError, match="capability reviews must match"):
        case.check()
    decision["capabilities"]["resume"] = resume
    python = resume["reviews"].pop("python")
    with pytest.raises(ValueError, match="resume: incomplete stack"):
        case.check()
    resume["reviews"]["python"] = python
    python["state"] = "pending"
    with pytest.raises(ValueError, match="resume python: unresolved"):
        case.check()
    decision["state"] = "partial"
    report = case.check()
    assert report["continuousCount"] == 1 and report["gaps"] == [2] and report["acceptedAfterGap"] == [3]
    decision["state"] = "accepted"
    python.update(state="implemented", evidence=[])
    with pytest.raises(ValueError, match="resume python: missing evidence"):
        case.check()
    python["evidence"] = ["run.log"]
    assert case.check()["continuousCount"] == 3


def test_go_only_or_sibling_receipt_cannot_prove_python_implementation(case: Case) -> None:
    path = case.folder / "handoffs/B.json"
    receipt = read_object(path)
    resume = receipt["items"][0]
    other = case.folder / "handoffs/A.json"
    main = read_object(other)
    go = main["items"][1]["backend"][0]
    main["items"][1]["backend"].extend(resume["backend"])
    save(other, main)
    resume["backend"] = []
    save(path, receipt)
    with pytest.raises(ValueError, match="resume python: missing implementation commit"):
        case.check()
    resume["backend"] = [go]
    save(path, receipt)
    with pytest.raises(ValueError, match="resume python: no implementation commit touching"):
        case.check()
    case.reviews(2, "resume")["python"]["targets"] = ["internal/service.go"]
    with pytest.raises(ValueError, match="resume python: Go target"):
        case.check()


def test_python_exclusion_is_visible_even_if_sibling_is_implemented(case: Case) -> None:
    case.reviews(2)["python"].update(state="not-applicable", reason="Go compiler change")
    assert case.check()["limits"] == [{"n": 2, "capability": "main", "stack": "python", "state": "not-applicable", "reason": "Go compiler change"}]
    case.reviews(2)["python"]["evidence"] = []
    with pytest.raises(ValueError, match="main python: missing evidence"):
        case.check()


def test_web_candidates_and_pin_are_checked_on_each_capability(case: Case) -> None:
    receipt = case.folder / "handoffs/B.json"
    data = read_object(receipt)
    pin = case.decisions["items"][2]["testedWeb"]
    data["items"][0]["web"] = [pin]
    save(receipt, data)
    case.decisions["items"][1]["testedWeb"] = pin
    review = case.reviews(2, "resume")["web"]
    with pytest.raises(ValueError, match="resume: Web changes require"):
        case.check()
    review.update(state="implemented", reason="resume button", targets=["page.ts"], regression="resume click")
    assert case.check()["continuousCount"] == 3
    case.reviews(2)["web"].update(review)
    with pytest.raises(ValueError, match="main web: missing implementation commit"):
        case.check()


def test_mapping_and_entry_regression_required_for_existing_python(case: Case) -> None:
    cap = case.decisions["items"][0]["capabilities"]["main"]
    for key, message in (("upstream", "missing upstream"), ("syncCost", "missing syncCost")):
        old = cap.pop(key)
        with pytest.raises(ValueError, match=message):
            case.check()
        cap[key] = old
    python = case.reviews(1)["python"]
    python["regression"] = " "
    with pytest.raises(ValueError, match="python: missing entry regression"):
        case.check()
    python["regression"] = "worker retry"
    python["targets"] = []
    with pytest.raises(ValueError, match="python: missing or invalid targets"):
        case.check()
    (case.backend / "core/next.py").write_text("pass", encoding="utf-8")
    python["targets"] = ["core/next.py"]
    with pytest.raises(ValueError, match="absent from tested tree"):
        case.check()
    python["targets"] = ["core/worker.py"]
    assert case.check()["continuousCount"] == 3


def test_rename_coverage_mapping_hints_and_config_review(tmp_path: Path) -> None:
    repo = repository(tmp_path / "repo")
    index = repo / PORTING_MAP
    index.parent.mkdir(parents=True)
    index.write_text("| `internal/{handler,service}/work.go` |\n| `internal/queue/` |\n| `internal/queues/` |\n", encoding="utf-8")
    old, new = "internal/service/work.go", "internal/queue/run.go"
    base = change(repo, "initial", old, "package work")
    (repo / "internal/queue").mkdir()
    git(repo, "mv", old, new)
    moved = change(repo, "move", "api/task.py", "pass")
    config = change(repo, "defaults", "conf/run.yaml", "retry: true")
    web = tmp_path / "absent"
    frozen = batch.plan(repo, repo, web, base, config, 2)
    assert frozen["mappingIndex"] == {"file": PORTING_MAP, "lines": {moved: [1, 2]}}
    assert frozen["webReviewItems"] == [1, 2]
    folder = tmp_path / "batch"
    batch.initialize(folder, frozen)
    for item in read_object(folder / "acceptance.json")["items"]:
        assert set(item["capabilities"]["main"]["reviews"]) == {"go", "python", "web"}
    dispatch = read_object(folder / "dispatch.json")
    dispatch["dispatchedLast"] = moved
    job = dispatch["items"][0]["work"][0]
    job["owner"] = "A"
    job["retirement"]["scope"] = "check old worker path"
    assert job["sourcePaths"] == sorted((old, new, "api/task.py"))
    job["sourcePaths"].remove(old)
    save(folder / "dispatch.json", dispatch)
    with pytest.raises(ValueError, match=r"unassigned source paths.*work\.go"):
        batch.check(repo, repo, web, folder)
    job["sourcePaths"].append("unrelated.go")
    save(folder / "dispatch.json", dispatch)
    with pytest.raises(ValueError, match="invalid sourcePaths"):
        batch.check(repo, repo, web, folder)
    assert batch.changed_files(repo, moved) == {old, new, "api/task.py"}


def test_schema_mismatch_cannot_fall_back_to_legacy_reviews(case: Case) -> None:
    case.decisions["schema"] = 2
    with pytest.raises(ValueError, match=r"acceptance\.json: expected schema 3"):
        case.check()
    case.decisions["schema"] = 3
    path = case.folder / "handoffs/B.json"
    receipt = read_object(path)
    receipt["schema"] = 1
    save(path, receipt)
    with pytest.raises(ValueError, match=r"B\.json: expected schema 3"):
        case.check()
    receipt["schema"] = 4
    save(path, receipt)
    with pytest.raises(ValueError, match="unsupported schema"):
        case.check()


def test_retirement_hints_are_frozen_and_cannot_be_downgraded(case: Case) -> None:
    path = case.folder / "scope.json"
    frozen = read_object(path)
    frozen["retirementReview"]["oldPaths"] = {frozen["last"]: ["unrelated.go"]}
    save(path, frozen)
    with pytest.raises(ValueError, match="retirementReview differs from Git"):
        case.check()
    frozen["schema"] = case.dispatch["schema"] = case.decisions["schema"] = 2
    save(path, frozen)
    with pytest.raises(ValueError, match="retirementReview requires schema 3"):
        case.check()


def test_parent_review_uses_first_parent_and_existing_paths(tmp_path: Path) -> None:
    repo = repository(tmp_path / "repo")
    base = change(repo, "introduce worker", "worker.py", 'if cfg["use_raptor"]: run_raptor()')
    renamed = change(repo, "rename flag", "worker.py", 'if cfg["do_raptor"]: run_raptor()')
    git(repo, "mv", "worker.py", "finalizer.py")
    moved = change(repo, "move worker", "README.md", "initial")
    (repo / "finalizer.py").unlink()
    removed = change(repo, "remove worker", "README.md", "updated")
    (repo / "other.py").write_text("pass", encoding="utf-8")
    upper = change(repo, "docs and new file", "README.md", "new docs")
    (repo / "worker.py").write_text("uncommitted", encoding="utf-8")

    plan = batch.brief(batch.plan(repo, repo, tmp_path / "absent", base, upper, 20))
    assert plan["parentReviewItems"] == [1, 2, 3]
    assert plan["retirementReview"] == {"required": "per-capability", "oldPaths": {moved: ["worker.py"], removed: ["finalizer.py"]}}
    assert [item["parent"] for item in plan["items"]] == [base, renamed, moved, removed]
    assert b"use_raptor" in git(repo, "show", f"{plan['items'][0]['parent']}:worker.py")


@pytest.mark.parametrize("schema", [1, 2])
def test_older_plan_without_retirement_review_still_checks(case: Case, schema: int) -> None:
    path = case.folder / "scope.json"
    frozen = read_object(path)
    assert frozen.pop("parentReviewItems") == [2]
    del frozen["mappingIndex"]
    del frozen["retirementReview"]
    frozen["schema"] = case.dispatch["schema"] = case.decisions["schema"] = schema
    for item in case.dispatch["items"]:
        for job in item["work"]:
            del job["retirement"]
            if schema == 1:
                del job["sourcePaths"]
    for decision in case.decisions["items"]:
        for cap in decision["capabilities"].values():
            del cap["retirement"]
        if schema == 1:
            decision["reviews"] = decision.pop("capabilities")["main"]["reviews"]
            for review in decision["reviews"].values():
                del review["targets"], review["regression"]
    for receipt in (case.folder / "handoffs").glob("*.json"):
        data = read_object(receipt)
        data["schema"] = schema
        for row in data["items"]:
            del row["retirement"]
        save(receipt, data)
    save(path, frozen)
    template = batch.handoff(case.dispatch, "B")
    assert template["schema"] == schema and "retirement" not in template["items"][0]
    report = case.check()
    assert report["schema"] == schema and report["continuousCount"] == 3
    assert report["continuousLocalAcceptanceLast"] == report["dispatchedLast"] == frozen["last"]
    if schema == 2:
        del case.reviews(2, "resume")["python"]
        with pytest.raises(ValueError, match="resume: incomplete stack reviews"):
            case.check()


def test_backend_only_plan_prompts_web_review(tmp_path: Path) -> None:
    repo = repository(tmp_path / "repo")
    base = change(repo, "base", "README", "initial")
    change(repo, "run events", "internal/service/run.go", "resume")
    change(repo, "new endpoint", "api/apps/chat.py", "retrieve")
    upper = change(repo, "docs only", "README", "done")
    frozen = batch.plan(repo, repo, tmp_path / "absent", base, upper, 20)
    assert batch.brief(frozen)["webReviewItems"] == [1, 2]
    folder = tmp_path / "evidence"
    batch.initialize(folder, frozen)
    decisions = read_object(folder / "acceptance.json")["items"]
    assert [item["capabilities"]["main"]["reviews"]["web"]["state"] for item in decisions[:2]] == ["pending", "pending"]
    assert "web" not in decisions[2]["capabilities"]["main"]["reviews"]


def test_backend_only_web_review_requires_evidence_and_pin(case: Case) -> None:
    first = case.decisions["items"][0]
    web = case.reviews(1).pop("web")
    with pytest.raises(ValueError, match="incomplete stack"):
        case.check()
    case.reviews(1)["web"] = web
    web.update(state="verified-existing", reason="existing resume button", targets=["page.ts"], regression="resume click", evidence=[])
    with pytest.raises(ValueError, match="web: missing evidence"):
        case.check()
    web["evidence"] = ["run.log"]
    with pytest.raises(ValueError, match="missing testedWeb"):
        case.check()
    first["testedWeb"] = case.decisions["items"][2]["testedWeb"]
    assert case.check()["continuousCount"] == 3


def test_local_web_change_cannot_be_marked_unaffected(case: Case) -> None:
    case.reviews(3)["web"]["state"] = "not-applicable"
    with pytest.raises(ValueError, match="Web changes require an implementation review"):
        case.check()


def test_subtask_evidence_and_candidates(case: Case) -> None:
    receipt = case.folder / "handoffs/B.json"
    data = read_object(receipt)
    job = data["items"][0]
    job["state"] = "partial"
    save(receipt, data)
    with pytest.raises(ValueError, match="missing ready"):
        case.check()
    job.update(state="ready", evidence=["missing.log"])
    save(receipt, data)
    with pytest.raises(ValueError, match="unavailable evidence"):
        case.check()
    job.update(evidence=["run.log"], backend=[change(case.backend, "later", "file", "later")])
    save(receipt, data)
    with pytest.raises(ValueError, match="explain reuse"):
        case.check()
    for item in case.decisions["items"]:
        item["reuse"] = "prior tested inputs"
    with pytest.raises(ValueError, match="not reachable"):
        case.check()


def test_version_and_path_mismatches(case: Case) -> None:
    case.dispatch["items"][0]["work"][0]["writes"] = ["backend/core/worker.py"]
    with pytest.raises(ValueError, match="conflicting writers"):
        case.check()
    case.dispatch["items"][0]["work"][0]["writes"] = []
    save(case.backend / PIN, {"ref": commit(case.web, "HEAD")})
    with pytest.raises(ValueError, match="pin mismatch"):
        case.check()
    scope_path = case.folder / "scope.json"
    frozen = read_object(scope_path)
    frozen["items"][0]["paths"] = []
    save(scope_path, frozen)
    with pytest.raises(ValueError, match="differs from Git"):
        case.check()


def test_partial_dispatch_and_template_safety(case: Case) -> None:
    case.dispatch["dispatchedLast"] = case.dispatch["items"][0]["sha"]
    assert len(batch.handoff(case.dispatch, "A")["items"]) == 1
    with pytest.raises(ValueError, match="invalid owner"):
        batch.handoff(case.dispatch, "../A")
    with pytest.raises(FileExistsError):
        batch.initialize(case.folder, read_object(case.folder / "scope.json"))
    with pytest.raises(ValueError, match="unassigned receipt"):
        case.check()


def test_replay_prior_schema(case: Case) -> None:
    old = case.folder / "scope.json"
    frozen = read_object(old)
    row = frozen["items"][0]
    row["number"] = row.pop("n")
    row["paths"] = [{"status": status, "paths": paths} for status, *paths in row["paths"]]
    save(old, frozen)
    save(case.folder / "delivery-complete.json", {"lastDispatched": frozen["last"], "continuousLocalAcceptanceLast": row["sha"]})
    assert replay(case.upstream, case.folder)["paths"] == 3
    row["paths"][0]["status"] = "D"
    save(old, frozen)
    with pytest.raises(ValueError, match="footprint mismatch"):
        replay(case.upstream, case.folder)


def test_cli_exit_codes(case: Case, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(batch, "ROOT", case.backend)
    monkeypatch.setattr(sys, "argv", ["ragflow_batch", "--upstream", str(case.upstream), "--web", str(case.web), "check", str(case.folder)])
    case.check()
    assert batch.main() == 0
    assert json.loads(capsys.readouterr().out)["continuousCount"] == 3
    case.decisions["items"][1]["state"] = "blocked"
    save(case.folder / "acceptance.json", case.decisions)
    assert batch.main() == 1
    assert json.loads(capsys.readouterr().out)["gaps"] == [2]
    (case.folder / "run.log").unlink()
    assert batch.main() == 2
    assert "unavailable evidence" in capsys.readouterr().err


def test_followup_ranking_and_cross_module_hint(tmp_path: Path) -> None:
    upstream = repository(tmp_path / "upstream")
    base = change(upstream, "base", "README", "base")
    for name in ("cmd/main.go", "internal/cli/show.go", "internal/router/router.go"):
        path = upstream / name
        path.parent.mkdir(parents=True)
        path.write_text("log", encoding="utf-8")
    feature = change(upstream, "refactor(log): unify logging levels", "internal/common/logger.go", "logging")
    unrelated = [change(upstream, "fix: CLI flags", "cmd/main.go", str(i)) for i in range(4)]
    fix = change(upstream, "Go: fix log level", "internal/common/logger.go", "new")
    frozen = source(upstream, base, fix, 1)
    assert frozen["items"][0]["reviewSplit"]
    assert [row["sha"] for row in batch.later_changes(upstream, frozen)[feature]] == [*unrelated[:2], fix]
    assert [row["sha"] for row in batch.later_changes(upstream, frozen, full=True)[feature]] == [*unrelated, fix]


def test_shared_calls_without_path_conflict(tmp_path: Path) -> None:
    repo = repository(tmp_path / "go")
    base = change(repo, "base", "setup", "start")
    change(repo, "chunks", "internal/chunk.go", "s.docEngine.UpdateChunks(ctx)")
    upper = change(repo, "documents", "internal/document.go", "svc.docEngine.UpdateChunks(ctx)")
    frozen = source(repo, base, upper, 20)
    summary = batch.brief(frozen)
    assert summary["sharedPaths"] == {}
    assert summary["sharedCalls"] == {"docEngine.UpdateChunks": [1, 2]}
    assert "paths" not in summary["items"][0] and frozen["items"][0]["paths"] == [["A", "internal/chunk.go"]]


def test_implementation_requires_commit_and_exclusions_remain_visible(case: Case) -> None:
    case.reviews(1)["python"].update(state="out-of-scope", reason="user limited to Go")
    assert case.check()["limits"] == [{"n": 1, "capability": "main", "stack": "python", "state": "out-of-scope", "reason": "user limited to Go"}]
    path = case.folder / "handoffs/A.json"
    receipt = read_object(path)
    receipt["items"][0]["backend"] = []
    save(path, receipt)
    with pytest.raises(ValueError, match="missing implementation commit"):
        case.check()


def test_plan_is_read_only_and_init_uses_new_local_directory(case: Case, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    frozen = read_object(case.folder / "scope.json")
    monkeypatch.setattr(batch, "ROOT", case.backend)
    argv = ["ragflow_batch", "--upstream", str(case.upstream), "--web", str(case.web), "plan", "--after", frozen["afterExclusive"], "--upper", frozen["upperFrozen"]]
    monkeypatch.setattr(sys, "argv", [*argv, "--min-free-gib", "1000000000"])
    assert batch.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report.pop("disk")["low"]
    assert report == frozen
    assert not git(case.backend, "status", "--porcelain")
    for repo in (case.backend, case.web, case.upstream):
        monkeypatch.setattr(sys, "argv", [*argv, "--init", str(repo / "receipts")])
        assert batch.main() == 2
        assert not (repo / "receipts").exists()
    directory = case.folder.parent / "new"
    monkeypatch.setattr(sys, "argv", [*argv, "--brief", "--init", str(directory)])
    assert batch.main() == 0
    assert json.loads(capsys.readouterr().out)["disk"]["path"] == str(directory.resolve())
    assert read_object(directory / "scope.json") == frozen
    result = batch.check(case.upstream, case.backend, case.web, directory)
    assert result["continuousCount"] == 0 and result["gaps"] == [1, 2, 3]
    assert result["dispatchedLast"] == frozen["afterExclusive"]


def test_space_checks_each_destination_without_creating_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    other = tmp_path / "other"
    other.mkdir()
    nested = other / "new" / "batch"
    argv = ["ragflow_batch", "space", str(tmp_path), str(nested)]
    monkeypatch.setattr(sys, "argv", argv)
    limit = batch.DEFAULT_FREE_GIB * 2**30

    def capacity(path: Path) -> SimpleNamespace:
        if not path.exists():
            raise FileNotFoundError(path)
        return SimpleNamespace(free=limit - int(path == other.resolve()))

    monkeypatch.setattr(batch.shutil, "disk_usage", capacity)
    assert batch.main() == 1
    reports = json.loads(capsys.readouterr().out)
    assert [item["low"] for item in reports] == [False, True]
    assert reports[1]["freeBytes"] == limit - 1
    assert not nested.parent.exists()
    monkeypatch.setattr(sys, "argv", [*argv, "--min-free-gib", "1"])
    assert batch.main() == 0
    monkeypatch.setattr(sys, "argv", [*argv, "--min-free-gib", "0"])
    assert batch.main() == 2
    assert "must be positive" in capsys.readouterr().err


def test_space_rejects_file_as_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    file = tmp_path / "file"
    file.touch()
    monkeypatch.setattr(sys, "argv", ["ragflow_batch", "space", str(file)])
    assert batch.main() == 2
