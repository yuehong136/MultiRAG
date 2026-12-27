"""Exercise the image entry point and the scoped Git helper without a network."""

import os
import secrets
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(("mirror", "configured"), [("0", False), ("0", True), ("1", False), ("1", True)])
def test_build_secret_is_only_offered_to_the_main_mirror_build(tmp_path: Path, mirror: str, configured: bool) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(ROOT / "Dockerfile.dockerignore", tmp_path / "Dockerfile.dockerignore")
    script = Path(shutil.copy(ROOT / "scripts/build_docker_image.sh", scripts))
    token = secrets.token_hex(16)
    for tool in ["uv", "docker", "git"]:
        shim = tmp_path / tool
        shim.write_text(
            """#!/usr/bin/env bash
printf '%s:%s:%s\\n' "${0##*/}" "${GITEE_TOKEN:+set}" "$*" >> "$TRACE"
if [[ ${0##*/} == git ]];then echo test-version;fi
if [[ $1 == image ]];then echo 1;fi
""",
            encoding="utf-8",
        )
        shim.chmod(0o700)
    trace = tmp_path / "trace"
    env = {**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"], "NEED_MIRROR": mirror, "TRACE": str(trace)}
    env.pop("GITEE_TOKEN", None)
    if configured:
        env["GITEE_TOKEN"] = token
    result = subprocess.run(["bash", str(script), "sample:test"], cwd=tmp_path, env=env, text=True, capture_output=True, check=True)
    records = trace.read_text(encoding="utf-8").splitlines()
    assert len([line for line in records if ":build " in line]) == 2
    assert token not in result.stdout + result.stderr + "\n".join(records)
    for line in records:
        enabled = configured and mirror == "1" and " -f Dockerfile " in line
        assert (":set:" in line) == enabled
        assert ("--secret id=gitee_token,env=GITEE_TOKEN" in line) == enabled
        assert "--build-arg GITEE_TOKEN" not in line


def test_mirror_helper_scoped_to_resource_checkout(tmp_path: Path) -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert dockerfile.count("--mount=type=secret,id=gitee_token") == 1
    assert "ARG GITEE_TOKEN" not in dockerfile and "ENV GITEE_TOKEN" not in dockerfile
    command = dockerfile.split("GIT_TERMINAL_PROMPT=0 git ", 1)[1].split(" /tmp/resource;", 1)[0]
    args = shlex.split(command.replace("\\\n", " "))
    url = "https://gitee.com/infiniflow/resource"
    assert args[-4:] == ["--depth", "1", "--single-branch", url]
    options = args[: args.index("clone")]
    assert options[0:2] == ["-c", "credential.helper="]
    isolated = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CEILING_DIRECTORIES": str(tmp_path.parent)}
    for target in [url, "https://github.com/infiniflow/resource", "https://gitee.com/other/repo"]:
        result = subprocess.run(["git", *options, "config", "--get-urlmatch", "credential.helper", target], cwd=tmp_path, env=isolated, capture_output=True, text=True, check=True)
        if target != url:
            assert not result.stdout.strip()
            continue
        helper = result.stdout.strip()
        assert helper.startswith("!")
        secret = tmp_path / "mount"
        script = helper[1:].replace("/run/secrets/gitee_token", shlex.quote(str(secret)))

        def run(action: str) -> str:
            return subprocess.run(["sh", "-c", script + " " + action], cwd=tmp_path, env=isolated, capture_output=True, text=True, check=True).stdout

        assert run("get") == ""
        value = secrets.token_hex(16)
        secret.write_text(value, encoding="utf-8")
        assert run("get") == f"username=oauth2\npassword={value}\n"
        assert run("store") == run("erase") == ""
