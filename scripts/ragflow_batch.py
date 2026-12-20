"""Plan and check local porting batches. See the port-ragflow-commit batch reference."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

from scripts.ragflow_source import PIN, Record, commit, git, history, later_changes, read_object, replay, source, versions

ROOT = Path(__file__).resolve().parents[1]
OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
DECISIONS = {"implemented", "verified-existing", "not-applicable", "out-of-scope", "upstream-placeholder"}
DEFAULT_FREE_GIB = 20


def encode(obj: object) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"


def require(ok: object, message: str) -> None:
    if not ok:
        raise ValueError(message)


def filled(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def disk_report(directory: Path, minimum: int = DEFAULT_FREE_GIB) -> Record:
    """Check the destination volume even before a new batch directory exists."""
    require(minimum > 0, "--min-free-gib must be positive")
    target = directory.resolve()
    probe = target
    while True:
        try:
            free = shutil.disk_usage(probe).free
            break
        except FileNotFoundError:
            if probe == probe.parent:
                raise
            probe = probe.parent
    require(probe.is_dir(), f"not a directory: {probe}")
    return {"path": str(target), "freeBytes": free, "minFreeGiB": minimum, "low": free < minimum * 2**30}


def plan(repo: Path, backend: Path, web: Path, after: str, upper: str, count: int, *, all_later: bool = False) -> Record:
    frozen = source(repo, after, upper, count)
    # Keep review hints outside source(), whose exact records are compared with historical schema 1 plans.
    frozen["parentReviewItems"] = [item["n"] for item in frozen["items"] if any(status != "A" and not old.endswith((".md", ".mdx")) for status, old, *_ in item["paths"])]
    frozen["webReviewItems"] = [item["n"] for item in frozen["items"] if "web" in review_stacks(item)]
    frozen["versions"] = versions(backend, web)
    frozen["history"] = {key: hits for key, hits in history(backend, [item["sha"] for item in frozen["items"]]).items() if hits}
    frozen["later"] = later_changes(repo, frozen, full=all_later)
    return frozen


def review_stacks(item: Record) -> set[str]:
    tags = set(item["stacks"])
    # An upstream backend-only change can still require a user-facing flow in our Web client.
    if tags & {"go", "python"}:
        tags.add("web")
    if item["reviewPythonFromGo"]:
        tags.update(("go", "python"))
    return tags & {"go", "python", "web"}


def brief(frozen: Record) -> Record:
    result = {key: value for key, value in frozen.items() if key not in {"items", "later"}}
    result["items"] = [{**{key: item[key] for key in ("n", "sha", "parent", "title", "stacks", "reviewPythonFromGo", "reviewSplit")}, "pathCount": len(item["paths"])} for item in frozen["items"]]
    return result


def initialize(directory: Path, frozen: Record) -> None:
    require(frozen["items"], "no remaining commits")
    dispatch: Record = {"schema": 1, "dispatchedLast": frozen["afterExclusive"], "items": []}
    acceptance: Record = {"schema": 1, "remoteCi": "unverified", "items": []}
    for item in frozen["items"]:
        ref = {"n": item["n"], "sha": item["sha"]}
        dispatch["items"].append({**ref, "work": [{"capability": "main", "owner": "", "writes": [], "requires": []}]})
        reviews = {tag: {"state": "pending", "reason": "", "evidence": []} for tag in sorted(review_stacks(item))}
        acceptance["items"].append({**ref, "state": "pending", "note": "", "testedBackend": "", "testedWeb": "", "reuse": "", "evidence": [], "reviews": reviews})
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    (directory / "handoffs").mkdir()
    for name, contents in (("scope", frozen), ("dispatch", dispatch), ("acceptance", acceptance)):
        (directory / f"{name}.json").write_text(encode(contents), encoding="utf-8")


def records(path: Path) -> Record:
    result = read_object(path)
    require(result["schema"] == 1 and isinstance(result["items"], list), f"{path}: expected schema 1 and items")
    return result


def handoff(dispatch: Record, owner: str) -> Record:
    require(OWNER.fullmatch(owner), f"invalid owner {owner}")
    last = next((row["n"] for row in dispatch["items"] if row["sha"] == dispatch["dispatchedLast"]), 0)
    items = [
        {"n": item["n"], "sha": item["sha"], "capability": job["capability"], "state": "pending", "backend": [], "web": [], "evidence": []}
        for item in dispatch["items"][:last]
        for job in item["work"]
        if job["owner"] == owner
    ]
    require(items, f"{owner} has no assigned work")
    return {"schema": 1, "owner": owner, "items": items}


def proof(directory: Path, paths: list[str], context: str) -> None:
    require(isinstance(paths, list) and paths, f"{context}: missing evidence")
    for name in paths:
        require(filled(name) and not Path(name).is_absolute(), f"{context}: expected relative evidence path")
        path = (directory / name).resolve()
        require(path.is_relative_to(directory.resolve()) and path.is_file() and path.stat().st_size, f"{context}: unavailable evidence {name}")


@lru_cache(maxsize=4096)
def ancestor(repo: Path, candidate: str, target: str) -> None:
    require(re.fullmatch("[0-9a-f]{40}", candidate) and commit(repo, candidate) == candidate, f"expected full commit SHA: {candidate}")
    result = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", candidate, target], check=False)
    require(result.returncode == 0, f"{candidate} is not reachable from {target} in {repo}")


def assignments(dispatch: Record, through: int) -> dict[tuple[int, str], str]:
    assigned: dict[tuple[int, str], str] = {}
    writers: dict[str, str] = {}
    for item in dispatch["items"][:through]:
        n = item["n"]
        require(item["work"], f"#{n}: missing work")
        for job in item["work"]:
            owner, name = job["owner"], job["capability"]
            require(OWNER.fullmatch(owner) and filled(name) and (n, name) not in assigned, f"#{n}: invalid owner or duplicate capability")
            assigned[n, name] = owner
            require(isinstance(job["writes"], list) and isinstance(job["requires"], list), f"#{n}: expected writes and requires lists")
            for path in job["writes"]:
                require(filled(path) and writers.setdefault(path, owner) == owner, f"#{n}: conflicting writers for {path}")
    return assigned


def receipts(directory: Path, dispatch: Record, assigned: dict[tuple[int, str], str]) -> dict[tuple[int, str], Record]:
    found: dict[tuple[int, str], Record] = {}
    for owner in sorted(set(assigned.values())):
        path = directory / "handoffs" / f"{owner}.json"
        if not path.exists():
            continue
        doc = records(path)
        require(doc["owner"] == owner, f"{owner}: wrong receipt owner")
        for row in doc["items"]:
            key = row["n"], row["capability"]
            require(key not in found and assigned.get(key) == owner, f"{key}: duplicate or unassigned receipt")
            require(row["sha"] == dispatch["items"][row["n"] - 1]["sha"], f"{key}: receipt SHA mismatch")
            found[key] = row
    return found


def verify_accepted(directory: Path, backend: Path, web: Path, current: Record, item: Record, decision: Record, jobs: list[Record], found: dict[tuple[int, str], Record]) -> None:
    context = f"#{item['n']}"
    require(filled(decision["note"]), f"{context}: missing integration decision")
    proof(directory, decision["evidence"], context)
    actual = current["backend"]["head"]
    tested = decision["testedBackend"]
    ancestor(backend, tested, actual)
    require(tested == actual or filled(decision["reuse"]), f"{context}: explain reuse of earlier testedBackend")
    reviews = decision["reviews"]
    require(isinstance(reviews, dict) and review_stacks(item) <= reviews.keys(), f"{context}: incomplete stack reviews")
    for name, review in reviews.items():
        require(review["state"] in DECISIONS and filled(review["reason"]), f"{context} {name}: unresolved review")
        proof(directory, review["evidence"], f"{context} {name}")
    tested_web = decision["testedWeb"]
    if reviews.get("web", {}).get("state") in {"implemented", "verified-existing"}:
        require(tested_web, f"{context}: missing testedWeb")
    if tested_web:
        require(current["web"] and tested_web == current["consumerPin"], f"{context}: current consumer pin mismatch")
        ancestor(web, tested_web, current["web"]["head"])
        for sha in {actual, tested}:
            require(json.loads(git(backend, "show", f"{sha}:{PIN}"))["ref"] == tested_web, f"{context}: consumer pin mismatch at {sha}")
    candidates: set[str] = set()
    for job in jobs:
        key = item["n"], job["capability"]
        row = found.get(key, {})
        require(row.get("state") == "ready", f"{key}: missing ready receipt from {job['owner']}")
        proof(directory, row["evidence"], f"{key}")
        for name, repo, target in (("backend", backend, tested), ("web", web, tested_web)):
            require(isinstance(row[name], list) and (not row[name] or target), f"{key}: invalid {name} candidates or missing tested version")
            for sha in row[name]:
                ancestor(repo, sha, target)
                candidates.add(name)
    for name, review in reviews.items():
        if review["state"] == "implemented" and name in {"go", "python", "web"}:
            require(("web" if name == "web" else "backend") in candidates, f"{context} {name}: missing implementation commit")
    if "web" in candidates:
        require(reviews.get("web", {}).get("state") == "implemented", f"{context}: Web changes require an implementation review")


def check(repo: Path, backend: Path, web: Path, directory: Path) -> Record:
    frozen = records(directory / "scope.json")
    dispatched = records(directory / "dispatch.json")
    decisions = records(directory / "acceptance.json")
    actual = source(repo, frozen["afterExclusive"], frozen["upperFrozen"], len(frozen["items"]))
    for key, value in actual.items():
        require(frozen[key] == value, f"frozen {key} differs from Git")
    order = [(x["n"], x["sha"]) for x in actual["items"]]
    for label, doc in (("dispatch", dispatched), ("acceptance", decisions)):
        require(order == [(x["n"], x["sha"]) for x in doc["items"]], f"{label} item order or SHA mismatch")
    chain = [actual["afterExclusive"], *(sha for _, sha in order)]
    through = chain.index(dispatched["dispatchedLast"])
    assigned = assignments(dispatched, through)
    found = receipts(directory, dispatched, assigned)
    current = versions(backend, web)
    gaps, later = [], []
    limits: list[Record] = []
    continuous = 0
    for item, work, decision in zip(actual["items"], dispatched["items"], decisions["items"], strict=True):
        n = item["n"]
        state = decision["state"]
        require(state in {"pending", "partial", "blocked", "accepted"}, f"#{n}: unknown state")
        require(n <= through or state == "pending", f"#{n}: not dispatched")
        if state != "accepted":
            gaps.append(n)
            continue
        verify_accepted(directory, backend, web, current, item, decision, work["work"], found)
        for name, review in decision["reviews"].items():
            if review["state"] in {"out-of-scope", "upstream-placeholder"}:
                limits.append({"n": n, "stack": name, "state": review["state"], "reason": review["reason"]})
        if gaps:
            later.append(n)
        else:
            continuous = n
    return {
        "schema": 1,
        "dispatchedLast": chain[through],
        "continuousLocalAcceptanceLast": chain[continuous],
        "continuousCount": continuous,
        "gaps": gaps,
        "acceptedAfterGap": later,
        "limits": limits,
        "versions": current,
        "remoteCi": decisions["remoteCi"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path, default=os.getenv("RAGFLOW_REPO", str(ROOT.parent / "ragflow")))
    parser.add_argument("--web", type=Path, default=ROOT.parent / "web")
    commands = parser.add_subparsers(dest="command", required=True)
    planning = commands.add_parser("plan")
    planning.add_argument("--after", required=True)
    planning.add_argument("--upper", required=True)
    planning.add_argument("--count", type=int, default=20)
    detail = planning.add_mutually_exclusive_group()
    detail.add_argument("--all-later", action="store_true", help="include all later path and SHA matches in first-parent order")
    detail.add_argument("--brief", action="store_true", help="omit per-item paths and follow-up details from stdout")
    planning.add_argument("--init", type=Path, help="create templates only in a new directory")
    space = commands.add_parser("space", help="check free space before starting new work; exit 1 if low")
    space.add_argument("directories", type=Path, nargs="+")
    for command in (planning, space):
        command.add_argument("--min-free-gib", type=int, default=DEFAULT_FREE_GIB, help="minimum free GiB per volume (default: %(default)s)")
    commands.add_parser("history").add_argument("sha", nargs="+")
    commands.add_parser("replay").add_argument("directories", nargs="+", type=Path)
    template = commands.add_parser("handoff")
    template.add_argument("directory", type=Path)
    template.add_argument("owner")
    commands.add_parser("check").add_argument("directory", type=Path)
    args = parser.parse_args()
    repo = args.upstream
    try:
        result: object
        if args.command == "space":
            reports = [disk_report(path, args.min_free_gib) for path in args.directories]
            print(encode(reports), end="")
            return 1 if any(report["low"] for report in reports) else 0
        if args.command == "plan":
            disk = disk_report(args.init or ROOT, args.min_free_gib)
            result = plan(repo, ROOT, args.web, args.after, args.upper, args.count, all_later=args.all_later)
            if args.init:
                require(not any(args.init.resolve().is_relative_to(root.resolve()) for root in (repo, ROOT, args.web)), "choose a new evidence directory outside the three repositories")
                initialize(args.init, result)
            if args.brief:
                result = brief(result)
            # Live capacity belongs in command output, never in the frozen Git record.
            result["disk"] = disk
        elif args.command == "history":
            result = history(ROOT, [commit(repo, sha) for sha in args.sha])
        elif args.command == "replay":
            result = [replay(repo, directory) for directory in args.directories]
        elif args.command == "handoff":
            result = handoff(records(args.directory / "dispatch.json"), args.owner)
        else:
            report = check(repo, ROOT, args.web, args.directory)
            print(encode(report), end="")
            return 1 if report["gaps"] else 0
        print(encode(result), end="")
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        print(f"ragflow-batch: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
