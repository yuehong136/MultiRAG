import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from common.app_config import AppConfig

ROOT_DIR = Path(__file__).resolve().parents[2]
TEMPLATE_PATH = ROOT_DIR / "docker" / "service_conf.yaml.template"
ENTRYPOINT_PATH = ROOT_DIR / "docker" / "entrypoint.sh"
TEMPLATE_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):-")


def _render_config(tmp_path: Path, overrides: dict[str, str] | None = None) -> dict[str, Any]:
    environment = os.environ.copy()
    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    for variable_name in TEMPLATE_ENV_PATTERN.findall(template):
        environment.pop(variable_name, None)

    config_dir = tmp_path / "configs"
    environment.update(
        MULTIRAG_CONF_DIR=str(config_dir),
        MULTIRAG_TEMPLATE_DIR=str(TEMPLATE_PATH.parent),
        MULTIRAG_RENDER_CONFIG_ONLY="1",
        PYTHON_BIN=sys.executable,
        SKIP_CONFIG_GENERATE="0",
    )
    environment.update(overrides or {})

    subprocess.run(
        ["bash", str(ENTRYPOINT_PATH)],
        cwd=ROOT_DIR,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )

    rendered = yaml.safe_load((config_dir / "service_conf.yaml").read_text(encoding="utf-8"))
    assert isinstance(rendered, dict)
    return rendered


def test_default_docker_template_renders_valid_app_config(tmp_path: Path) -> None:
    rendered = _render_config(tmp_path)
    config = AppConfig.model_validate(rendered)

    assert config.gcs.bucket == "bridgtl-edm-d-bucket-multirag"
    assert config.smtp.mail_server == ""
    assert config.smtp.mail_username == ""
    assert config.smtp.mail_password == ""
    assert config.smtp.mail_default_sender == ["MultiRAG", ""]
    assert not config.clickhouse.enabled and config.clickhouse.password.get_secret_value() == ""
    assert rendered["ingestor"] == {"mq_type": "nats", "compiler_pool_size": 0}
    assert rendered["task_executor"]["message_queue_type"] == config.task_executor.message_queue_type == "redis"
    assert not rendered["otel"]["enabled"] and not config.observability.enabled


def test_docker_template_yaml_escapes_environment_values(tmp_path: Path) -> None:
    postgres_password = "pa'ss\\word $HOME $(printf injected)"
    smtp_password = 'mail"\\secret: #literal $(printf injected)'
    dcs_access_key = "key: #literal"
    rendered = _render_config(
        tmp_path,
        {
            "DCS_ACCESS_KEY": dcs_access_key,
            "POSTGRES_PASSWORD": postgres_password,
            "POSTGRES_PORT": "6543",
            "SMTP_PASSWORD": smtp_password,
        },
    )
    config = AppConfig.model_validate(rendered)

    assert config.postgresql.password == postgres_password
    assert config.postgresql.port == 6543
    assert config.smtp.mail_password == smtp_password
    assert rendered["dcs_server"]["semantic_server"]["access_key"] == dcs_access_key


def test_optional_service_profiles_use_internal_ports_and_distinct_protocols(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_INSECURE", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_INSECURE", raising=False)
    password = "a'1\\2$raw"
    rendered = _render_config(
        tmp_path,
        {
            "CLICKHOUSE_ENABLED": "true",
            "CLICKHOUSE_PASSWORD": password,
            "SERENEDB_PASSWORD": password,
            "EXPOSE_CLICKHOUSE_HTTP_PORT": "28123",
            "EXPOSE_CLICKHOUSE_TCP_PORT": "19900",
            "OTEL_ENABLED": "true",
            "OBSERVABILITY_ENABLED": "true",
        },
    )
    config = AppConfig.model_validate(rendered)
    assert config.clickhouse.enabled
    assert (config.serenedb.host, config.serenedb.port, config.serenedb.password) == ("serenedb", 7890, password)
    assert config.serenedb.db_name == "postgres" and config.serenedb.user == "postgres"
    assert (config.clickhouse.host, config.clickhouse.port, config.clickhouse.http_port) == ("clickhouse", 9000, 8123)
    assert config.clickhouse.password.get_secret_value() == password and password not in repr(config.clickhouse)
    assert rendered["otel"]["enabled"] and rendered["otel"]["port"] == 4318
    assert config.observability.enabled and config.observability.grpc_target() == ("jaeger", 4317, False)


def test_compose_only_evicts_expiring_keys() -> None:
    compose = yaml.safe_load((ROOT_DIR / "docker/docker-compose-base.yml").read_text(encoding="utf-8"))
    command = compose["services"]["redis"]["command"]
    assert command.count("--maxmemory-policy") == 1
    assert command[command.index("--maxmemory-policy") + 1] == "volatile-lru"


def _run_nginx_entrypoint(tmp_path: Path, scheme: str, failure: str = "") -> subprocess.CompletedProcess[str]:
    source = ENTRYPOINT_PATH.read_text(encoding="utf-8")
    start = source.index("start_nginx() {")
    function = source[start : source.index("\n}", start) + 2]
    launch = source.index('if [[ "${ENABLE_WEBSERVER}"')
    branch = source[launch : source.index("\nfi", launch) + 3]
    config_dir = tmp_path / "conf.d"
    config_dir.mkdir()
    for variant in ("python", "golang", "hybrid"):
        name = f"multirag.conf.{variant}"
        if variant == "hybrid" and failure == "missing":
            continue
        (config_dir / name).write_bytes((ROOT_DIR / "docker/nginx" / name).read_bytes())
    (config_dir / "multirag.conf").write_text("stale site", encoding="utf-8")
    function = function.replace("/etc/nginx/conf.d", "${TEST_CONF_DIR}").replace("/usr/sbin/nginx", "record_nginx")
    # Exercise the real startup guard even when the entrypoint's optional strict mode is off.
    script = (
        """
record_nginx() {
    printf '%s\\n' "$@" > args
    test "$FAILURE" != "nginx"
}
if [[ "$FAILURE" == "copy" ]]; then cp() { return 1; }; fi
"""
        + function
        + "\n"
        + branch
        + "\necho started > launched\n"
    )
    env = dict(os.environ, API_PROXY_SCHEME=scheme, TEST_CONF_DIR=str(config_dir), FAILURE=failure, ENABLE_WEBSERVER="1")
    return subprocess.run(["bash", "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True)


@pytest.mark.parametrize(("scheme", "site"), [("python", "python"), ("go", "golang"), ("hybrid", "hybrid")])
def test_nginx_uses_shipped_config_and_selected_site(tmp_path: Path, scheme: str, site: str) -> None:
    result = _run_nginx_entrypoint(tmp_path, scheme)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "launched").is_file()
    config_dir = tmp_path / "conf.d"
    assert (config_dir / "multirag.conf").read_bytes() == (config_dir / f"multirag.conf.{site}").read_bytes()
    assert (tmp_path / "args").read_text().splitlines() == ["-c", "/etc/nginx/nginx.conf"]
    dockerfile = (ROOT_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY docker/nginx/nginx.conf /etc/nginx/nginx.conf" in dockerfile


@pytest.mark.parametrize("failure", ["missing", "copy", "nginx"])
def test_nginx_startup_failure_aborts_before_other_services(tmp_path: Path, failure: str) -> None:
    result = _run_nginx_entrypoint(tmp_path, "hybrid", failure)
    assert result.returncode == 1
    assert not (tmp_path / "launched").exists()
    assert (tmp_path / "args").exists() == (failure == "nginx")
    if failure != "nginx":
        assert (tmp_path / "conf.d/multirag.conf").read_text(encoding="utf-8") == "stale site"
