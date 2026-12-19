"""Migrate one MultiRAG database and a standalone Valkey RDB into fresh Compose volumes."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

COMPOSE = Path(__file__).resolve().with_name("docker-compose-base.yml")
PG_VOLUME = "postgres19_data"
KV_VOLUME = "valkey9_data"
ARCHIVES = ("postgres.dump", "valkey.rdb")


def docker(*args: str) -> str:
    return subprocess.check_output(["docker", *args], text=True).strip()


def source_container(project: str, service: str) -> str:
    ids = docker("ps", "-q", "--filter", f"label=com.docker.compose.project={project}", "--filter", f"label=com.docker.compose.service={service}").splitlines()
    if len(ids) != 1:
        raise ValueError(f"Expected one running {service} in project {project}")
    return ids[0]


def checksums(directory: Path) -> dict[str, str]:
    result = {}
    for name in ARCHIVES:
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Missing or unsafe archive: {name}")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            header = stream.read(9)
            if name == "postgres.dump" and not header.startswith(b"PGDMP"):
                raise ValueError("Expected a custom-format pg_dump")
            if name == "valkey.rdb" and header not in (b"REDIS0011", b"VALKEY081"):
                raise ValueError("Expected a Valkey 8 or 9.2 RDB")
            digest.update(header)
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        result[name] = digest.hexdigest()
    return result


def export_stores(project: str, directory: Path, postgres_dump: Path | None) -> None:
    kv = source_container(project, "redis")
    cli = ["exec", kv, "sh", "-ec", 'if [ -n "$REDIS_PASSWORD" ]; then export REDISCLI_AUTH="$REDIS_PASSWORD"; fi; exec valkey-cli --raw "$@"', "valkey-cli"]
    for option, value in (("cluster-enabled", "no"), ("appendonly", "no"), ("dir", "/data"), ("dbfilename", "dump.rdb")):
        if docker(*cli, "CONFIG", "GET", option).splitlines() != [option, value]:
            raise ValueError(f"Check Valkey credentials and RDB configuration ({option})")
    role = docker(*cli, "ROLE").splitlines()
    if len(role) != 2 or role[0] != "master":
        raise ValueError("Expected a standalone Valkey primary without replicas")
    directory.mkdir(mode=0o700)
    with (directory / ARCHIVES[0]).open("xb") as archive:
        if postgres_dump is None:
            pg = source_container(project, "postgres")
            command = 'exec pg_dump -Fc -w -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
            subprocess.run(["docker", "exec", pg, "sh", "-ec", command], stdout=archive, check=True)
        else:
            with postgres_dump.open("rb") as source:
                shutil.copyfileobj(source, archive)
    if docker(*cli, "SAVE") != "OK":
        raise RuntimeError("Valkey snapshot failed")
    docker("cp", f"{kv}:/data/dump.rdb", str(directory / ARCHIVES[1]))
    (directory / ARCHIVES[1]).chmod(0o600)
    (directory / "SHA256.json").write_text(json.dumps(checksums(directory), indent=2) + "\n")
    print(f"Exported PostgreSQL and Valkey to {directory}")


def restore_postgres(image: str, volume: str, config: dict[str, str], archive: Path) -> None:
    env = os.environ.copy()
    options = []
    for key in ("POSTGRES_USER", "POSTGRES_DB", "POSTGRES_PASSWORD", "TZ"):
        if config.get(key):
            env[key] = config[key]
            options.extend(["--env", key])
    # No published ports, application connections or init.sql. The dump creates usr_ai.
    container = subprocess.check_output(["docker", "run", "--pull=never", "-d", "--network", "none", "-v", f"{volume}:/var/lib/postgresql", *options, image], env=env, text=True).strip()
    try:
        auth = ["-w", "-U", config["POSTGRES_USER"], "-d", config["POSTGRES_DB"]]
        for _ in range(120):
            # initdb's temporary server accepts Unix sockets only.
            if subprocess.run(["docker", "exec", container, "pg_isready", "-q", "-h", "127.0.0.1", *auth[1:]]).returncode == 0:
                break
            if docker("inspect", "-f", "{{.State.Running}}", container) != "true":
                raise RuntimeError("PostgreSQL initialization failed")
            time.sleep(0.5)
        else:
            raise TimeoutError("PostgreSQL startup timed out")
        with archive.open("rb") as source:
            subprocess.run(["docker", "exec", "-i", container, "pg_restore", *auth, "--single-transaction", "--exit-on-error", "--no-owner", "--no-acl"], stdin=source, check=True)
        query = "SELECT current_setting('server_version_num')::int / 10000, version_num FROM usr_ai.alembic_version"
        result = docker("exec", container, "psql", *auth, "-XAt", "-v", "ON_ERROR_STOP=1", "-c", query)
        if not result.startswith("19|"):
            raise ValueError("Expected PostgreSQL 19 with a versioned MultiRAG schema")
        docker("exec", container, "psql", *auth, "-X", "-v", "ON_ERROR_STOP=1", "-c", "ANALYZE")
        print(f"Restored PostgreSQL major and Alembic revision: {result}")
        docker("stop", "--time", "60", container)
        if docker("inspect", "-f", "{{.State.ExitCode}}", container) != "0":
            raise RuntimeError("PostgreSQL did not shut down cleanly")
    finally:
        docker("rm", "-fv", container)


def prepare_stores(project: str, directory: Path) -> None:
    if checksums(directory) != json.loads((directory / "SHA256.json").read_text()):
        raise ValueError("Archive checksum mismatch")
    config = json.loads(docker("compose", "-p", project, "-f", str(COMPOSE), "config", "--format", "json"))
    pg, kv = (config["services"][key] for key in ("postgres", "redis"))
    volumes = {key: f"{project}_{key}" for key in (PG_VOLUME, KV_VOLUME)}
    existing = set(docker("volume", "ls", "-q").splitlines())
    for key, name in volumes.items():
        if name != config["volumes"][key]["name"] or name in existing:
            raise ValueError(f"Expected a fresh target volume: {name}")
    for image in (pg["image"], kv["image"]):
        docker("image", "inspect", "--format", "{{.Id}}", image)
    # Mark ownership to avoid touching another operator's volume on a concurrent create.
    marker = f"multirag.restore={uuid4().hex}"
    created = []
    try:
        for key, name in volumes.items():
            docker("volume", "create", "--label", marker, "--label", f"com.docker.compose.project={project}", "--label", f"com.docker.compose.volume={key}", name)
            if name not in docker("volume", "ls", "-q", "--filter", f"label={marker}").splitlines():
                raise RuntimeError(f"Target volume already exists: {name}")
            created.append(name)
        cmd = "cat > /data/dump.rdb; valkey-check-rdb /data/dump.rdb; chown valkey:valkey /data/dump.rdb; chmod 600 /data/dump.rdb"
        with (directory / ARCHIVES[1]).open("rb") as source:
            subprocess.run(
                ["docker", "run", "--pull=never", "--rm", "-i", "--network", "none", "-v", f"{volumes[KV_VOLUME]}:/data", "--entrypoint", "sh", kv["image"], "-ec", cmd],
                stdin=source,
                stdout=subprocess.DEVNULL,
                check=True,
            )
        restore_postgres(pg["image"], volumes[PG_VOLUME], pg["environment"], directory / ARCHIVES[0])
    except BaseException:
        for name in created:
            if name in docker("volume", "ls", "-q", "--filter", f"label={marker}").splitlines():
                subprocess.run(["docker", "volume", "rm", name], check=True)
        raise
    print(f"Prepared {', '.join(created)}. No application services were switched.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project")
    parser.add_argument("action", choices=["export-stores", "prepare-stores"])
    parser.add_argument("directory", type=Path)
    parser.add_argument("--postgres-dump", type=Path, help="Supply an external custom-format PostgreSQL backup during export")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", args.project):
        parser.error("Expected an explicit Docker Compose project name")
    os.umask(0o077)
    if args.action == "export-stores":
        export_stores(args.project, args.directory, args.postgres_dump)
    elif args.postgres_dump:
        parser.error("--postgres-dump is only valid for export-stores")
    else:
        prepare_stores(args.project, args.directory)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(f"Migration failed: {error}")
