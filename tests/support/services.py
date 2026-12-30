"""Owned, lazy test services with authenticated readiness and reversible config.

Only containers created here are stopped. Existing instances are probed read-only.
No application modules are imported until service endpoints have been resolved.
"""

import copy
import os
import re
import secrets
import time
from contextlib import ExitStack
from typing import Any

from tests.support.integration_suites import ROOT

ACTIVE_MANAGER: "ServiceManager | None" = None


class ServiceError(RuntimeError):
    """Credential-free readiness/provisioning failure safe for saved reports."""


def service_images() -> dict[str, str]:
    from ruamel.yaml import YAML

    with (ROOT / "docker/docker-compose-base.yml").open(encoding="utf-8") as stream:
        services = YAML(typ="safe").load(stream)["services"]
    return {
        name: re.sub(r"\$\{(\w+):-([^}]+)\}", lambda match: os.environ.get(match[1]) or match[2], str(services[key]["image"]))
        for name, key in {"postgresql": "postgres", "redis": "redis", "minio": "minio", "milvus": "milvus-standalone", "infinity": "infinity", "serenedb": "serenedb", "elasticsearch": "es01"}.items()
    }


def split_address(value: str, default_port: int) -> tuple[str, int]:
    from urllib.parse import urlsplit

    parsed = urlsplit(value if "://" in value else f"//{value}")
    return parsed.hostname or "127.0.0.1", parsed.port or default_port


def container_host(container: Any) -> str:
    # Testcontainers reports "localhost" for a local daemon. Windows resolves it
    # to ::1 first, which Docker Desktop's published ports may silently drop:
    # clients without a connect timeout (Thrift) then wait out the TCP timeout.
    host = str(container.get_container_host_ip())
    return "127.0.0.1" if host == "localhost" else host


def probe(service: str, configs: dict[str, Any]) -> str | None:
    """Check protocol/authentication, not just an open TCP port. Do not write data."""
    if service == "elasticsearch":
        from elasticsearch import Elasticsearch

        # Never choose the application's ES listener implicitly. This suite
        # needs a disposable endpoint or a container owned by this manager.
        url = os.environ.get("METADATA_TEST_ES_URL")
        if not url:
            raise ValueError("Missing disposable metadata ES listener")
        with Elasticsearch(url, request_timeout=3) as client:
            version = str(client.info()["version"]["number"])
            if not version.startswith("8."):
                raise ValueError("Metadata integration requires Elasticsearch 8")
            return version
    if service == "opensearch":
        from opensearchpy import OpenSearch

        url = os.environ.get("METADATA_TEST_OS_URL")
        if not url:
            raise ValueError("Missing disposable metadata OS listener")
        with OpenSearch(url, timeout=3) as client:
            version = str(client.info()["version"]["number"])
            if not version.startswith("2."):
                raise ValueError("Metadata integration requires OpenSearch 2")
            return version
    if service == "serenedb":
        # Do not consult the application DSN or metadata database. Require
        # an explicitly disposable listener and its native JSON function.
        import psycopg

        dsn = os.environ.get("SERENEDB_TEST_DSN")
        if not dsn:
            raise ValueError("Missing dedicated SereneDB test service")
        with psycopg.connect(dsn, connect_timeout=3, autocommit=True, prepare_threshold=None) as connection:
            row = connection.execute("""SELECT json_extract_string(CAST('{"service":"serenedb"}' AS JSON), 'service')""").fetchone()
            if row != ("serenedb",):
                raise ValueError("SereneDB JSON probe failed")
        return None
    conf = configs.get(service)
    if not conf:
        raise ValueError(f"Missing configuration section: {service}")
    if service == "postgresql":
        import sqlalchemy as sa

        url = sa.URL.create("postgresql+psycopg", username=conf["user"], password=str(conf["password"]), host=conf["host"], port=int(conf["port"]), database=conf["dbname"])
        engine = sa.create_engine(url, connect_args={"connect_timeout": 3})
        try:
            with engine.connect() as connection:
                assert connection.scalar(sa.text("SELECT 1")) == 1
                return str(connection.scalar(sa.text("SHOW server_version")))
        finally:
            engine.dispose()
    elif service == "redis":
        import redis

        host, port = split_address(conf["host"], 6379)
        with redis.Redis(
            host=host, port=port, db=int(conf.get("db", 1)), username=conf.get("username") or None, password=conf.get("password") or None, socket_connect_timeout=3, socket_timeout=3
        ) as client:
            assert client.ping()
    elif service == "minio":
        import urllib3
        from minio import Minio

        http = urllib3.PoolManager(timeout=urllib3.Timeout(connect=3, read=3), retries=False)
        try:
            client = Minio(conf["host"], access_key=conf["user"], secret_key=str(conf["password"]), secure=str(conf.get("secure", False)).lower() in {"true", "1"}, http_client=http)
            client.list_buckets()
        finally:
            http.clear()
    elif service == "milvus":
        from pymilvus import MilvusClient

        client = MilvusClient(uri=conf["hosts"], user=conf.get("username", ""), password=conf.get("password", ""), db_name=conf.get("db_name") or "default", token=conf.get("token", ""), timeout=3)
        try:
            return str(client.get_server_version(timeout=3))
        finally:
            client.close()
    elif service == "infinity":
        infinity_handshake(*split_address(os.environ.get("INFINITY_TEST_URI", conf["uri"]), 23817))
    else:
        raise ValueError(f"Unknown test service: {service}")
    return None


# Importing the SDK (pandas/polars) alone took 4-17 s on a Windows host, so it
# gets its own bound; only the network handshake keeps the short readiness one.
INFINITY_IMPORT_SECONDS = 120
INFINITY_HANDSHAKE_SECONDS = 5


def infinity_handshake(host: str, port: int) -> None:
    """Run the actual version handshake and read in a bounded subprocess.

    The SDK has no connect/read timeout. An open TCP port is insufficient.
    """
    import subprocess
    import sys
    import threading

    script = "import infinity,sys; from infinity.common import NetworkAddress; print('imported', flush=True); c=infinity.connect(NetworkAddress(sys.argv[1],int(sys.argv[2]))); r=c.list_databases(); assert r.error_code == 0; c.disconnect()"
    expired = threading.Event()
    with subprocess.Popen([sys.executable, "-c", script, host, str(port)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as child:
        assert child.stdout is not None

        def expire() -> None:
            expired.set()
            child.kill()

        watchdog = threading.Timer(INFINITY_IMPORT_SECONDS, expire)
        watchdog.start()
        try:
            imported = child.stdout.readline().strip() == "imported"
            watchdog.cancel()
            returncode = child.wait(timeout=INFINITY_HANDSHAKE_SECONDS)
        finally:
            watchdog.cancel()
            child.kill()
    if expired.is_set():
        raise TimeoutError("Infinity SDK import exceeded its bound")
    if not imported:
        # Status 1 is a Python exception; any other status means the child itself failed to run.
        raise ImportError("Infinity SDK import failed") if returncode == 1 else ChildProcessError(f"Probe process exited with {returncode:#x}")
    if returncode:
        raise ConnectionError("Infinity protocol handshake failed")


class ServiceManager:
    def __init__(self, configs: dict[str, Any], *, allow_containers: bool = True) -> None:
        self.configs = configs
        self.allow_containers = allow_containers and os.environ.get("INTEGRATION_NO_TESTCONTAINERS", "").lower() not in {"1", "true", "yes"}
        self.stack = ExitStack()
        self.ready: dict[str, dict[str, Any]] = {}

    def __enter__(self) -> "ServiceManager":
        return self

    def __exit__(self, *args: Any) -> None:
        self.stack.close()

    def ensure(self, service: str) -> None:
        if service in self.ready:
            return
        started = time.monotonic()
        source = "existing"
        try:
            version = probe(service, self.configs)
        except Exception as exc:
            if (
                not self.allow_containers
                or service == "milvus"
                or (service == "infinity" and os.environ.get("INFINITY_TEST_URI"))
                or (service == "serenedb" and os.environ.get("SERENEDB_TEST_DSN"))
                or (service == "elasticsearch" and os.environ.get("METADATA_TEST_ES_URL"))
                or (service == "opensearch" and os.environ.get("METADATA_TEST_OS_URL"))
            ):
                # Never include exception text: drivers often include credentials.
                raise ServiceError(f"Test service {service} is not ready ({type(exc).__name__}); provision it or enable Testcontainers") from None
            try:
                self._start(service)
            except Exception as error:
                raise ServiceError(f"Could not provision test service {service} ({type(error).__name__})") from None
            source = "testcontainers"
            deadline = time.monotonic() + 60
            while True:
                try:
                    version = probe(service, self.configs)
                    break
                except Exception as error:
                    if time.monotonic() >= deadline:
                        raise ServiceError(f"Test container {service} is not ready ({type(error).__name__})") from None
                    time.sleep(0.25)
        if service == "serenedb":
            self._set_endpoint("SERENEDB_DSN", os.environ["SERENEDB_TEST_DSN"])
        if service == "infinity":
            # SDK fixtures use the environment, while application clients and
            # subprocess overlays read CONFIGS. Publish only the ready endpoint.
            uri = os.environ.get("INFINITY_TEST_URI", self.configs[service]["uri"])
            if "INFINITY_TEST_URI" not in os.environ:
                self.stack.callback(os.environ.pop, "INFINITY_TEST_URI", None)
                os.environ["INFINITY_TEST_URI"] = uri
            if self.configs[service]["uri"] != uri:
                self.stack.callback(self._restore, service, copy.deepcopy(self.configs[service]))
                self.configs[service] = dict(self.configs[service], uri=uri)
        self.ready[service] = {"source": source, "version": version, "seconds": round(time.monotonic() - started, 4)}

    def _set_endpoint(self, name: str, value: str) -> None:
        if name in os.environ:
            self.stack.callback(os.environ.__setitem__, name, os.environ[name])
        else:
            self.stack.callback(os.environ.pop, name, None)
        os.environ[name] = value

    def _start(self, service: str) -> None:
        images = service_images()
        saved = copy.deepcopy(self.configs.get(service))
        conf = dict(saved or {})
        container: Any
        if service == "postgresql":
            from testcontainers.postgres import PostgresContainer

            container = PostgresContainer(images[service], username="test", password="test", dbname="postgres", driver="psycopg")
            conf.update(name="postgresql", user="test", password="test", dbname="postgres")
            port = 5432
        elif service == "redis":
            from testcontainers.redis import RedisContainer

            container = RedisContainer(images[service])
            conf.update(username="", password="", db=1)
            port = 6379
        elif service == "minio":
            from testcontainers.minio import MinioContainer

            container = MinioContainer(images[service], access_key="minioadmin", secret_key="test-password")
            conf.update(user="minioadmin", password="test-password", secure=False)
            port = 9000
        elif service == "infinity":
            from testcontainers.core.container import DockerContainer

            container = DockerContainer(images[service]).with_exposed_ports(23817)
            port = 23817
        elif service == "serenedb":
            from testcontainers.core.container import DockerContainer

            password = secrets.token_hex(24)
            port = 7890
            # Docker SDK accepts an IP/port tuple for local-only publishing.
            binding: Any = ("127.0.0.1", None)
            container = DockerContainer(images[service]).with_env("POSTGRES_PASSWORD", password).with_bind_ports(port, binding)
        elif service == "opensearch":
            from testcontainers.core.container import DockerContainer

            container = (
                DockerContainer("opensearchproject/opensearch:2.19.6")
                .with_exposed_ports(9200)
                .with_env("discovery.type", "single-node")
                .with_env("DISABLE_SECURITY_PLUGIN", "true")
                .with_env("DISABLE_INSTALL_DEMO_CONFIG", "true")
                .with_env("OPENSEARCH_JAVA_OPTS", "-Xms512m -Xmx512m")
            )
            port = 9200
        elif service == "elasticsearch":
            from testcontainers.core.container import DockerContainer

            container = (
                DockerContainer(images[service])
                .with_exposed_ports(9200)
                .with_env("discovery.type", "single-node")
                .with_env("xpack.security.enabled", "false")
                .with_env("ES_JAVA_OPTS", "-Xms512m -Xmx512m")
            )
            port = 9200
        else:
            raise ValueError(f"No container adapter for {service}")
        # Register before start: an image/pull/readiness failure can leave a
        # partially created container. Testcontainers stop() handles this case.
        self.stack.callback(container.stop)
        container.start()
        host, mapped_port = container_host(container), int(container.get_exposed_port(port))
        if service == "serenedb":
            self._set_endpoint("SERENEDB_TEST_DSN", f"postgresql://postgres:{password}@{host}:{mapped_port}/postgres?sslmode=disable")
            return
        if service in {"elasticsearch", "opensearch"}:
            key = "METADATA_TEST_ES_URL" if service == "elasticsearch" else "METADATA_TEST_OS_URL"
            self.stack.callback(os.environ.pop, key, None)
            os.environ[key] = f"http://{host}:{mapped_port}"
            return
        if service == "postgresql":
            conf.update(host=host, port=mapped_port)
        elif service == "infinity":
            conf["uri"] = f"{host}:{mapped_port}"
        else:
            conf["host"] = f"{host}:{mapped_port}"
        self.stack.callback(self._restore, service, saved)
        self.configs[service] = conf

    def _restore(self, service: str, saved: dict[str, Any] | None) -> None:
        if saved is None:
            self.configs.pop(service, None)
        else:
            self.configs[service] = saved
