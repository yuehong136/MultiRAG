"""Container consumers must start only after authoritative schema bootstrap."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.support.resource_journal import ResourceJournal

ENTRYPOINT = Path(__file__).resolve().parents[2] / "docker" / "entrypoint.sh"


def _run_entrypoint(tmp_path: Path, *, fail: bool, strict: bool, migrate: bool) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    journal = ResourceJournal("docker-schema-bootstrap")
    shim = tmp_path / "python-shim"
    calls_file = tmp_path / "python-calls.jsonl"
    journal.event("reserve-entrypoint-probe", shim=str(shim), calls=str(calls_file), process_group="new session; child pid")
    shim.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        "with open(os.environ['BOOTSTRAP_CALLS'], 'a') as output:\n"
        "    output.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if sys.argv[1:3] == ['-m', 'api.db.schema_bootstrap']:\n"
        "    sys.exit(41 if os.environ['BOOTSTRAP_FAIL'] == '1' else 0)\n"
        "time.sleep(30)\n",
    )
    shim.chmod(0o700)
    environment = {
        **os.environ,
        "PYTHON_BIN": str(shim),
        "BOOTSTRAP_CALLS": str(calls_file),
        "BOOTSTRAP_FAIL": str(int(fail)),
        "STRICT_MODE": str(int(strict)),
        "SKIP_CONFIG_GENERATE": "1",
        "MULTIRAG_RENDER_CONFIG_ONLY": "0",
        "USE_DOCLING": "false",
        "ENABLE_WEBSERVER": "0",
        "API_PROXY_SCHEME": "python",
    }
    process = subprocess.Popen(
        ["bash", str(ENTRYPOINT), "--disable-redis", "--disable-server", "--disable-datasync", "--disable-taskexecutor", *(["--migrate"] if migrate else [])],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    calls: list[list[str]] = []
    try:
        journal.event("entrypoint-spawned", pid=process.pid, pgid=process.pid)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            calls = [json.loads(line) for line in calls_file.read_text().splitlines()] if calls_file.exists() else []
            if process.poll() is not None or len(calls) > 1:
                break
            time.sleep(0.02)
    finally:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            stdout, stderr = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            stdout, stderr = process.communicate(timeout=5)
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            group_absent = True
        else:
            group_absent = False
        journal.event("entrypoint-cleanup", pid=process.pid, exit=process.returncode, process_group_absent=group_absent)
        assert group_absent, "Owned entrypoint process group remains after cleanup"
    calls = [json.loads(line) for line in calls_file.read_text().splitlines()] if calls_file.exists() else []
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr), calls


@pytest.mark.parametrize("migrate", [False, True])
@pytest.mark.parametrize("strict", [False, True], ids=["default", "strict"])
def test_schema_failure_stops_container_before_any_consumer(tmp_path: Path, strict: bool, migrate: bool) -> None:
    result, calls = _run_entrypoint(tmp_path, fail=True, strict=strict, migrate=migrate)

    assert result.returncode == 1, result.stdout + result.stderr
    assert len(calls) == 1, calls
    assert calls[0] == ["-m", "api.db.schema_bootstrap", *(["--migrate"] if migrate else [])]
    assert "数据库引导完成" not in result.stdout


@pytest.mark.parametrize("migrate", [False, True])
def test_successful_schema_bootstrap_precedes_container_consumers(tmp_path: Path, migrate: bool) -> None:
    result, calls = _run_entrypoint(tmp_path, fail=False, strict=False, migrate=migrate)

    assert len(calls) == 2, (calls, result.stdout, result.stderr)
    assert calls[0] == ["-m", "api.db.schema_bootstrap", *(["--migrate"] if migrate else [])]
    assert calls[1] == ["admin/server/admin_server.py"]


@pytest.mark.parametrize("migrate", [False, True])
def test_development_launcher_checks_schema_before_starting_workers(tmp_path: Path, migrate: bool) -> None:
    # Stop the launcher at the real preflight boundary. No API or worker may
    # run after a failed check, even if only a worker was requested.
    shim = tmp_path / "uv"
    python = tmp_path / "python"
    shim.write_text('#!/bin/sh\necho "$SCHEMA_TEST_PYTHON"\n')
    python.write_text('#!/bin/sh\necho "$@"\nexit 41\n')
    shim.chmod(0o700)
    python.chmod(0o700)
    result = subprocess.run(
        ["bash", str(ENTRYPOINT.with_name("launch_backend_service.sh")), *(["--migrate"] if migrate else []), "task_executor"],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "API_PROXY_SCHEME": "python", "SCHEMA_TEST_PYTHON": str(python)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 41, (result.stdout, result.stderr)
    assert result.stdout.strip() == "-m api.db.schema_bootstrap" + (" --migrate" if migrate else "")


def _launch_workers(tmp_path: Path, scheme: str, *args: str, fail_first: bool = False) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    script = tmp_path / "docker" / "launch_backend_service.sh"
    script.parent.mkdir(exist_ok=True)
    script.write_bytes(ENTRYPOINT.with_name(script.name).read_bytes())
    (tmp_path / "bin").mkdir(exist_ok=True)
    calls = tmp_path / "calls"
    calls.unlink(missing_ok=True)
    dictionary = tmp_path / "dict"
    for name in [
        "rag/huqie.txt",
        "rag/huqie.trie",
        "rag/pos-id.def",
        "opencc/zht2zhs.ini",
        "opencc/trad_to_simp_characters.ocd",
        "opencc/trad_to_simp_phrases.ocd",
        *(f"wordnet/{part}" for pos in ["adj", "adv", "noun", "verb"] for part in [f"data.{pos}", f"index.{pos}", f"{pos}.exc"]),
    ]:
        path = dictionary / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text("dict")
    for name, body in {
        "uv": 'echo "$BIN/python"',
        "python": 'echo "py $*" >> "$CALLS"',
        "bin/multirag_server": 'test -s "$RAG_DICT_PATH/rag/huqie.trie" || exit 50\necho "go $*" >> "$CALLS"\nif [ "$FAIL_FIRST" = 1 ] && [ "$(wc -l < "$CALLS")" -eq 1 ]; then exit 17; fi',
    }.items():
        executable = tmp_path / name
        executable.write_text("#!/bin/sh\n" + body + "\n")
        executable.chmod(0o700)
    result = subprocess.run(
        ["bash", str(script), *args],
        env={
            **os.environ,
            "BIN": str(tmp_path),
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "API_PROXY_SCHEME": scheme,
            "CALLS": str(calls),
            "FAIL_FIRST": str(int(fail_first)),
            "RAG_DICT_PATH": str(dictionary),
            "WS": "1" if fail_first else "2",
        },
        capture_output=True,
        text=True,
        timeout=12,
    )
    return result, calls.read_text().splitlines() if calls.exists() else []


@pytest.mark.parametrize("alias", ["task_executor", "task-executor", "taskexecutor", "ingestor"])
def test_development_launcher_go_workers_skip_python_schema(tmp_path: Path, alias: str) -> None:
    result, calls = _launch_workers(tmp_path, "go", alias)
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls == ["go --ingestor"] * 2


def test_development_launcher_worker_retry_and_mode_boundary(tmp_path: Path) -> None:
    result, calls = _launch_workers(tmp_path, "go", "ingestor", fail_first=True)
    assert result.returncode == 0 and calls == ["go --ingestor"] * 2
    assert "status 17" in result.stderr
    for scheme in ("python", "hybrid"):
        result, calls = _launch_workers(tmp_path, scheme, "ingestor")
        assert result.returncode == 0 and calls[0] == "py -m api.db.schema_bootstrap"
        assert sorted(calls[1:]) == ["py -m core.svr.task_executor -i 0", "py -m core.svr.task_executor -i 1"]
    result, calls = _launch_workers(tmp_path, "go", "ingestor", "data_sync")
    assert result.returncode == 0 and calls[0] == "py -m api.db.schema_bootstrap"
    assert sorted(calls[1:]) == ["go --ingestor", "go --ingestor", "py -m core.svr.sync_data_source"]
    for scheme, args, code in (("go", ["--migrate", "ingestor"], 2), ("other", ["ingestor"], 2), ("go", ["--help"], 0)):
        result, calls = _launch_workers(tmp_path, scheme, *args)
        assert result.returncode == code and not calls
        if not code:
            assert "ingestor" in result.stdout
