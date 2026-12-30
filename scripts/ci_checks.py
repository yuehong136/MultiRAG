"""CI scope, complete test partitions, and the final required check."""

import argparse
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from statistics import fmean
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# Jobs per lane. The matrices in the workflow list the same shards.
SHARDS = {"core": 8, "consumer": 2, "unit": 3}
RUNTIME_JOBS = frozenset({"typecheck", "unit", "unit-coverage", "integration", "integration-infinity", "integration-elasticsearch", "consumer", "go-build", "go", "smoke"})
# These tests require separate owned HTTP/SQL harnesses; ordinary skips are errors.
GO_LIVE_OPT_INS = {
    "admin": {
        "TestAdminVariablesCLIHTTPAndSQL",
    },
    "router": {
        "TestAfter1eGMCPAndOAuth",
        "TestAfter53GHTTPAndSQL",
        "TestAfter7fbAPIHTTPAndSQL",
        "TestAfter98RouterContractsJWTAPIAndSQL",
        "TestAfterFFDocumentsJWTHTTPAndSQL",
        "TestAfterFFModelsHTTPAndSQL",
        "TestAgentAfter67RouterJWTAPI",
        "TestConnectorDetailHTTPJWTAndSQL",
        "TestDocumentListHTTPCLIAndSQL",
        "TestDocumentStopAfter67Live",
        "TestMemoryUpdateHTTPAndSQL",
        "TestRESTAliasesHTTPAndSQL",
    },
    "dao": {
        "TestBaseModelTimeScratchPostgres",
        "TestBatchGMySQLCredentials",
        "TestTenantModelExtraScratchPostgres",
    },
    "engine": {
        "TestEngineStoresLive",
        "TestSkillMilvusLiveUnpublishedFragments",
    },
    "handler": {
        "TestAfter410GoHTTPCLIAndSQL",
        "TestAfter440ProvidersHTTPCLIAndSQL",
        "TestAfter4776ProvidersHTTPCLIAndSQL",
        "TestAfter5ESearchbotRouterSQLAndElasticsearch",
        "TestAfter775ProvidersHTTPCLIAndSQL",
        "TestAfter9dProvidersHTTPCLIAndSQL",
        "TestAfterAABSearchRouterSQLAndElasticsearch",
        "TestAfterAabDocumentFilesHTTPAndWeb",
        "TestAfterBBBProvidersHTTPCLIAndSQL",
        "TestAfterD7ProvidersHTTPCLIAndSQL",
        "TestAfterF9ProvidersHTTPCLIAndSQL",
        "TestAgentCatalogTagsScratchPostgres",
        "TestAgentSessionsScratchPostgres",
        "TestAgentVersionsUploadScratchPostgres",
        "TestBatchGoAPI",
        "TestChatSessionLiveHTTPAndSQL",
        "TestDatasetChunkMetadataCLIAndStores",
        "TestDatasetGraphHTTPAndSQL",
        "TestDatasetReadHTTPAndSQL",
        "TestDatasetTimeHTTPAndSQL",
        "TestDifyCredentialSQLAndScope",
        "TestDocumentGetByIDsLiveProjectionAndContext",
        "TestDocumentStatusLiveServer",
        "TestDocumentStopHTTPRealSQLRedis",
        "TestGoogleEmbeddingLiveHTTPAndSQL",
        "TestGoogleProviderLiveHTTPAndSQL",
        "TestHostedProviderRoutesScratchPostgres",
        "TestHybridAuthLiveServer",
        "TestMCPManagementHTTPAndSQL",
        "TestMediaHTTPCLIAndSQL",
        "TestModelClassProviderLiveHTTPAndSQL",
        "TestModelInferenceLiveHTTPAndSQL",
        "TestNVIDIASiliconFlowEmbeddingLiveCLIHTTPAndSQL",
        "TestOllamaInstanceLiveHTTPAndSQL",
        "TestOpenAIChatRealRoute",
        "TestProviderInstancesLiveHTTPAndSQL",
        "TestSkillCoreLiveServer",
        "TestSpeechProvidersHTTPCLIAndSQL",
        "TestTaskLiveServer",
        "TestUserTimeHTTPCLIAndSQL",
        "TestXAIInstanceLiveHTTPAndSQL",
    },
    "service": {
        "TestAfter0fbNewModelsHTTPCLIAndSQL",
        "TestAfter2836ModelsHTTPCLIAndSQL",
        "TestAfter67SearchScopeSQLHTTP",
        "TestAfter7ddXiaomiServiceMedia",
        "TestAfter98MetadataSQLAndElasticsearch",
        "TestAfterFFMemoryModelBindingsSQL",
        "TestAfteraabModelBindingsSQLHTTP",
        "TestBatchGMySQLStats",
        "TestChatSessionScratchPostgres",
        "TestConnectorOAuthLiveSQLRedisAndTLS",
        "TestDAfter53GPUStackHTTPAndSQL",
        "TestHostedProviderBindingScratchPostgres",
        "TestMCPDiscoverySQL",
        "TestModelBindingScratchPostgres",
        "TestProviderBatchCLIHTTPAndSQL",
        "TestProviderFixesHTTPCLIAndSQL",
    },
    "service/document": {
        "TestDocumentDeleteLiveAllSelectionReadsEveryPage",
        "TestDocumentDeleteLiveAttachWaitsForFileRetirement",
        "TestDocumentDeleteLiveCanceledHTTPDrainsNativeBeforeUnlock",
        "TestDocumentDeleteLiveCancellationFailureCompensatesOwnNonce",
        "TestDocumentDeleteLiveEarlierAttachProtectsFileAndSource",
        "TestDocumentDeleteLiveFinalSQLFailureRollsBackAllCounters",
        "TestDocumentDeleteLiveGraphLostAckInvalidatesBeforeRetry",
        "TestDocumentDeleteLiveMinioStorage",
        "TestDocumentDeleteLivePreservesSharedFileImageAndPendingWriter",
        "TestDocumentDeleteLiveRejectsBeforeCancellation",
        "TestDocumentDeleteLiveSharedGraphAndZeroCounterRows",
        "TestDocumentFilesMinioRedis",
        "TestDocumentFilesResourceAckLoss",
        "TestDocumentFilesSQLAuthorizationAndBindings",
        "TestDocumentMetadataScopeIndexResults",
        "TestDocumentMetadataScopeSQL",
        "TestDocumentStopLiveAtomicDeduplicatedBatch",
        "TestDocumentStopLiveCanceledBeforeStorage",
        "TestDocumentStopLiveCommitAckLossPreservesCancellationFences",
        "TestDocumentStopLiveDisabledActiveDocumentRemainsCancelable",
        "TestDocumentStopLiveFinishedRuntimeRejectsActiveSQLBatch",
        "TestDocumentStopLiveLocksDocumentBeforeTask",
        "TestDocumentStopLiveMembershipRevocationSerializesBeforeEffects",
        "TestDocumentStopLiveMixedTerminalBatchRejectsBeforeCancellation",
        "TestDocumentStopLiveRejectsEntireBatchBeforeEffects",
        "TestDocumentStopLiveRuntimeOwnerMismatchHasNoEffects",
        "TestDocumentStopLiveTerminalDocumentsRejectWithoutEffects",
        "TestDocumentStopLiveUnfinishedTasksCancelRegardlessOfRun",
    },
    "service/nlp": {
        "TestRetrievalScratchPostgresInfinity",
    },
    "skills": {
        "TestSkillsLiveServer",
    },
    "service/graph": {
        "TestKGLiveSQLAndES",
    },
}

GO_REQUIRED_TESTS = frozenset(
    {
        "multirag/internal/admin::TestAdminIngestionCLIExecutable",
        "multirag/internal/admin::TestAdminIngestionOperationsIntegration",
        "multirag/internal/admin::TestAdminIngestionSummaryIntegration",
        "multirag/internal/admin::TestAdminStatisticsIntegration",
        "multirag/internal/handler::TestGetMCPServerHTTP",
        "multirag/internal/handler::TestUpdateDatasetDocumentHTTP",
        "multirag/internal/admin::TestAfterFFAdminDeleteUserModelFailureRollsBackSQL",
        "multirag/internal/admin::TestAfterFFAdminDeleteUserFencesLateProviderSQL",
        "multirag/internal/admin::TestAfterFFAdminDeleteUserModernCredentialsSQL",
        "multirag/internal/admin::TestAfterFFAdminNumericModelConsumersSQL",
        "multirag/internal/admin::TestAfterFFAdminRegistrationSQL",
        "multirag/internal/admin::TestAfterFFAdminDeleteUserModelFailureRollsBackSQL/t_ai_user_tenants",
        "multirag/internal/admin::TestAfterFFAdminDeleteUserModelFailureRollsBackSQL/tenant_model",
        "multirag/internal/admin::TestAfterFFAdminDeleteUserModelFailureRollsBackSQL/tenant_model_instance",
        "multirag/internal/dao::TestChatChannelDAOOnPythonSchema",
        "multirag/internal/dao::TestConnectorCursorMigration",
        "multirag/internal/dao::TestConnectorImmediateSchedule",
        "multirag/internal/dao::TestKnowledgebaseNameMigration",
        "multirag/internal/dao::TestTenantLLMPrimaryKeyAndCredentialMigration",
        "multirag/internal/dao::TestTenantLLMStartupMigration",
        "multirag/internal/dao::TestUserCanvasTitleMigration",
        "multirag/internal/dao::TestUserEmailMigration",
        "multirag/internal/handler::TestBuiltinDefaultHTTPAndSQL",
        "multirag/internal/handler::TestChatAudioLiveHTTPAndSQL",
        "multirag/internal/handler::TestDatasetUpdateExplicitParserConfig",
        "multirag/internal/handler::TestListDatasetsParsingStatus",
        "multirag/internal/handler::TestModelInventoryFromEnvironment",
        "multirag/internal/handler::TestProviderSelectorLifecycle",
        "multirag/internal/handler::TestTenantAndUserRegistrationDefaults",
        "multirag/internal/handler::TestChatSessionSSEDeadlineScratchPostgres",
        "multirag/internal/handler::TestRegisteredModelDimensionsAndDefaultsHTTPAndSQL",
        "multirag/internal/handler::TestRegistrationOCRAndTTSDefaults",
        "multirag/internal/harness/graph/checkpoint::TestNATSSaverJetStream",
        "multirag/internal/ingestion::TestIngestorJetStreamRedelivery",
        "multirag/internal/ingestion/pipeline::TestKnowledgeCompilerTemplate",
        "multirag/internal/ingestion/pipeline::TestResumeTemplateChatEndpoint",
        "multirag/internal/service::TestRegistrationCatalogZeroASR",
        "multirag/internal/service::TestChatChannelServiceOnPythonSchema",
        "multirag/internal/handler::TestModelIDConsumersHTTPCLIAndSQL",
        "multirag/internal/handler::TestRandomDatasetIDSQLLifecycleAndConsumerAuthorization",
        "multirag/internal/handler::TestSkillSpaceDeleteConsumerScratchPostgres",
        "multirag/internal/handler::TestSupportedDiscoveryMetadataHTTPAndSQL",
        "multirag/internal/router::TestAfter298RoutesHTTPAndSQL",
        "multirag/internal/router::TestCatalogActualAuthHTTPAndSQL",
        "multirag/internal/router::TestIngestionLogProjectionHTTPAndSQL",
        "multirag/internal/service/document::TestDocumentDeleteLiveIngestionTasks",
        "multirag/internal/service/document::TestDocumentDeleteLiveMissingFileAndRecoveryMirrorsBlockBeforeCancel",
        "multirag/internal/service/document::TestDocumentDeleteLiveMissingFileAndRecoveryMirrorsBlockBeforeCancel/empty-file",
        "multirag/internal/service/document::TestDocumentDeleteLiveMissingFileAndRecoveryMirrorsBlockBeforeCancel/file",
        "multirag/internal/service/document::TestDocumentDeleteLiveMissingFileAndRecoveryMirrorsBlockBeforeCancel/invalid-source",
        "multirag/internal/service/document::TestDocumentDeleteLiveMissingFileAndRecoveryMirrorsBlockBeforeCancel/mirror",
        "multirag/internal/service/document::TestDocumentDeleteLiveMissingFileAndRecoveryMirrorsBlockBeforeCancel/multiple-files",
        "multirag/internal/service/document::TestDocumentDeleteLiveMissingFileAndRecoveryMirrorsBlockBeforeCancel/null-file",
        "multirag/internal/service/document::TestDocumentDeleteLivePendingSQLRecoveryBlocksAndReadyRetires",
        "multirag/internal/service/document::TestDocumentDeleteLivePendingSQLRecoveryBlocksAndReadyRetires/ready",
        "multirag/internal/service/document::TestDocumentDeleteLivePendingSQLRecoveryBlocksAndReadyRetires/unknown",
        "multirag/internal/service/document::TestDocumentDeleteLiveUnknownObjectAndIndexFailuresRemainRetryable",
        "multirag/internal/service/document::TestDocumentDeleteLiveUnknownObjectAndIndexFailuresRemainRetryable/index",
        "multirag/internal/service/document::TestDocumentDeleteLiveUnknownObjectAndIndexFailuresRemainRetryable/object",
        "multirag/internal/service/document::TestDocumentStopLiveSQLFailureCompensatesOnlyOwnNonce",
        "multirag/internal/service/document::TestDocumentStopLiveSQLFailureCompensatesOnlyOwnNonce/cancel_flag",
        "multirag/internal/service/document::TestDocumentStopLiveSQLFailureCompensatesOnlyOwnNonce/runtime_binding",
        "multirag/internal/service::TestSiliconFlowDiscoveryConsumersHTTPAndSQL",
        "multirag/internal/handler::TestAfter10bbeAskChatRAGJWTSQL",
        "multirag/internal/handler::TestAfter10bbeAgentMetadataHTTPAndSQL",
        "multirag/internal/handler::TestHandlerInternalErrorsSQLHTTP",
        "multirag/internal/service::TestAfter10bbeDBProbeMySQLProtocol",
        "multirag/internal/service::TestDeepSeekCatalogDiscoveryConsumersHTTPAndSQL",
        "multirag/internal/service::TestExpandedCatalogDiscoveryConsumersHTTPAndSQL",
        "multirag/internal/handler::TestAgentDownloadHTTP",
        "multirag/internal/service::TestAgentDownloadAuthority",
        "multirag/internal/service::TestAgentDownloadStorageFailures",
        "multirag/internal/storage::TestListObjectsScopedAcrossStores",
        "multirag/internal/storage::TestRuntimeUploadStorageSnapshotsPreserveOwners",
        "multirag/internal/storage::TestMinioStorage_BucketExists",
        "multirag/internal/storage::TestMinioStorage_Copy",
        "multirag/internal/storage::TestMinioStorage_Copy_NonExistentSource",
        "multirag/internal/storage::TestMinioStorage_GetPresignedURL",
        "multirag/internal/storage::TestMinioStorage_GetPresignedURL_NonExistent",
        "multirag/internal/storage::TestMinioStorage_Get_NonExistent",
        "multirag/internal/storage::TestMinioStorage_Health",
        "multirag/internal/storage::TestMinioStorage_Move",
        "multirag/internal/storage::TestMinioStorage_Move_NonExistentSource",
        "multirag/internal/storage::TestMinioStorage_MultipleObjectsInBucket",
        "multirag/internal/storage::TestMinioStorage_ObjExist",
        "multirag/internal/storage::TestMinioStorage_PutAndGet",
        "multirag/internal/storage::TestMinioStorage_Put_EmptyData",
        "multirag/internal/storage::TestMinioStorage_Put_LargeData",
        "multirag/internal/storage::TestMinioStorage_Remove",
        "multirag/internal/storage::TestMinioStorage_RemoveBucket",
        "multirag/internal/storage::TestMinioStorage_Remove_NonExistent",
        "multirag/internal/storage::TestMinioStorage_SpecialCharactersInKey",
        "multirag/internal/storage::TestMinioStorage_TenantID",
        "multirag/internal/storage::TestNewMinioStorage",
        "multirag/internal/storage::TestStorageContextReadCancellationClosesBody",
        "multirag/internal/storage::TestRuntimeUploadAdapterRetainsActorForEntireObjectLifecycle",
        "multirag/internal/storage::TestRuntimeUploadAdapterS3ConfigurationSnapshotHonorsExplicitEmptyValues",
        "multirag/internal/service/document::TestFileLinkScratchLifecycle",
        "multirag/internal/service/document::TestFileLinkReplaceSerializesRetirement",
        "multirag/internal/service::TestMemoryForgetScratch",
        "multirag/internal/service::TestMemoryForgetCanceledWriteRetainsAuthority",
        "multirag/internal/engine/infinity::TestMemoryMessageInfinityScratch",
        "multirag/internal/service::TestForgotPasswordScratch",
        "multirag/internal/service::TestForgotSMTPDeadlineAndCancellation",
        "multirag/internal/service::TestForgotSMTPAcceptedBeforeCancellation",
        "multirag/internal/service::TestForgotResetUnknownCommitDoesNotRestoreProof",
        "multirag/internal/service::TestForgotResetPendingCommitWaitsForLockedReadback",
        "multirag/internal/service::TestForgotResetCommitReadbackDeadlineDoesNotRestoreProof",
        "multirag/internal/handler::TestRecoveryOriginBeforeEffects",
        "multirag/internal/handler::TestRecoveryCookiePolicy",
        "multirag/internal/handler::TestParseMemoryMessagePath",
        "multirag/internal/service/document::TestDocumentDeleteRegressionScratch",
        "multirag/internal/router::TestAfterDCFRouterScratch",
        "multirag/internal/skills::TestLegacyEmbeddingScratchPostgres",
        "multirag/internal/router::TestAfter33GManagementHTTPAndSQL",
        "multirag/internal/router::TestAfter33GManagementHTTPAndSQL/built_CLI_consumer",
    }
)


def requires_runtime(paths: list[str]) -> bool:
    """Unknown/empty selections fail closed; test fixtures are not documentation."""

    def documentation(path: str) -> bool:
        return path in {"AGENTS.md", "CLAUDE.md", "README.md", "tests/README.md", ".github/copilot-instructions.md"} or (path.startswith("docs/") and path.endswith((".md", ".rst")))

    return not paths or any(not documentation(path) for path in paths)


def changed_scope(event: str, payload: dict[str, Any]) -> bool:
    if event == "pull_request":
        base = payload.get("pull_request", {}).get("base", {}).get("sha", "")
    elif event == "merge_group":
        base = payload.get("merge_group", {}).get("base_sha", "")
    elif event == "push":
        base = payload.get("before", "")
    else:
        return True  # Explicit dispatches always revalidate.
    if not re.fullmatch(r"[0-9a-f]{40}", base) or base == "0" * 40:
        return True
    result = subprocess.run(["git", "diff", "--name-only", "--no-renames", "-z", base, "HEAD"], cwd=ROOT, capture_output=True, check=False)
    if result.returncode:
        return True
    # Git -z reports raw filesystem names. Newlines are part of a name.
    try:
        paths = [os.fsdecode(path) for path in result.stdout.split(b"\0") if path]
    except UnicodeDecodeError:
        return True
    return requires_runtime(paths)


def lane_paths(lane: str) -> list[Path]:
    if lane == "unit":
        return sorted((ROOT / "tests/unit").rglob("test_*.py"))
    from tests.support.integration_suites import suite_paths

    return suite_paths(lane)


def recorded_seconds(lane: str) -> dict[str, float]:
    """Seconds each file of a lane takes in CI; `audit` prints the current ones after a green run."""
    seconds: dict[str, float] = json.loads((ROOT / f"tests/support/{lane}_durations.json").read_text(encoding="utf-8"))
    return seconds


def partition(lane: str, index: int) -> list[Path]:
    """Give the slowest remaining file to the lightest shard, by recorded CI time.

    Files without a record count as an average one and go last, so adding a test
    never moves a measured file to another shard.
    """
    count = SHARDS[lane]
    if not 0 <= index < count:
        raise ValueError(f"The {lane} lane has the disjoint shards 0..{count - 1}")
    paths = lane_paths(lane)
    seconds = recorded_seconds(lane)
    average = fmean(seconds.values())
    loads = [0.0] * count
    shards: list[set[Path]] = [set() for _ in range(count)]
    for path in sorted(paths, key=lambda path: (path.name not in seconds, -seconds.get(path.name, average), path.name)):
        lightest = loads.index(min(loads))
        loads[lightest] += seconds.get(path.name, average)
        shards[lightest].add(path)
    return [path for path in paths if path in shards[index]]


def durations(lane: str, directory: Path) -> dict[str, float]:
    """Sum setup, call and teardown per file over the shard reports of one run."""
    seconds: dict[str, float] = {}
    for index in range(SHARDS[lane]):
        root = directory / f"{lane}-{index}"
        # A file whose tests all belong to another lane has no test case here.
        names = {Path(path).stem: Path(path).name for path in json.loads((root / "run.json").read_text())["paths"]}
        seconds.update(dict.fromkeys(names.values(), 0.0))
        for case in ET.parse(root / "junit.xml").iter("testcase"):
            if name := next((names[part] for part in case.attrib["classname"].split(".") if part in names), None):
                seconds[name] += float(case.attrib["time"])
    return {name: round(seconds[name], 1) for name in sorted(seconds)}


def audit(lane: str, directory: Path, sha: str) -> None:
    """Every file of a lane must occur exactly once in successful same-SHA reports."""
    count = SHARDS[lane]
    seen: Counter[str] = Counter()
    for index in range(count):
        root = directory / f"{lane}-{index}"
        identity = json.loads((root / "partition.json").read_text())
        run = json.loads((root / "run.json").read_text())
        expected = [path.relative_to(ROOT).as_posix() for path in partition(lane, index)]
        if identity != {"sha": sha, "index": index, "count": count, "paths": expected} or run.get("paths") != expected or run.get("suite") != lane or run.get("exit_code") != 0:
            raise ValueError(f"Incomplete or mismatched {lane} shard {index}")
        document = ET.parse(root / "junit.xml").getroot()
        suites = document.iter("testsuite")
        totals = dict.fromkeys(("tests", "failures", "errors", "skipped"), 0)
        for suite in suites:
            for key in totals:
                totals[key] += int(suite.attrib.get(key, 0))
        xfails = sum(element.attrib.get("type") == "pytest.xfail" for element in document.iter("skipped"))
        # Unit tests may skip by platform; an integration skip means a missing service.
        unexpected = 0 if lane == "unit" else totals["skipped"] - xfails
        if totals["tests"] <= xfails or totals["failures"] or totals["errors"] or unexpected:
            raise ValueError(f"Unsuccessful {lane} shard {index}")
        seen.update(expected)
    if seen != Counter(path.relative_to(ROOT).as_posix() for path in lane_paths(lane)):
        raise ValueError(f"The {lane} partition omitted or duplicated files")


def needs_go(lane: str, index: int) -> bool:
    """Whether a file of this shard builds the Go CLI."""
    from tests.support.integration_suites import GO_TOOLCHAIN_TESTS

    return any(path.name in GO_TOOLCHAIN_TESTS for path in partition(lane, index))


def run_shard(lane: str, index: int, reports: Path, extra: list[str]) -> int:
    paths = [path.relative_to(ROOT).as_posix() for path in partition(lane, index)]
    report = (reports / f"{lane}-{index}").resolve()
    report.mkdir(parents=True, exist_ok=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    (report / "partition.json").write_text(json.dumps({"sha": sha, "index": index, "count": SHARDS[lane], "paths": paths}, indent=2))
    if lane != "unit":
        from scripts.run_integration import main as run

        return run(["--suite", lane, "--workers", "0", "--report-dir", str(report), "--", *paths, "-q", *extra])
    environment = {**os.environ, "COVERAGE_FILE": str(report / "coverage.data")}
    command = [sys.executable, "-m", "pytest", *paths, "-q", "--durations=25", f"--junitxml={report / 'junit.xml'}", *extra]
    code = subprocess.run(command, cwd=ROOT, env=environment, check=False).returncode
    (report / "run.json").write_text(json.dumps({"suite": lane, "exit_code": code, "paths": paths}, indent=2))
    return code


def required_gate(needs: dict[str, Any]) -> None:
    expected = {"changes", "lint", "security"} | RUNTIME_JOBS
    if set(needs) != expected or needs["changes"]["result"] != "success":
        raise ValueError("Required job inventory or scope result is incomplete")
    runtime = needs["changes"].get("outputs", {}).get("runtime")
    if runtime not in {"true", "false"}:
        raise ValueError("Missing runtime scope decision")
    for name, job in needs.items():
        wanted = "skipped" if runtime == "false" and name in RUNTIME_JOBS else "success"
        if job["result"] != wanted:
            raise ValueError(f"Required job {name}: {job['result']} (expected {wanted})")


def audit_go(path: Path, *, require_ci_tests: bool = False) -> dict[str, Any]:
    allowed = {f"multirag/internal/{package}::{test}" for package, tests in GO_LIVE_OPT_INS.items() for test in tests}
    started: Counter[str] = Counter()
    finished: Counter[str] = Counter()
    counts: Counter[str] = Counter()
    opt_ins: list[str] = []
    passed: set[str] = set()
    for line in path.read_text().splitlines():
        event = json.loads(line)
        action, package, test = event["Action"], event.get("Package", ""), event.get("Test")
        if action in {"fail", "build-fail"}:
            raise ValueError(f"Failed Go event: {package}::{test}")
        if action == "pass" and test:
            passed.add(f"{package}::{test}")
        if action == "start":
            started[package] += 1
        if action in {"pass", "skip"}:
            counts[f"{action}_{'test' if test else 'package'}"] += 1
            if not test:
                finished[package] += 1
            elif action == "skip":
                identity = f"{package}::{test}"
                if identity in GO_REQUIRED_TESTS or identity not in allowed:
                    raise ValueError(f"Unexpected Go skip: {identity}")
                opt_ins.append(identity)
    if not started or started != finished or not counts["pass_test"]:
        raise ValueError("Empty or incomplete Go evidence")
    if require_ci_tests and not GO_REQUIRED_TESTS <= passed:
        raise ValueError(f"Missing required Go tests: {sorted(GO_REQUIRED_TESTS - passed)}")
    return {"counts": dict(counts), "unverified_live_opt_ins": opt_ins}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("scope", "toolchains", "shard", "audit", "go-audit", "required"))
    parser.add_argument("--lane", choices=sorted(SHARDS), action="append", default=[])
    parser.add_argument("--index", type=int, default=0)
    parser.add_argument("--reports", type=Path, default=ROOT / ".test-results")
    args, extra = parser.parse_known_args()
    if extra and args.command != "shard":
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    if (args.command in {"toolchains", "shard"} and len(args.lane) != 1) or (args.command == "audit" and not args.lane):
        parser.error("--lane is required")
    if args.command == "scope":
        runtime = changed_scope(os.environ["GITHUB_EVENT_NAME"], json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()))
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
            stream.write(f"runtime={str(runtime).lower()}\n")
    elif args.command == "toolchains":
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
            stream.write(f"go={str(needs_go(args.lane[0], args.index)).lower()}\n")
    elif args.command == "shard":
        return run_shard(args.lane[0], args.index, args.reports, extra)
    elif args.command == "audit":
        for lane in args.lane:
            audit(lane, args.reports, os.environ["GITHUB_SHA"])
            print(lane, json.dumps(durations(lane, args.reports)))
    elif args.command == "go-audit":
        summary = audit_go(args.reports / "tests.jsonl", require_ci_tests=True)
        (args.reports / "summary.json").write_text(json.dumps(summary, indent=2))
        print(json.dumps(summary, indent=2))
    else:
        required_gate(json.loads(os.environ["NEEDS_JSON"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
