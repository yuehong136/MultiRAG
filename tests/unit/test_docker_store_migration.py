"""Offline contracts for Compose, CI and the two-store upgrade path."""

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migrate_stores", ROOT / "docker/migrate_stores.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("header", [b"REDIS0011", b"VALKEY081"])
def test_checksum_precedes_docker_access(migration: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, header: bytes) -> None:
    def unexpected_docker(*args: str) -> str:
        pytest.fail(f"Docker called before validating archives: {args[0]}")

    monkeypatch.setattr(migration, "docker", unexpected_docker)
    (tmp_path / "postgres.dump").write_bytes(b"PGDMP-test")
    rdb = tmp_path / "valkey.rdb"
    rdb.write_bytes(header)
    (tmp_path / "SHA256.json").write_text(json.dumps(migration.checksums(tmp_path)))
    rdb.write_bytes(header + b"changed")
    with pytest.raises(ValueError, match="checksum"):
        migration.prepare_stores("scratch", tmp_path)
    rdb.write_bytes(b"not-an-rdb")
    with pytest.raises(ValueError, match="RDB"):
        migration.prepare_stores("scratch", tmp_path)
    rdb.unlink()
    rdb.symlink_to(tmp_path / "postgres.dump")
    with pytest.raises(ValueError, match="unsafe archive"):
        migration.prepare_stores("scratch", tmp_path)


@pytest.mark.parametrize("occupied", ["postgres19_data", "valkey9_data"])
def test_prepare_refuses_both_volumes_before_any_create(migration: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, occupied: str) -> None:
    def docker(*args: str) -> str:
        if args[0] == "compose":
            return json.dumps(
                {
                    "services": {"postgres": {}, "redis": {}},
                    "volumes": {key: {"name": f"scratch_{key}"} for key in ("postgres19_data", "valkey9_data")},
                }
            )
        assert args == ("volume", "ls", "-q")
        return f"scratch_{occupied}"

    monkeypatch.setattr(migration, "docker", docker)
    (tmp_path / "postgres.dump").write_bytes(b"PGDMP-test")
    (tmp_path / "valkey.rdb").write_bytes(b"REDIS0011")
    (tmp_path / "SHA256.json").write_text(json.dumps(migration.checksums(tmp_path)))
    with pytest.raises(ValueError, match=f"fresh target volume: scratch_{occupied}"):
        migration.prepare_stores("scratch", tmp_path)


@pytest.mark.parametrize("unsupported", ["cluster-enabled", "appendonly", "replica", "replicated-primary"])
def test_export_requires_standalone_rdb_before_snapshot(migration: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unsupported: str) -> None:
    def docker(*args: str) -> str:
        if args[0] == "ps":
            return "source-valkey"
        assert args[:2] == ("exec", "source-valkey")
        if args[-1] == "ROLE":
            return "slave\nhost\n6379" if unsupported == "replica" else "master\n0\nhost\n6379\n0"
        assert args[-3:-1] == ("CONFIG", "GET")
        key = args[-1]
        val = "yes" if unsupported == key else {"dir": "/data", "dbfilename": "dump.rdb"}.get(key, "no")
        return f"{key}\n{val}"

    monkeypatch.setattr(migration, "docker", docker)
    with pytest.raises(ValueError, match="Valkey"):
        migration.export_stores("scratch", tmp_path / "output", None)
    assert not (tmp_path / "output").exists()


def test_ci_and_compose_share_images_and_postgres_19_layout(migration: ModuleType) -> None:
    base = yaml.safe_load(migration.COMPOSE.read_text())
    services = base["services"]
    assert f"{migration.PG_VOLUME}:/var/lib/postgresql" in services["postgres"]["volumes"]
    assert f"{migration.KV_VOLUME}:/data" in services["redis"]["volumes"]
    assert services["redis"]["command"][0] == "valkey-server"
    for filename in ("ci.yml", "python-integration.yml"):
        jobs = yaml.safe_load((ROOT / ".github/workflows" / filename).read_text())["jobs"]
        stores = [job["services"] for job in jobs.values() if "postgres" in job.get("services", {})]
        assert stores
        for pair in stores:
            assert pair["postgres"]["image"] == services["postgres"]["image"] == "postgres:19.0-alpine"
            assert pair["redis"]["image"] == services["redis"]["image"] == "valkey/valkey:9.2.2"
            assert "pg_isready -h 127.0.0.1" in pair["postgres"]["options"]
            assert "valkey-cli ping" in pair["redis"]["options"]
            if filename == "ci.yml":
                assert "--tmpfs /var/lib/postgresql:" in pair["postgres"]["options"]
