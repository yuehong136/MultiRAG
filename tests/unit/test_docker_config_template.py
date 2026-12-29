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
            "EXPOSE_CLICKHOUSE_HTTP_PORT": "28123",
            "EXPOSE_CLICKHOUSE_TCP_PORT": "19900",
            "OTEL_ENABLED": "true",
            "OBSERVABILITY_ENABLED": "true",
        },
    )
    config = AppConfig.model_validate(rendered)
    assert config.clickhouse.enabled
    assert (config.clickhouse.host, config.clickhouse.port, config.clickhouse.http_port) == ("clickhouse", 9000, 8123)
    assert config.clickhouse.password.get_secret_value() == password and password not in repr(config.clickhouse)
    assert rendered["otel"]["enabled"] and rendered["otel"]["port"] == 4318
    assert config.observability.enabled and config.observability.grpc_target() == ("jaeger", 4317, False)


def test_compose_only_evicts_expiring_keys() -> None:
    compose = yaml.safe_load((ROOT_DIR / "docker/docker-compose-base.yml").read_text(encoding="utf-8"))
    command = compose["services"]["redis"]["command"]
    assert command.count("--maxmemory-policy") == 1
    assert command[command.index("--maxmemory-policy") + 1] == "volatile-lru"


@pytest.mark.parametrize(("scheme", "site"), [("python", "python"), ("go", "golang"), ("hybrid", "hybrid")])
def test_nginx_uses_shipped_config_and_selected_site(tmp_path: Path, scheme: str, site: str) -> None:
    source = ENTRYPOINT_PATH.read_text(encoding="utf-8")
    start = source.index("start_nginx() {")
    function = source[start : source.index("\n}", start) + 2]
    config_dir = tmp_path / "conf.d"
    config_dir.mkdir()
    for variant in ("python", "golang", "hybrid"):
        name = f"multirag.conf.{variant}"
        (config_dir / name).write_bytes((ROOT_DIR / "docker/nginx" / name).read_bytes())
    # Use the real bash selection and copy logic, while keeping both paths
    # and the nginx invocation local to the test.
    function = function.replace("/etc/nginx/conf.d", "${TEST_CONF_DIR}").replace("/usr/sbin/nginx", "record_nginx")
    script = 'set -eu\nrecord_nginx() { printf "%s\\n" "$@" > args; }\n' + function + "\nstart_nginx\n"
    subprocess.run(["bash", "-c", script], cwd=tmp_path, env=dict(os.environ, API_PROXY_SCHEME=scheme, TEST_CONF_DIR=str(config_dir)), check=True)
    assert (config_dir / "multirag.conf").read_bytes() == (config_dir / f"multirag.conf.{site}").read_bytes()
    assert (tmp_path / "args").read_text().splitlines() == ["-c", "/etc/nginx/nginx.conf"]
    dockerfile = (ROOT_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY docker/nginx/nginx.conf /etc/nginx/nginx.conf" in dockerfile
