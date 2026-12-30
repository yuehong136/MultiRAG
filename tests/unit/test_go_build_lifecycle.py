"""The Go launcher starts the three built services and reaps its own children."""

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from tests.support.resource_journal import ResourceJournal

SERVICES = ("admin", "ingestor", "api")


def test_build_help_points_to_go_only_download() -> None:
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(["bash", "build.sh", "--help"], cwd=root, capture_output=True, text=True, timeout=10, check=True)
    assert "uv run python ragflow_deps/download_go_deps.py" in result.stdout
    assert (root / "ragflow_deps" / "download_go_deps.py").is_file()


@pytest.mark.parametrize("first", SERVICES)
def test_go_launcher_returns_child_failure_and_stops_sibling(tmp_path: Path, first: str) -> None:
    journal = ResourceJournal("go-build-launcher")
    for name in SERVICES:
        path = tmp_path / name
        journal.event("reserve-file", path=str(path), purpose="controlled Go launcher child")
        pid_file = shlex.quote(str(tmp_path / (name + ".pid")))
        record_pid = f'printf "%s\\n" "$$" > {pid_file}\n'
        if name == first:
            ready = " && ".join(f"[ -s {shlex.quote(str(tmp_path / (peer + '.pid')))} ]" for peer in SERVICES if peer != first)
            action = record_pid + f"for ((attempt=0; attempt<100; attempt++)); do\n  if {ready}; then exit 7; fi\n  sleep 0.02\ndone\necho 'Timed out waiting for sibling PIDs' >&2\nexit 8\n"
        else:
            action = "trap 'exit 0' TERM\n" + record_pid + "while true; do sleep 0.1; done\n"
        path.write_text("#!/bin/bash\n" + action)
        path.chmod(0o700)
    launcher = tmp_path / "multirag_server"
    journal.event("reserve-file", path=str(launcher), purpose="controlled Go service dispatcher")
    launcher.write_text('#!/bin/bash\ncd "$(dirname "$0")" || exit 9\nexec "./${1#--}"\n')
    launcher.chmod(0o700)
    build = Path(__file__).resolve().parents[2] / "build.sh"
    command = [
        "bash",
        "-c",
        f"source {shlex.quote(str(build))}\nMULTIRAG_SERVER_BINARY={shlex.quote(str(launcher))}\nrun",
    ]
    journal.event("reserve-process", command=command, cwd=str(tmp_path), group="inherited registered runner group")
    process = subprocess.Popen(command, cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    journal.event("spawned", pid=process.pid, pgid=os.getpgid(process.pid))
    stdout, stderr = process.communicate(timeout=5)
    assert process.returncode == 7, (stdout, stderr)
    for name in SERVICES:
        pid = int((tmp_path / (name + ".pid")).read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        journal.event("process-cleanup-readback", pid=pid, absent=True)


@pytest.mark.parametrize("platform,library", [("Darwin", "liboffice_oxide.a"), ("Linux", "liboffice_oxide.so")])
def test_optional_office_build_uses_prepared_platform_library(tmp_path: Path, platform: str, library: str) -> None:
    """A flag/config check; native parser execution is covered separately."""
    prefix = tmp_path / "office"
    (prefix / "include/office_oxide_c").mkdir(parents=True)
    (prefix / "lib").mkdir()
    (prefix / "include/office_oxide_c/office_oxide.h").touch()
    (prefix / "lib" / library).write_bytes(b"\x000.1.8\x00")
    build = Path(__file__).resolve().parents[2] / "build.sh"
    command = [
        "bash",
        "-c",
        f'source {shlex.quote(str(build))}\nuname() {{ echo {platform}; }}\nMULTIRAG_GO_BUILD_TAGS=office_oxide\nOFFICE_OXIDE_PREFIX={shlex.quote(str(prefix))}\nsetup_cgo_env\necho "$CGO_CFLAGS"\necho "$CGO_LDFLAGS"',
    ]
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True, timeout=5)
    assert f"-I{prefix}/include/office_oxide_c" in result.stdout
    assert "-DMULTIRAG_OFFICE_OXIDE_v0_1_8=1" in result.stdout
    if platform == "Darwin":
        assert str(prefix / "lib" / library) in result.stdout
        assert "-framework Security -framework CoreFoundation -liconv" in result.stdout
        assert "-loffice_oxide" not in result.stdout
    else:
        assert f"-L{prefix}/lib -loffice_oxide -Wl,-rpath,{prefix}/lib" in result.stdout


def test_docx_runner_uses_generated_fixtures_in_the_ci_integration_tier(tmp_path: Path) -> None:
    """Run the Python generator and build.sh, recording the final Go invocation."""
    root = Path(__file__).resolve().parents[2]
    (tmp_path / "include/office_oxide_c").mkdir(parents=True)
    (tmp_path / "include/office_oxide_c/office_oxide.h").touch()
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib/liboffice_oxide.a").write_bytes(b"\x000.1.8\x00")
    go = tmp_path / "go"
    go.write_text(
        '#!/bin/bash\nset -eu\ntest "$CI" = true\ntest "$CGO_ENABLED" = 1\n'
        'test -s "$MULTIRAG_DOCX_FIXTURES/with_image.docx"\ntest -s "$MULTIRAG_DOCX_FIXTURES/with_table_blocks.json"\n'
        'echo "args=$*"\necho "fixtures=$MULTIRAG_DOCX_FIXTURES"\n'
    )
    go.chmod(0o700)
    env = {**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"], "CI": "true", "OFFICE_OXIDE_PREFIX": str(tmp_path)}
    result = subprocess.run([sys.executable, "scripts/test_go_docx.py"], cwd=root, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "args=test -count=1 -tags office_oxide,integration -race -v ./internal/deepdoc/parser/docx" in result.stdout.splitlines()
    [folder] = [line.removeprefix("fixtures=") for line in result.stdout.splitlines() if line.startswith("fixtures=")]
    assert not Path(folder).exists()


def test_go_test_entrypoint_preserves_arguments_and_failure(tmp_path: Path) -> None:
    build = Path(__file__).resolve().parents[2] / "build.sh"
    command = f"""
source {shlex.quote(str(build))}
go() {{
    printf '<%s>' "$CGO_ENABLED" "$GOPROXY" "$@"
    return 7
}}
main --test -- -run 'Example/with spaces' ./internal/harness/core
"""
    env = {**os.environ, "MULTIRAG_GO_BUILD_TAGS": "custom", "GOPROXY": "off", "CGO_ENABLED": "0"}
    result = subprocess.run(["bash", "-c", command], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=5)
    assert result.returncode == 7
    assert result.stdout.endswith("<1><off><test><-count=1><-tags><custom><-run><Example/with spaces><./internal/harness/core>")


def test_go_test_default_includes_server_and_all_package_trees(tmp_path: Path) -> None:
    build = Path(__file__).resolve().parents[2] / "build.sh"
    command = f"""
source {shlex.quote(str(build))}
go() {{ echo "args=$*"; }}
main -t
"""
    result = subprocess.run(["bash", "-c", command], cwd=tmp_path, env={**os.environ, "MULTIRAG_GO_BUILD_TAGS": ""}, capture_output=True, text=True, check=True, timeout=5)
    assert [line for line in result.stdout.splitlines() if line.startswith("args=")] == [
        "args=test -count=1 -tags  ./cmd/multirag_server.go ./cmd/multirag_server_test.go ./cmd/server_shutdown_test.go",
        "args=test -count=1 -tags  ./internal/... ./tools/... ./tests/...",
    ]


@pytest.mark.parametrize(
    ("mode", "tags"),
    [
        ("--test-integration", "custom,integration"),
        ("--test-manual", "custom,manual"),
        ("--test-e2e", "custom,e2e,pdf_native"),
        ("--test-all", "custom,integration,e2e,pdf_native"),
    ],
)
@pytest.mark.parametrize("separator", ["", "--"])
def test_go_test_tiers_preserve_flags_and_exit_code(tmp_path: Path, mode: str, tags: str, separator: str) -> None:
    build = Path(__file__).resolve().parents[2] / "build.sh"
    command = f"""
source {shlex.quote(str(build))}
setup_pdf_static() {{ echo "pdf-setup"; }}
go() {{
    printf '<%s>' "$CGO_ENABLED" "$GOPROXY" "$@"
    return 7
}}
main {mode} {separator} -run 'Example/with spaces' -race ./internal/storage
"""
    env = {**os.environ, "CI": "", "MULTIRAG_GO_BUILD_TAGS": "custom", "GOPROXY": "off", "CGO_ENABLED": "0"}
    result = subprocess.run(["bash", "-c", command], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=5)
    assert result.returncode == 7
    assert result.stdout.endswith(f"<1><off><test><-count=1><-tags><{tags}><-run><Example/with spaces><-race><./internal/storage>")
    assert ("pdf-setup" in result.stdout) == ("pdf_native" in tags)


def test_go_all_discovers_server_and_every_tree_without_manual_or_duplicate_native_tags(tmp_path: Path) -> None:
    build = Path(__file__).resolve().parents[2] / "build.sh"
    command = f"""
source {shlex.quote(str(build))}
setup_pdf_static() {{ echo "pdf-setup"; }}
go() {{ echo "args=$*"; }}
main --test-all
"""
    env = {**os.environ, "CI": "true", "MULTIRAG_GO_BUILD_TAGS": "pdf_native"}
    result = subprocess.run(["bash", "-c", command], env=env, cwd=tmp_path, capture_output=True, text=True, check=True, timeout=5)
    assert result.stdout.count("pdf-setup") == 1
    assert [line for line in result.stdout.splitlines() if line.startswith("args=")] == [
        "args=test -count=1 -tags pdf_native,integration,e2e ./cmd/multirag_server.go ./cmd/multirag_server_test.go ./cmd/server_shutdown_test.go",
        "args=test -count=1 -tags pdf_native,integration,e2e ./internal/... ./tools/... ./tests/...",
    ]


@pytest.mark.parametrize(
    ("flags", "tags", "ci"),
    [
        ("--test-manual", "", "true"),
        ("--test", "manual", "true"),
        ("--test -- -tags manual", "", "true"),
        ("--test-all", "pdf_native manual", ""),
        ("--test-all -- -tags manual", "", ""),
        ("--test-integration -tags=manual", "", ""),
        ("--test-e2e --tags=integration", "", ""),
    ],
)
def test_go_test_tiers_reject_conflicting_tags_and_manual_ci(tmp_path: Path, flags: str, tags: str, ci: str) -> None:
    build = Path(__file__).resolve().parents[2] / "build.sh"
    command = f"""
source {shlex.quote(str(build))}
go() {{ echo "unexpected-go"; }}
main {flags}
"""
    env = {**os.environ, "CI": ci, "MULTIRAG_GO_BUILD_TAGS": tags}
    result = subprocess.run(["bash", "-c", command], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=5)
    assert result.returncode == 2
    assert "unexpected-go" not in result.stdout
    assert "Manual tests are local only" in result.stderr or "MULTIRAG_GO_BUILD_TAGS" in result.stderr


def test_combined_native_tags_prefer_static_archives(tmp_path: Path) -> None:
    build = Path(__file__).resolve().parents[2] / "build.sh"
    for name in ["include/office_oxide_c/office_oxide.h", "lib/liboffice_oxide.a", "lib/liboffice_oxide.so", "lib/libpdfium.a", "lib/libc++.a", "lib/libc++abi.a"]:
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.touch()
    (tmp_path / "lib/liboffice_oxide.a").write_bytes(b"\x000.1.8\x00")
    script = f"""
source {shlex.quote(str(build))}
uname() {{ echo Linux; }}
go() {{ if [ "$2" = GOOS ]; then echo linux; else echo amd64; fi; }}
ld.lld() {{ return 0; }}
MULTIRAG_GO_BUILD_TAGS=office_oxide,pdf_native
OFFICE_OXIDE_PREFIX=$PWD
PDFIUM_STATIC_PREFIX=$PWD
PDF_OXIDE_PREFIX=$PWD
setup_cgo_env
echo "$CGO_LDFLAGS"
"""
    missing = subprocess.run(["bash", "-c", script], cwd=tmp_path, capture_output=True, text=True, timeout=5)
    assert missing.returncode != 0 and "libpdf_oxide.a" in missing.stderr
    (tmp_path / "lib/linux_amd64").mkdir()
    (tmp_path / "lib/linux_amd64/libpdf_oxide.a").touch()
    ready = subprocess.run(["bash", "-c", script], cwd=tmp_path, capture_output=True, text=True, check=True, timeout=5)
    for name in ["liboffice_oxide.a", "libpdfium.a", "linux_amd64/libpdf_oxide.a", "libc++.a", "libc++abi.a", "-fuse-ld=lld"]:
        assert name in ready.stdout
    assert "-loffice_oxide" not in ready.stdout


@pytest.mark.parametrize("version", [b"0.1.2", b"0.1.80", b"unknown", b"0.1.2\x000.1.8"])
def test_office_build_rejects_stale_or_ambiguous_native_version(tmp_path: Path, version: bytes) -> None:
    (tmp_path / "include/office_oxide_c").mkdir(parents=True)
    (tmp_path / "include/office_oxide_c/office_oxide.h").touch()
    (tmp_path / "lib").mkdir()
    archive = tmp_path / "lib/liboffice_oxide.a"
    archive.write_bytes(b"\x00" + version + b"\x00")
    build = Path(__file__).resolve().parents[2] / "build.sh"
    command = f"set -o pipefail\nsource {shlex.quote(str(build))}\nMULTIRAG_GO_BUILD_TAGS=office_oxide\nOFFICE_OXIDE_PREFIX=$PWD\nsetup_cgo_env"
    result = subprocess.run(["bash", "-c", command], cwd=tmp_path, capture_output=True, text=True, timeout=5)
    assert result.returncode != 0 and "0.1.8" in result.stderr and "office_oxide" in result.stderr
    assert archive.read_bytes() == b"\x00" + version + b"\x00"
