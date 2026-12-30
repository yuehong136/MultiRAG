"""CI must retain complete coverage and reject partial/cancelled evidence."""

import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.ci_checks import ROOT, RUNTIME_JOBS, SHARDS, audit, audit_go, changed_scope, durations, lane_paths, main, partition, recorded_seconds, required_gate, requires_runtime, run_shard
from tests.support.integration_suites import GO_TOOLCHAIN_TESTS, PARALLEL_TESTS, required_services, suite_paths


@pytest.mark.parametrize("paths", [["AGENTS.md"], ["docs/development.md", "tests/README.md"]])
def test_documentation_only_needs_no_runtime(paths: list[str]) -> None:
    assert not requires_runtime(paths)


@pytest.mark.parametrize("path", ["api/apps/llm_app.py", ".github/workflows/ci.yml", ".github/consumer-web.json", "tests/evals/corpus/v1/example.md", "uv.lock", "go.mod"])
def test_executable_contracts_and_fixtures_keep_full_ci(path: str) -> None:
    assert requires_runtime(["AGENTS.md", path])
    assert requires_runtime([])


def measured_shards(lane: str) -> list[list[Path]]:
    measured = recorded_seconds(lane)
    return [[path for path in partition(lane, index) if path.name in measured] for index in range(SHARDS[lane])]


@pytest.mark.parametrize("lane", sorted(SHARDS))
def test_new_files_are_never_omitted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, lane: str) -> None:
    paths = [*lane_paths(lane), tmp_path / "test_new_contract.py"]
    monkeypatch.setattr("scripts.ci_checks.lane_paths", lambda lane: paths)
    assert Counter(path for i in range(SHARDS[lane]) for path in partition(lane, i)) == Counter(paths)
    with pytest.raises(ValueError):
        partition(lane, SHARDS[lane])


@pytest.mark.parametrize("lane", sorted(SHARDS))
def test_shards_of_a_lane_take_about_the_same_time(lane: str) -> None:
    seconds = recorded_seconds(lane)
    loads = [sum(seconds[path.name] for path in paths) for paths in measured_shards(lane)]
    assert max(loads) - min(loads) < 60


@pytest.mark.parametrize("lane", sorted(SHARDS))
def test_a_new_file_never_moves_a_measured_one(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, lane: str) -> None:
    before = measured_shards(lane)
    paths = [tmp_path / "test_a_new_contract.py", *lane_paths(lane)]
    monkeypatch.setattr("scripts.ci_checks.lane_paths", lambda lane: paths)
    assert measured_shards(lane) == before


def test_unit_lane_is_every_unit_file() -> None:
    assert set(lane_paths("unit")) == {path for path in (ROOT / "tests/unit").rglob("*.py") if path.name.startswith("test_")}


def test_the_workflow_runs_every_shard_and_waits_for_every_job() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
    for job, lane in {"unit": "unit", "integration": "core", "consumer": "consumer"}.items():
        assert jobs[job]["strategy"]["matrix"]["shard"] == list(range(SHARDS[lane]))
        assert jobs[job]["strategy"]["fail-fast"] is False
    assert set(jobs["required"]["needs"]) == {"changes", "lint", "security"} | RUNTIME_JOBS


def test_the_shard_that_builds_the_go_cli_prepares_go(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    support = {path.stem: path.read_text(encoding="utf-8") for path in (ROOT / "tests/support").glob("*.py")}
    builders = {name for name, text in support.items() if re.search(r"_GO\"", text) and name != "integration_suites"}
    while more := {name for name, text in support.items() if name not in builders and builders & set(re.findall(r"tests\.support\.(\w+)", text))}:
        builders |= more
    found = set()
    for path in suite_paths("core"):
        text = path.read_text(encoding="utf-8")
        if re.search(r"_GO\"", text) or builders & set(re.findall(r"tests\.support\.(\w+)", text)):
            found.add(path.name)
    assert found == GO_TOOLCHAIN_TESTS

    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    for index in range(SHARDS["core"]):
        monkeypatch.setattr(sys, "argv", ["ci_checks.py", "toolchains", "--lane", "core", "--index", str(index)])
        assert main() == 0
    holders = [any(path.name in GO_TOOLCHAIN_TESTS for path in partition("core", index)) for index in range(SHARDS["core"])]
    assert output.read_text().split() == [f"go={str(holder).lower()}" for holder in holders]
    steps = yaml.safe_load((ROOT / ".github/workflows/python-integration.yml").read_text(encoding="utf-8"))["jobs"]["run"]["steps"]
    prepared = next(index for index, step in enumerate(steps) if step.get("uses") == "./.github/actions/setup-go-native")
    assert steps[prepared]["if"] == "steps.toolchains.outputs.go == 'true'"
    assert prepared < next(index for index, step in enumerate(steps) if "shard --lane core" in step.get("run", ""))


def test_a_unit_shard_reports_its_files_and_its_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert kwargs["env"]["COVERAGE_FILE"] == str(tmp_path / "unit-1" / "coverage.data")
        commands.append(command)
        return subprocess.CompletedProcess(command, 1)

    monkeypatch.setattr("scripts.ci_checks.subprocess.run", run)
    monkeypatch.setattr("scripts.ci_checks.subprocess.check_output", lambda *args, **kwargs: "a" * 40)
    assert run_shard("unit", 1, tmp_path, ["--cov"]) == 1
    paths = [path.relative_to(ROOT).as_posix() for path in partition("unit", 1)]
    assert commands[0][3 : 3 + len(paths)] == paths
    assert commands[0][-1] == "--cov"
    assert json.loads((tmp_path / "unit-1/run.json").read_text()) == {"suite": "unit", "exit_code": 1, "paths": paths}
    assert json.loads((tmp_path / "unit-1/partition.json").read_text()) == {"sha": "a" * 40, "index": 1, "count": SHARDS["unit"], "paths": paths}


def test_durations_sum_every_case_of_a_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setitem(SHARDS, "core", 4)
    shards = {
        0: (["test_slow.py"], '<testcase classname="tests.integration.test_slow" name="a" time="70.25"/><testcase classname="tests.integration.test_slow.TestGroup" name="b" time="1.5"/>'),
        1: (["test_fast.py"], '<testcase classname="tests.integration.test_fast" name="c" time="0.5"/>'),
        2: (["test_other_lane.py"], ""),
        3: ([], ""),
    }
    for index, (names, cases) in shards.items():
        root = tmp_path / f"core-{index}"
        root.mkdir()
        (root / "run.json").write_text(json.dumps({"paths": [f"tests/integration/{name}" for name in names]}))
        (root / "junit.xml").write_text(f"<testsuites><testsuite>{cases}</testsuite></testsuites>")
    assert durations("core", tmp_path) == {"test_fast.py": 0.5, "test_other_lane.py": 0.0, "test_slow.py": 71.8}


@pytest.mark.parametrize("name", ["test_agent_file_authorization.py", "test_legacy_document_counters.py"])
def test_agent_files_and_worker_counters_keep_serial_storage_contract(name: str) -> None:
    path = ROOT / "tests/integration" / name
    assert path.is_file()
    assert sum(path in partition("core", index) for index in range(SHARDS["core"])) == 1
    assert path not in suite_paths("db")
    assert name not in PARALLEL_TESTS
    assert required_services([path]) == {"postgresql", "redis", "minio", "milvus"}


@pytest.mark.parametrize("event", ["pull_request", "merge_group", "push"])
def test_scope_uses_final_checkout_and_fails_closed(monkeypatch: pytest.MonkeyPatch, event: str) -> None:
    base = "a" * 40
    payload = {"pull_request": {"base": {"sha": base}}, "merge_group": {"base_sha": base}, "before": base}

    def diff(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert command == ["git", "diff", "--name-only", "--no-renames", "-z", base, "HEAD"]
        return subprocess.CompletedProcess(command, 0, b"AGENTS.md\0docs/development.md\0")

    monkeypatch.setattr("scripts.ci_checks.subprocess.run", diff)
    assert not changed_scope(event, payload)
    monkeypatch.setattr("scripts.ci_checks.subprocess.run", lambda *args, **kwargs: subprocess.CompletedProcess([], 128, b""))
    assert changed_scope(event, payload)
    assert changed_scope(event, {})
    assert changed_scope("push", {"before": "0" * 40})
    assert changed_scope("workflow_dispatch", payload)


@pytest.mark.parametrize(
    "names,runtime",
    [
        (b"docs/a space.md\0docs/line\nbreak.rst\0", False),
        (b"docs/guide.md\0src/line\nbreak.py\0", True),
        (b"docs/guide.md\0app/legacy-\xff.py\0", True),
        (b"docs/ok.md\0Docs/ok.md\0", True),
    ],
)
def test_changed_scope_preserves_git_filename_boundaries(monkeypatch: pytest.MonkeyPatch, names: bytes, runtime: bool) -> None:
    def diff(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert "-z" in command and kwargs["capture_output"]
        return subprocess.CompletedProcess(command, 0, names)

    monkeypatch.setattr("scripts.ci_checks.subprocess.run", diff)
    assert changed_scope("push", {"before": "a" * 40}) is runtime


def needs(runtime: bool) -> dict[str, Any]:
    return {name: {"result": "skipped" if not runtime and name in RUNTIME_JOBS else "success", "outputs": {"runtime": str(runtime).lower()}} for name in {"changes", "lint", "security"} | RUNTIME_JOBS}


@pytest.mark.parametrize("runtime", [True, False])
def test_required_gate_accepts_only_the_expected_jobs(runtime: bool) -> None:
    required_gate(needs(runtime))
    for name in needs(runtime):
        for result in ("failure", "cancelled", "skipped" if runtime else "unknown"):
            damaged = needs(runtime)
            damaged[name]["result"] = result
            with pytest.raises(ValueError):
                required_gate(damaged)
    incomplete = needs(runtime)
    del incomplete["consumer"]
    with pytest.raises(ValueError):
        required_gate(incomplete)
    incomplete = needs(runtime)
    incomplete["changes"]["outputs"] = {}
    with pytest.raises(ValueError):
        required_gate(incomplete)


def write_reports(directory: Path, lane: str, sha: str) -> None:
    for i in range(SHARDS[lane]):
        root = directory / f"{lane}-{i}"
        root.mkdir()
        paths = [p.relative_to(ROOT).as_posix() for p in partition(lane, i)]
        (root / "partition.json").write_text(json.dumps({"sha": sha, "index": i, "count": SHARDS[lane], "paths": paths}))
        (root / "run.json").write_text(json.dumps({"suite": lane, "exit_code": 0, "paths": paths}))
        (root / "junit.xml").write_text('<testsuites><testsuite tests="1" failures="0" errors="0" skipped="0"/></testsuites>')


def test_audit_rejects_stale_partial_and_skipped_reports(tmp_path: Path) -> None:
    sha = "a" * 40
    write_reports(tmp_path, "core", sha)
    audit("core", tmp_path, sha)
    with pytest.raises(ValueError):
        audit("core", tmp_path, "b" * 40)
    run = tmp_path / "core-0/run.json"
    saved = run.read_text()
    run.write_text(json.dumps({"suite": "core", "exit_code": 0, "paths": []}))
    with pytest.raises(ValueError):
        audit("core", tmp_path, sha)
    run.write_text(saved)
    (tmp_path / "core-0/junit.xml").write_text('<testsuites><testsuite tests="0"/></testsuites>')
    with pytest.raises(ValueError):
        audit("core", tmp_path, sha)
    (tmp_path / "core-0/junit.xml").unlink()
    with pytest.raises(FileNotFoundError):
        audit("core", tmp_path, sha)
    (tmp_path / "core-0/junit.xml").write_text('<testsuites><testsuite tests="1" skipped="1"/></testsuites>')
    with pytest.raises(ValueError):
        audit("core", tmp_path, sha)
    (tmp_path / "core-0/junit.xml").write_text('<testsuites><testsuite tests="2" skipped="1"><testcase><skipped type="pytest.xfail"/></testcase></testsuite></testsuites>')
    audit("core", tmp_path, sha)


@pytest.mark.parametrize("lane,accepted", [("unit", True), ("consumer", False)])
def test_only_unit_tests_may_skip_by_platform(tmp_path: Path, lane: str, accepted: bool) -> None:
    sha = "a" * 40
    write_reports(tmp_path, lane, sha)
    (tmp_path / f"{lane}-0/junit.xml").write_text('<testsuites><testsuite tests="2" skipped="1"><testcase><skipped type="pytest.skip"/></testcase></testsuite></testsuites>')
    if accepted:
        audit(lane, tmp_path, sha)
    else:
        with pytest.raises(ValueError, match="Unsuccessful consumer shard 0"):
            audit(lane, tmp_path, sha)


def test_go_reports_reject_unexpected_skips_failures_and_truncation(tmp_path: Path) -> None:
    path = tmp_path / "go.jsonl"
    package = "multirag/internal/handler"
    events: list[dict[str, str]] = [
        {"Action": "start", "Package": package},
        {"Action": "pass", "Package": package, "Test": "TestUnit"},
        {"Action": "skip", "Package": package, "Test": "TestChatSessionLiveHTTPAndSQL"},
        {"Action": "skip", "Package": package, "Test": "TestModelInferenceLiveHTTPAndSQL"},
        {"Action": "skip", "Package": package, "Test": "TestDatasetTimeHTTPAndSQL"},
        {"Action": "skip", "Package": package, "Test": "TestHostedProviderRoutesScratchPostgres"},
        {"Action": "start", "Package": "multirag/internal/service"},
        {"Action": "skip", "Package": "multirag/internal/service", "Test": "TestHostedProviderBindingScratchPostgres"},
        {"Action": "pass", "Package": "multirag/internal/service"},
        {"Action": "pass", "Package": package},
    ]
    path.write_text("\n".join(map(json.dumps, events)))
    result = audit_go(path)
    assert result["counts"]["pass_test"] == 1
    assert result["unverified_live_opt_ins"] == [
        f"{package}::TestChatSessionLiveHTTPAndSQL",
        f"{package}::TestModelInferenceLiveHTTPAndSQL",
        f"{package}::TestDatasetTimeHTTPAndSQL",
        f"{package}::TestHostedProviderRoutesScratchPostgres",
        "multirag/internal/service::TestHostedProviderBindingScratchPostgres",
    ]
    for bad in [
        [],
        events[:-1],
        [*events, {"Action": "fail", "Package": package}],
        [*events, {"Action": "skip", "Package": package, "Test": "TestOrdinary"}],
        [*events, {"Action": "skip", "Package": package, "Test": "TestModelInferenceLiveHTTPAndSQL/unknown"}],
        [*events, {"Action": "skip", "Package": package, "Test": "TestDatasetTimeHTTPAndSQL/unknown"}],
        [*events, {"Action": "skip", "Package": package, "Test": "TestHostedProviderRoutesScratchPostgres/unknown"}],
        [*events, {"Action": "skip", "Package": "multirag/internal/service", "Test": "TestHostedProviderBindingScratchPostgres/unknown"}],
    ]:
        path.write_text("\n".join(map(json.dumps, bad)))
        with pytest.raises(ValueError):
            audit_go(path)


@pytest.mark.parametrize(
    "test",
    ["TestDatasetReadHTTPAndSQL", "TestGoogleEmbeddingLiveHTTPAndSQL", "TestMediaHTTPCLIAndSQL", "TestNVIDIASiliconFlowEmbeddingLiveCLIHTTPAndSQL", "TestOpenAIChatRealRoute"],
)
def test_owned_handler_opt_ins_remain_unverified_when_skipped(tmp_path: Path, test: str) -> None:
    path = tmp_path / "go.jsonl"
    package = "multirag/internal/handler"
    events = [
        {"Action": "start", "Package": package},
        {"Action": "pass", "Package": package, "Test": "TestOrdinary"},
        {"Action": "skip", "Package": package, "Test": test},
        {"Action": "pass", "Package": package},
    ]
    path.write_text("\n".join(map(json.dumps, events)))
    assert audit_go(path) == {
        "counts": {"pass_test": 1, "skip_test": 1, "pass_package": 1},
        "unverified_live_opt_ins": [f"{package}::{test}"],
    }
    # A successful actual execution is reported as a pass, separately from the
    # ordinary no-service run where the same explicit test was not executed.
    events[2]["Action"] = "pass"
    path.write_text("\n".join(map(json.dumps, events)))
    assert audit_go(path) == {"counts": {"pass_test": 2, "pass_package": 1}, "unverified_live_opt_ins": []}


@pytest.mark.parametrize(
    ("package", "test"),
    [
        ("multirag/internal/handler", "TestDatasetReadHTTPAndSQL/unknown"),
        ("multirag/internal/handler", "TestGoogleEmbeddingLiveHTTPAndSQL/unknown"),
        ("multirag/internal/handler", "TestMediaHTTPCLIAndSQL/unknown"),
        ("multirag/internal/handler", "TestNVIDIASiliconFlowEmbeddingLiveCLIHTTPAndSQL/unknown"),
        ("multirag/internal/service", "TestDatasetReadHTTPAndSQL"),
        ("multirag/internal/service", "TestGoogleEmbeddingLiveHTTPAndSQL"),
        ("multirag/internal/service", "TestMediaHTTPCLIAndSQL"),
        ("multirag/internal/service", "TestNVIDIASiliconFlowEmbeddingLiveCLIHTTPAndSQL"),
    ],
)
def test_owned_opt_in_registration_does_not_allow_other_skips(tmp_path: Path, package: str, test: str) -> None:
    path = tmp_path / "go.jsonl"
    events = [
        {"Action": "start", "Package": package},
        {"Action": "pass", "Package": package, "Test": "TestOrdinary"},
        {"Action": "skip", "Package": package, "Test": test},
        {"Action": "pass", "Package": package},
    ]
    path.write_text("\n".join(map(json.dumps, events)))
    with pytest.raises(ValueError, match="Unexpected Go skip"):
        audit_go(path)


@pytest.mark.parametrize("failure", ["failed_opt_in", "failed_package", "build_failed_package", "unfinished_package", "unfinished_other_package"])
def test_allowed_opt_ins_do_not_hide_failed_or_unfinished_packages(tmp_path: Path, failure: str) -> None:
    path = tmp_path / "go.jsonl"
    package = "multirag/internal/handler"
    events = [
        {"Action": "start", "Package": package},
        {"Action": "pass", "Package": package, "Test": "TestOrdinary"},
        {"Action": "skip", "Package": package, "Test": "TestMediaHTTPCLIAndSQL"},
        {"Action": "pass", "Package": package},
    ]
    if failure == "failed_opt_in":
        events[2]["Action"] = "fail"
    elif failure == "failed_package":
        events[-1]["Action"] = "fail"
    elif failure == "build_failed_package":
        events.append({"Action": "build-fail", "Package": "multirag/internal/service"})
    elif failure == "unfinished_package":
        events.pop()
    else:
        events.append({"Action": "start", "Package": "multirag/internal/service"})
    path.write_text("\n".join(map(json.dumps, events)))
    with pytest.raises(ValueError, match=r"Failed Go event|Empty or incomplete Go evidence"):
        audit_go(path)


def test_go_document_reports_use_the_package_that_owns_the_test(tmp_path: Path) -> None:
    path = tmp_path / "go.jsonl"
    name = "TestDocumentDeleteLiveMinioStorage"
    for package in ("multirag/internal/service/document", "multirag/internal/service"):
        rows = [
            {"Action": "start", "Package": package},
            {"Action": "pass", "Package": package, "Test": "TestUnit"},
            {"Action": "skip", "Package": package, "Test": name},
            {"Action": "pass", "Package": package},
        ]
        path.write_text("\n".join(map(json.dumps, rows)))
        if package.endswith("/document"):
            assert audit_go(path)["unverified_live_opt_ins"] == [f"{package}::{name}"]
        else:
            with pytest.raises(ValueError, match="Unexpected Go skip"):
                audit_go(path)


def test_go_sql_regressions_run_once_with_their_required_fixtures() -> None:
    from scripts.ci_checks import GO_REQUIRED_TESTS

    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    race = next(step for step in workflow["jobs"]["go"]["steps"] if "SQL_CONFIG_TESTS" in step.get("env", {}))
    sql = re.compile(race["env"]["SQL_CONFIG_TESTS"])
    ingestion = re.compile(subprocess.check_output([sys.executable, "-B", "scripts/run_go_ingestion_ci.py", "--test-pattern"], cwd=ROOT, text=True).strip())
    for package, names, group in (
        (
            "dao",
            (
                "TestConnectorCursorMigration",
                "TestConnectorImmediateSchedule",
                "TestKnowledgebaseNameMigration",
                "TestTenantLLMPrimaryKeyAndCredentialMigration",
                "TestTenantLLMStartupMigration",
                "TestUserCanvasTitleMigration",
            ),
            ingestion,
        ),
        ("handler", ("TestBuiltinDefaultHTTPAndSQL", "TestChatAudioLiveHTTPAndSQL"), ingestion),
        (
            "handler",
            ("TestDatasetUpdateExplicitParserConfig", "TestListDatasetsParsingStatus", "TestModelInventoryFromEnvironment", "TestProviderSelectorLifecycle", "TestTenantAndUserRegistrationDefaults"),
            sql,
        ),
    ):
        for name in names:
            assert f"multirag/internal/{package}::{name}" in GO_REQUIRED_TESTS
            assert [pattern for pattern in (sql, ingestion) if pattern.fullmatch(name)] == [group]

    # Without the group's configuration these skip, and the audit rejects the skip.
    sources = [path.read_text(encoding="utf-8") for path in (ROOT / "internal/handler").glob("*_test.go")]
    scratch = [name for source in sources for name in re.findall(r"^func (Test\w+)\(t \*testing\.T\) \{\n[^\n]*:= modelIDScratchDB\(t\)", source, re.MULTILINE)]
    assert len(scratch) == sum(source.count(":= modelIDScratchDB(t)") for source in sources) > 0
    for name in scratch:
        assert sql.fullmatch(name)
        assert f"multirag/internal/handler::{name}" in GO_REQUIRED_TESTS


def test_go_minio_integration_group_is_complete() -> None:
    from scripts.ci_checks import GO_REQUIRED_TESTS

    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    race = next(step for step in workflow["jobs"]["go"]["steps"] if "SQL_CONFIG_TESTS" in step.get("env", {}))
    command = race["run"].replace("\\\n", " ")
    match = re.search(r"go test -race -tags integration -count=1 -json \./internal/storage\s+-run '([^']+)' \| tee -a \.test-results/go/tests\.jsonl", command)
    assert match
    selected = re.compile(match[1])
    live = (ROOT / "internal/storage/minio_integration_test.go").read_text()
    offline = (ROOT / "internal/storage/minio_test.go").read_text()
    assert live.startswith("//go:build integration\n")
    cases = re.findall(r"^func (Test\w+)\(", live, re.MULTILINE)
    assert cases
    for case in cases:
        assert selected.fullmatch(case)
        assert f"multirag/internal/storage::{case}" in GO_REQUIRED_TESTS
    assert not any(selected.fullmatch(case) for case in re.findall(r"^func (Test\w+)\(", offline, re.MULTILINE))


@pytest.mark.parametrize(
    "identity",
    [
        "multirag/internal/skills::TestLegacyEmbeddingScratchPostgres",
        "multirag/internal/ingestion/pipeline::TestKnowledgeCompilerTemplate",
        "multirag/internal/ingestion/pipeline::TestResumeTemplateChatEndpoint",
        "multirag/internal/storage::TestMinioStorage_Health",
        "multirag/internal/storage::TestListObjectsScopedAcrossStores",
        "multirag/internal/storage::TestRuntimeUploadStorageSnapshotsPreserveOwners",
        "multirag/internal/router::TestAfter33GManagementHTTPAndSQL",
        "multirag/internal/router::TestAfter33GManagementHTTPAndSQL/built_CLI_consumer",
        "multirag/internal/handler::TestHandlerInternalErrorsSQLHTTP",
        "multirag/internal/service::TestExpandedCatalogDiscoveryConsumersHTTPAndSQL",
        "multirag/internal/router::TestIngestionLogProjectionHTTPAndSQL",
        "multirag/internal/service::TestChatChannelServiceOnPythonSchema",
        "multirag/internal/dao::TestConnectorCursorMigration",
        "multirag/internal/handler::TestChatAudioLiveHTTPAndSQL",
        "multirag/internal/handler::TestTenantAndUserRegistrationDefaults",
        "multirag/internal/service/document::TestDocumentDeleteLiveIngestionTasks",
        "multirag/internal/service/document::TestDocumentStopLiveSQLFailureCompensatesOnlyOwnNonce/cancel_flag",
    ],
)
def test_ci_go_requires_service_tests(tmp_path: Path, identity: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts.ci_checks import GO_LIVE_OPT_INS, GO_REQUIRED_TESTS

    path = tmp_path / "go.jsonl"
    events = []
    for required in sorted(GO_REQUIRED_TESTS):
        package, test = required.split("::")
        events.extend([{"Action": "start", "Package": package}, {"Action": "pass", "Package": package, "Test": test}, {"Action": "pass", "Package": package}])
    path.write_text("\n".join(map(json.dumps, events)))
    audit_go(path, require_ci_tests=True)
    package, test = identity.split("::")
    omitted = [e for e in events if not (e.get("Test") == test and e["Package"] == package)]
    path.write_text("\n".join(map(json.dumps, omitted)))
    with pytest.raises(ValueError, match="Missing required"):
        audit_go(path, require_ci_tests=True)
    monkeypatch.setitem(GO_LIVE_OPT_INS, package.removeprefix("multirag/internal/"), {test})
    for event in events:
        if event.get("Test") == test:
            event["Action"] = "skip"
    path.write_text("\n".join(map(json.dumps, events)))
    with pytest.raises(ValueError, match="Unexpected Go skip"):
        audit_go(path, require_ci_tests=True)
