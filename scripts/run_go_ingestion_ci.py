"""Run Go regressions against disposable PostgreSQL databases and a loopback JetStream."""

import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from urllib.parse import quote

from resource_journal import Journal

TESTS = {
    "MULTIRAG_AFTERAAB_M_CONFIG": ("TestBuiltinDefaultHTTPAndSQL", "multirag_go_models_afteraab_m_20261029"),
    "MULTIRAG_CHAT_AUDIO_CONFIG": ("TestChatAudioLiveHTTPAndSQL", "multirag_chat_audio_ci"),
    "MULTIRAG_AFTER59_G_CHANNEL_CONFIG": ("TestChatChannelDAOOnPythonSchema", "multirag_after59_g_channels"),
    "MULTIRAG_CHANNEL_TEST_CONFIG": ("TestChatChannelServiceOnPythonSchema", "multirag_channel_test_service_ci"),
    "MULTIRAG_GO_EMAIL_MIGRATION_CONFIG": ("TestUserEmailMigration", "multirag_batch_g_migration_ci"),
    "MULTIRAG_GO_INGESTOR_CONFIG": ("TestIngestorJetStreamRedelivery", "multirag_batch_g_ingestor_ci"),
    "MULTIRAG_GO_REGISTRATION_CONFIG": ("TestRegistrationOCRAndTTSDefaults", "multirag_batch_g_media_ci"),
    "MULTIRAG_BATCH_G_CONFIG": ("TestRegistrationCatalogZeroASR", "multirag_batch_g_asr_ci"),
}
# These tests run serially in the DAO package on the same migration database as TestUserEmailMigration.
MIGRATION_TESTS = (
    "TestConnectorCursorMigration",
    "TestConnectorImmediateSchedule",
    "TestKnowledgebaseNameMigration",
    "TestTenantLLMPrimaryKeyAndCredentialMigration",
    "TestTenantLLMStartupMigration",
    "TestUserCanvasTitleMigration",
)
INGESTION_TESTS = tuple(test for test, _ in TESTS.values()) + MIGRATION_TESTS
DOCUMENT_TESTS = ("TestUpdateDatasetDocumentHTTP", "TestGetMCPServerHTTP")
# These receive the Python Channel schema and a DSN instead of a server configuration.
CHANNEL_CONFIGS = frozenset({"MULTIRAG_AFTER59_G_CHANNEL_CONFIG", "MULTIRAG_CHANNEL_TEST_CONFIG"})
ADMIN_TESTS = ("TestAdminStatisticsIntegration", "TestAdminIngestionSummaryIntegration", "TestAdminIngestionOperationsIntegration", "TestAdminIngestionCLIExecutable")
# Requires the registered runner: it journals its case before creating a schema and a signing config.
HISTORY_TESTS = ("TestIngestionLogProjectionHTTPAndSQL",)


def pattern(names: tuple[str, ...]) -> str:
    return "^(" + "|".join(names) + ")$"


@contextmanager
def owned_database(name: str, journal: Journal) -> Iterator[None]:
    # These identifiers come exclusively from TESTS. All commands use the same TCP endpoint.
    query = ["psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-d", "postgres", "-c", f"SELECT count(*) FROM pg_database WHERE datname='{name}'"]
    journal.event("reserve-database", database=name, host=os.environ["PGHOST"], port=os.environ["PGPORT"])
    if subprocess.check_output(query, text=True).strip() != "0":
        raise RuntimeError(f"Database already exists: {name}")
    subprocess.run(["createdb", "--", name], check=True)
    try:
        yield
    finally:
        subprocess.run(["dropdb", "--force", "--", name], check=True)
        absent = subprocess.check_output(query, text=True).strip() == "0"
        journal.event("database-cleanup", database=name, absent=absent)
        if not absent:
            raise RuntimeError(f"Database remains: {name}")


def run() -> None:
    host = os.environ["PGHOST"]
    if host != "127.0.0.1":
        raise ValueError("Go CI fixtures require a loopback PostgreSQL server")
    port, user, password = int(os.environ["PGPORT"]), os.environ["PGUSER"], os.environ["PGPASSWORD"]
    nats_port = int(os.environ["NATS_PORT"])
    environment = {
        **os.environ,
        "REQUIRE_SERVICES": "1",
        "MULTIRAG_GO_INGESTOR_BIN": str(Path(".test-results/go/bin/multirag_server").resolve(strict=True)),
    }
    with ExitStack() as scope:
        journal = Journal(Path(".test-results/go/ingestion-fixtures.jsonl"), create=True)
        scope.callback(journal.close)
        private = Path(scope.enter_context(tempfile.TemporaryDirectory(prefix="go-ingestion-", dir=os.environ.get("RUNNER_TEMP"))))
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            environment["MULTIRAG_BATCH_G_ZERO_ADDR"] = f"127.0.0.1:{listener.getsockname()[1]}"
        for variable, (_, database) in TESTS.items():
            scope.enter_context(owned_database(database, journal))
            config: dict[str, object]
            if variable == "MULTIRAG_AFTERAAB_M_CONFIG":
                config = {"host": host, "port": port, "user": user, "password": password, "database": database}
            elif variable in CHANNEL_CONFIGS:
                subprocess.run(
                    ["psql", "-Xq", "-v", "ON_ERROR_STOP=1", "-d", database, "-f", os.environ["GO_CHANNEL_SCHEMA"]],
                    stdout=subprocess.DEVNULL,
                    check=True,
                )
                dsn = f"postgres://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}/{database}?sslmode=disable&search_path=usr_ai"
                config = {"DSN": dsn}
            else:
                config = {
                    "database": {"driver": "postgres", "host": host, "port": port, "database": database, "username": user, "password": password},
                    "multirag": {"secret_key": secrets.token_hex(24)},
                    "authentication": {"enable_register": True},
                    "ingestor": {"mq_type": "nats"},
                    "nats": {"host": "127.0.0.1", "port": nats_port},
                }
                if variable == "MULTIRAG_GO_REGISTRATION_CONFIG":
                    config["user_default_llm"] = {
                        "default_models": {
                            "tts_model": {"name": "tts-1", "factory": "OpenAI", "api_key": "ci-tts"},
                            "ocr_model": {"name": "mistral-ocr-2512", "factory": "Mistral", "api_key": "ci-ocr"},
                        }
                    }
            path = private / f"{database}.json"
            path.write_text(json.dumps(config))
            environment[variable] = str(path)
        subprocess.run(
            ["go", "test", "-race", "-count=1", "-json", "./internal/dao", "./internal/handler", "./internal/ingestion", "./internal/service", "-run", pattern(INGESTION_TESTS)],
            env=environment,
            check=True,
        )

        run_document_and_admin(environment, private, journal)


def run_document_and_admin(environment: dict[str, str], private: Path, journal: Journal) -> None:
    database = "multirag_test_document_admin_ci"
    tools = json.loads(Path(environment["MULTIRAG_AFTERDCF_G_CONFIG"]).read_text())
    user = quote(environment["PGUSER"], safe="")
    password = quote(environment["PGPASSWORD"], safe="")
    dsn = f"postgres://{user}:{password}@{environment['PGHOST']}:{environment['PGPORT']}/{database}?sslmode=disable"
    nats = private / "admin-nats.json"
    nats.write_text(json.dumps({"nats": {"host": "127.0.0.1", "port": int(environment["NATS_PORT"])}, "ingestor": {"mq_type": "nats"}}))
    environment = {
        **environment,
        "MULTIRAG_GO_PATCH_TEST_POSTGRES": dsn,
        "MULTIRAG_GO_PATCH_TEST_REDIS": f"{tools['Redis']['Host']}:{tools['Redis']['Port']}",
        "MULTIRAG_GO_PATCH_TEST_ES": tools["Elasticsearch"]["Hosts"],
        "MULTIRAG_GO_PATCH_TEST_MINIO": tools["MinIO"]["Host"],
        "MULTIRAG_GO_PATCH_TEST_MINIO_USER": tools["MinIO"]["User"],
        "MULTIRAG_GO_PATCH_TEST_MINIO_PASSWORD": tools["MinIO"]["Password"],
        "MULTIRAG_GO_TEST_POSTGRES_DSN": dsn,
        "MULTIRAG_GO_ADMIN_NATS_CONFIG": str(nats),
        "MULTIRAG_GO_ADMIN_CLI_BIN": str(Path(".test-results/go/bin/multirag-cli").resolve(strict=True)),
    }
    with owned_database(database, journal):
        for package, names in (("handler", DOCUMENT_TESTS), ("admin", ADMIN_TESTS)):
            subprocess.run(["go", "test", "-race", "-count=1", "-json", "-tags", "integration", "./internal/" + package, "-run", pattern(names)], env=environment, check=True)
        run_history(environment)


def run_history(environment: dict[str, str]) -> None:
    evidence = Path(".test-results/go/ingestion-history-cases")
    evidence.mkdir(mode=0o700)
    # The runner gives the child private caches; reuse the compiled race build instead.
    cache, modules = subprocess.check_output(["go", "env", "GOCACHE", "GOMODCACHE"], env=environment, text=True).split()
    command = [
        sys.executable,
        "scripts/run_registered.py",
        "--label",
        "go-ingestion-history",
        "--evidence-root",
        str(evidence),
        "--input",
        "internal/router/after53_g_live_test.go",
        "--",
        "env",
        f"GOCACHE={cache}",
        f"GOMODCACHE={modules}",
        "go",
        "test",
        "-race",
        "-count=1",
        "-json",
        "./internal/router",
        "-run",
        pattern(HISTORY_TESTS),
    ]
    # The runner prints its own summary; only the recorded go test output is Go evidence.
    runner = subprocess.run(command, env=environment, stdout=subprocess.PIPE, text=True)
    for output in sorted(evidence.glob("*.output")):
        sys.stdout.write(output.read_text())
    sys.stdout.flush()
    if runner.returncode:
        raise subprocess.CalledProcessError(runner.returncode, command, runner.stdout)


if __name__ == "__main__":
    if sys.argv[1:] == ["--test-pattern"]:
        print(pattern(INGESTION_TESTS + DOCUMENT_TESTS + HISTORY_TESTS))
    else:
        run()
