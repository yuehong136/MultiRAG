"""Read frozen RAGFlow Git objects and the MultiRAG porting ledgers. No fetch or checkout."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

Record = dict[str, Any]
HASH = re.compile(r"(?<![\da-f])[\da-f]{7,40}(?![\da-f])", re.I)
REPAIR = re.compile(r"\b(?:revert|re-?land|restore|fix|fixes|correct|regression|rollback|reapply)\b|修复|回退|恢复", re.I)
PIN = ".github/consumer-web.json"
PORTING_MAP = "docs/enterprise-identity-mcp/RAGFLOW_PORTING_MAP.md"


def git(repo: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "--no-optional-locks", "-C", str(repo), *args])


def commit(repo: Path, ref: str) -> str:
    return git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()


def read_object(path: Path) -> Record:
    obj = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(obj, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return obj


def versions(backend: Path, web: Path) -> Record:
    def snapshot(repo: Path) -> Record:
        if Path(git(repo, "rev-parse", "--show-toplevel").decode().strip()).resolve() != repo.resolve():
            raise ValueError(f"{repo} must be the repository root")
        return {"head": commit(repo, "HEAD"), "dirty": bool(git(repo, "status", "--porcelain", "-z"))}

    result = {"backend": snapshot(backend), "web": snapshot(web) if web.is_dir() else None}
    result["consumerPin"] = read_object(backend / PIN)["ref"] if (backend / PIN).exists() else None
    return result


def history(backend: Path, shas: list[str]) -> dict[str, list[Record]]:
    """Build an in-memory prefix index. Only return lines matching an actual SHA prefix."""
    keys: dict[str, list[str]] = defaultdict(list)
    for sha in shas:
        keys[sha[:7]].append(sha)
    hits: dict[str, list[Record]] = {sha: [] for sha in shas}
    files = sorted((backend / "docs/ragflow-porting").rglob("*.md"))
    files.append(backend / ".claude/skills/port-ragflow-commit/references/cases.md")
    for path in files:
        if not path.is_file():
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            seen: set[str] = set()
            for match in HASH.finditer(line):
                key = match[0].lower()
                for sha in keys.get(key[:7], ()):
                    if sha.startswith(key) and sha not in seen:
                        excerpt = line[max(0, match.start() - 70) : match.end() + 130]
                        hits[sha].append({"file": path.relative_to(backend).as_posix(), "line": number, "excerpt": excerpt})
                        seen.add(sha)
    return hits


def changed_paths(repo: Path, parent: str, sha: str) -> list[list[str]]:
    data = git(repo, "diff", "--no-ext-diff", "--no-textconv", "--name-status", "-z", "-M", parent, sha, "--")
    tokens = iter(data.decode().split("\0")[:-1])
    return [[status, next(tokens), next(tokens)] if status.startswith("R") else [status, next(tokens)] for status in tokens]


def mapping_hints(backend: Path, items: list[Record]) -> dict[str, list[int]]:
    """Locate stable mapping rows by changed file or directory, including both sides of renames."""
    path = backend / PORTING_MAP
    if not path.is_file():
        return {}
    by_path: dict[str, set[int]] = defaultdict(set)
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.startswith("|"):
            continue
        for token in re.findall(r"`([^`]+)`", line):
            # The map groups paths such as internal/{handler,service}/agent.go.
            group = re.fullmatch(r"([^{}]*)\{([^{}]+)\}([^{}]*)", token)
            if group:
                for part in group[2].split(","):
                    by_path[group[1] + part + group[3]].add(number)
            else:
                by_path[token].add(number)
    hints: dict[str, list[int]] = {}
    for item in items:
        hits: set[int] = set()
        for _, *names in item["paths"]:
            for name in names:
                hits.update(by_path.get(name, ()))
                for parent in Path(name).parents:
                    hits.update(by_path.get(f"{parent}/", ()))
        if hits:
            hints[item["sha"]] = sorted(hits)
    return hints


def stacks(paths: set[str]) -> list[str]:
    found: set[str] = set()
    for name in paths:
        if name.startswith(("web/", "sdk/", "mcp/")):
            found.add(name.partition("/")[0])
        if name.endswith((".go", "go.mod", "go.sum")) or name.startswith(("cmd/", "internal/")):
            found.add("go")
        if name.endswith((".py", ".pyi", "pyproject.toml", "uv.lock")):
            found.add("python")
        if name.startswith((".github/", "docker/", "conf/", "configs/")) or name.endswith((".sh", ".yaml", ".yml", "Dockerfile", "Makefile")):
            found.add("build-config")
        if name.endswith((".md", ".mdx")):
            found.add("docs")
    return sorted(found or {"other"})


def source(repo: Path, after: str, upper: str, count: int) -> Record:
    if count <= 0:
        raise ValueError("count must be positive")
    after, upper = commit(repo, after), commit(repo, upper)
    chain = git(repo, "rev-list", "--first-parent", upper).decode().splitlines()
    if after not in chain:
        raise ValueError(f"{after} not on first-parent chain of {upper}")
    end = chain.index(after)
    ordered = chain[max(0, end - count) : end][::-1]
    parent = after
    items: list[Record] = []
    overlaps: dict[str, list[int]] = defaultdict(list)
    calls: dict[str, list[int]] = defaultdict(list)
    for n, sha in enumerate(ordered, 1):
        paths = changed_paths(repo, parent, sha)
        names = {name for row in paths for name in row[1:]}
        for name in sorted(names):
            overlaps[name].append(n)
        diff = git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", "--full-index", "-M", parent, sha, "--")
        # Shared receiver.method calls can couple different files. These are hints, not a call graph.
        changed = b"\n".join(line[1:] for line in diff.splitlines() if line.startswith((b"+", b"-")))
        for call in sorted(set(re.findall(rb"\b\w+\.([a-zA-Z_]\w*\.\w+)[ \t]*\(", changed))):
            calls[call.decode("ascii")].append(n)
        tags = stacks(names)
        items.append(
            {
                "n": n,
                "sha": sha,
                "parent": parent,
                "title": git(repo, "show", "-s", "--format=%s", sha).decode().strip(),
                "paths": paths,
                "diffSha256": hashlib.sha256(diff).hexdigest(),
                "stacks": tags,
                "reviewPythonFromGo": "go" in tags or "build-config" in tags,
                "reviewSplit": len(paths) >= 30 or len({name.rpartition("/")[0] for name in names}) >= 4 or len(set(tags) & {"go", "python", "web", "sdk", "mcp"}) > 1,
            }
        )
        parent = sha
    return {
        "schema": 1,
        "afterExclusive": after,
        "upperFrozen": upper,
        "last": parent,
        "items": items,
        "pathCount": sum(len(x["paths"]) for x in items),
        "sharedPaths": {k: v for k, v in overlaps.items() if len(v) > 1},
        "sharedCalls": {k: v for k, v in calls.items() if len(v) > 1},
    }


def topics(title: str) -> set[str]:
    generic = {"add", "and", "api", "feat", "fix", "for", "from", "refactor", "test", "the", "update", "with"}
    return {term.removesuffix("s") for term in re.findall("[a-z]{3,}", title.lower())} - generic


def later_changes(repo: Path, scope: Record, *, full: bool = False) -> dict[str, list[Record]]:
    """Bound same-file hints, preserving explicit SHA references even across file moves."""
    items = scope["items"]
    by_path: dict[str, set[str]] = defaultdict(set)
    prefixes: dict[str, set[str]] = defaultdict(set)
    results: dict[str, list[Record]] = {item["sha"]: [] for item in items}
    keywords = {item["sha"]: topics(item["title"]) for item in items}
    for item in items:
        sha = item["sha"]
        prefixes[sha[:7]].add(sha)
        for row in item["paths"]:
            for name in row[1:]:
                by_path[name].add(sha)
    if not items:
        return results
    span = f"{scope['afterExclusive']}..{scope['upperFrozen']}"
    log = git(repo, "log", "--reverse", "--first-parent", "--diff-merges=first-parent", "--no-renames", "--name-only", "-z", "--format=%x00%H%x00%B", span, "--")
    seen: set[str] = set()
    fields = iter(re.split(r"(?:^|(?<=\0))\0([0-9a-f]{40})\0", log.decode(errors="replace"))[1:])
    ranked: dict[tuple[str, str], list[tuple[int, int, Record]]] = defaultdict(list)
    positions: dict[str, int] = {}
    for position, current in enumerate(fields):
        positions[current] = position
        message, _, paths = next(fields).partition("\0")
        title = message.partition("\n")[0]
        affected: dict[str, list[str]] = defaultdict(list)
        for path in paths.removeprefix("\n").split("\0"):
            for sha in by_path.get(path, ()):
                affected[sha].append(path)
        mentions = {sha for key in HASH.findall(message.lower()) for sha in prefixes.get(key[:7], ()) if sha.startswith(key)}
        for sha in (affected.keys() | mentions) & seen:
            reason = "reference" if sha in mentions else "possible-fix" if REPAIR.search(title) else "same-path"
            row = {"sha": current, "title": title, "reason": reason, "shared": affected[sha][:3]}
            if full or reason == "reference":
                results[sha].append(row)
            else:
                ranked[sha, reason].append((len(keywords[sha] & topics(title)), len(affected[sha]), row))
        if current in results:
            seen.add(current)
    for (sha, _), choices in ranked.items():
        # Prefer related fixes to incidental edits of shared routers, lockfiles and CLI dispatchers.
        results[sha].extend(row for _, _, row in sorted(choices, key=lambda choice: choice[:2], reverse=True)[:3])
    for rows in results.values():
        rows.sort(key=lambda row: positions[row["sha"]])
    return results


def replay(repo: Path, directory: Path) -> Record:
    """Audit the mechanical footprint of earlier receipts without re-accepting their behavior."""
    frozen = read_object(directory / "scope.json")
    receipt = read_object(directory / "delivery-complete.json")
    actual = source(repo, frozen["afterExclusive"], frozen["upperFrozen"], len(frozen["items"]))
    for saved, item in zip(frozen["items"], actual["items"], strict=True):
        rows = [[path["status"], *path["paths"]] if isinstance(path, dict) else path for path in saved["paths"]]
        if (saved.get("n", saved.get("number")), saved["sha"], saved["parent"], rows) != (item["n"], item["sha"], item["parent"], item["paths"]):
            raise ValueError(f"{directory.name} #{item['n']} first-parent footprint mismatch")
    dispatched = receipt.get("dispatchedLast", receipt.get("lastDispatched"))
    continuous = receipt["continuousLocalAcceptanceLast"]
    if dispatched != actual["last"] or frozen["last"] != dispatched or continuous not in [actual["afterExclusive"], *(x["sha"] for x in actual["items"])]:
        raise ValueError(f"{directory.name} invalid cursors")
    return {
        "batch": directory.name,
        "items": len(actual["items"]),
        "paths": actual["pathCount"],
        "dispatchedLast": dispatched,
        "continuousLocalAcceptanceLast": continuous,
        "upperFrozen": actual["upperFrozen"],
    }
