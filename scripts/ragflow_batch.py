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

from scripts.ragflow_source import PIN, PORTING_MAP, Record, commit, git, history, later_changes, mapping_hints, read_object, replay, source, versions

ROOT = Path(__file__).resolve().parents[1]
OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
DELIVERED = {"implemented", "verified-existing"}
DECISIONS = DELIVERED | {"not-applicable", "out-of-scope", "upstream-placeholder"}
SCHEMA = 3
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


def retirement_review(items: list[Record]) -> Record:
    # Even a new file can supersede a local implementation. Deleted/renamed paths are only leads.
    old_paths = {}
    for item in items:
        old = [path for status, path, *_ in item["paths"] if status.startswith(("D", "R"))]
        if old:
            old_paths[item["sha"]] = old
    return {"required": "per-capability", "oldPaths": old_paths}


def plan(repo: Path, backend: Path, web: Path, after: str, upper: str, count: int, *, all_later: bool = False) -> Record:
    frozen = source(repo, after, upper, count)
    # Version the batch files independently of the immutable first-parent footprint.
    frozen["schema"] = SCHEMA
    frozen["mappingIndex"] = {"file": PORTING_MAP, "lines": mapping_hints(backend, frozen["items"])}
    frozen["parentReviewItems"] = [item["n"] for item in frozen["items"] if any(status != "A" and not old.endswith((".md", ".mdx")) for status, old, *_ in item["paths"])]
    frozen["webReviewItems"] = [item["n"] for item in frozen["items"] if "web" in review_stacks(item)]
    frozen["retirementReview"] = retirement_review(frozen["items"])
    frozen["versions"] = versions(backend, web)
    frozen["history"] = {key: hits for key, hits in history(backend, [item["sha"] for item in frozen["items"]]).items() if hits}
    frozen["later"] = later_changes(repo, frozen, full=all_later)
    return frozen


def review_stacks(item: Record, *, schema: int = SCHEMA) -> set[str]:
    tags = set(item["stacks"])
    # An upstream backend-only change can still require a user-facing flow in our Web client.
    if tags & {"go", "python"} or (schema >= 2 and item["reviewPythonFromGo"]):
        tags.add("web")
    if item["reviewPythonFromGo"]:
        tags.update(("go", "python"))
    return tags & {"go", "python", "web"}


def brief(frozen: Record) -> Record:
    result = {key: value for key, value in frozen.items() if key not in {"items", "later"}}
    result["items"] = [{**{key: item[key] for key in ("n", "sha", "parent", "title", "stacks", "reviewPythonFromGo", "reviewSplit")}, "pathCount": len(item["paths"])} for item in frozen["items"]]
    return result


def source_paths(item: Record) -> set[str]:
    return {name for _, *names in item["paths"] for name in names}


def capability_template(item: Record) -> Record:
    reviews = {tag: {"state": "pending", "reason": "", "targets": [], "regression": "", "evidence": []} for tag in sorted(review_stacks(item))}
    result: Record = {"upstream": "", "reviews": reviews, "retirement": {"reason": "", "evidence": [], "items": {}}}
    if item["reviewPythonFromGo"]:
        result["syncCost"] = ""
    return result


def initialize(directory: Path, frozen: Record) -> None:
    require(frozen["items"], "no remaining commits")
    require(frozen["schema"] == SCHEMA, "new batches require a current plan")
    dispatch: Record = {"schema": SCHEMA, "dispatchedLast": frozen["afterExclusive"], "items": []}
    acceptance: Record = {"schema": SCHEMA, "remoteCi": "unverified", "items": []}
    for item in frozen["items"]:
        ref = {"n": item["n"], "sha": item["sha"]}
        work = {"capability": "main", "owner": "", "sourcePaths": sorted(source_paths(item)), "writes": [], "requires": [], "retirement": {"scope": "", "candidates": {}}}
        dispatch["items"].append({**ref, "work": [work]})
        acceptance["items"].append({**ref, "state": "pending", "note": "", "testedBackend": "", "testedWeb": "", "reuse": "", "evidence": [], "capabilities": {"main": capability_template(item)}})
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    (directory / "handoffs").mkdir()
    for name, contents in (("scope", frozen), ("dispatch", dispatch), ("acceptance", acceptance)):
        (directory / f"{name}.json").write_text(encode(contents), encoding="utf-8")


def records(path: Path, *, schema: int | None = None) -> Record:
    result = read_object(path)
    version = result["schema"]
    require(type(version) is int and version in (1, 2, SCHEMA) and isinstance(result["items"], list), f"{path}: unsupported schema or missing items")
    require(schema is None or schema == version, f"{path}: expected schema {schema}, got {version}")
    return result


def retirement_candidates(job: Record, context: str) -> Record:
    plan = job.get("retirement")
    if not isinstance(plan, dict) or not filled(plan.get("scope")):
        raise ValueError(f"{context}: missing retirement scope")
    candidates = plan.get("candidates")
    if not isinstance(candidates, dict):
        raise ValueError(f"{context}: missing retirement candidates")
    for name, candidate in candidates.items():
        require(filled(name) and isinstance(candidate, dict) and filled(candidate.get("stack")), f"{context}: invalid retirement candidate")
        path = candidate.get("path")
        require(filled(path) and path != "." and not Path(path).is_absolute() and ".." not in Path(path).parts and Path(path).as_posix() == path, f"{context} {name}: invalid retirement path")
        require("entry" not in candidate or filled(candidate["entry"]), f"{context} {name}: empty retirement entry")
    return candidates


def handoff(dispatch: Record, owner: str) -> Record:
    require(OWNER.fullmatch(owner), f"invalid owner {owner}")
    last = next((row["n"] for row in dispatch["items"] if row["sha"] == dispatch["dispatchedLast"]), 0)
    items = []
    for item in dispatch["items"][:last]:
        for job in item["work"]:
            if job["owner"] != owner:
                continue
            row: Record = {"n": item["n"], "sha": item["sha"], "capability": job["capability"], "state": "pending", "backend": [], "web": [], "evidence": []}
            if dispatch["schema"] >= 3:
                candidates = retirement_candidates(job, f"#{item['n']} {job['capability']}")
                row["retirement"] = dict.fromkeys(candidates, "pending")
            items.append(row)
    require(items, f"{owner} has no assigned work")
    return {"schema": dispatch["schema"], "owner": owner, "items": items}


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


def assignments(dispatch: Record, through: int, items: list[Record]) -> dict[tuple[int, str], str]:
    assigned: dict[tuple[int, str], str] = {}
    writers: dict[str, str] = {}
    for item, original in zip(dispatch["items"][:through], items[:through], strict=True):
        n = item["n"]
        require(item["work"], f"#{n}: missing work")
        expected = source_paths(original)
        covered: set[str] = set()
        for job in item["work"]:
            owner, name = job["owner"], job["capability"]
            require(OWNER.fullmatch(owner) and filled(name) and (n, name) not in assigned, f"#{n}: invalid owner or duplicate capability")
            if dispatch["schema"] >= 2:
                paths = job.get("sourcePaths")
                require(isinstance(paths, list) and (paths or not expected) and all(path in expected for path in paths), f"#{n} {name}: invalid sourcePaths")
                covered.update(paths)
            if dispatch["schema"] >= 3:
                retirement_candidates(job, f"#{n} {name}")
            assigned[n, name] = owner
            require(isinstance(job["writes"], list) and isinstance(job["requires"], list), f"#{n}: expected writes and requires lists")
            for path in job["writes"]:
                require(filled(path) and writers.setdefault(path, owner) == owner, f"#{n}: conflicting writers for {path}")
        if dispatch["schema"] >= 2:
            require(expected == covered, f"#{n}: unassigned source paths {sorted(expected - covered)}")
    return assigned


def receipts(directory: Path, dispatch: Record, assigned: dict[tuple[int, str], str]) -> dict[tuple[int, str], Record]:
    found: dict[tuple[int, str], Record] = {}
    for owner in sorted(set(assigned.values())):
        path = directory / "handoffs" / f"{owner}.json"
        if not path.exists():
            continue
        doc = records(path, schema=dispatch["schema"])
        require(doc["owner"] == owner, f"{owner}: wrong receipt owner")
        for row in doc["items"]:
            key = row["n"], row["capability"]
            require(key not in found and assigned.get(key) == owner, f"{key}: duplicate or unassigned receipt")
            require(row["sha"] == dispatch["items"][row["n"] - 1]["sha"], f"{key}: receipt SHA mismatch")
            found[key] = row
    return found


@lru_cache(maxsize=4096)
def changed_files(repo: Path, sha: str) -> frozenset[str]:
    # Keep deletions and both rename paths. A merge contributes its first-parent delta.
    raw = git(repo, "diff-tree", "--root", "-r", "--no-commit-id", "--diff-merges=first-parent", "--no-renames", "--name-only", "-z", sha, "--")
    return frozenset(raw.decode().split("\0")[:-1])


def verify_targets(repo: Path, tested: str, candidates: list[str], stack: str, review: Record, context: str) -> None:
    targets = review.get("targets", [])
    require(isinstance(targets, list) and targets and all(filled(p) and not Path(p).is_absolute() and ".." not in Path(p).parts for p in targets), f"{context}: missing or invalid targets")
    require(filled(review.get("regression")), f"{context}: missing entry regression")
    # Shared configuration may serve both runtimes. A Go-only file cannot prove a Python port or vice versa.
    if stack == "python":
        require(not any(p.endswith((".go", "go.mod", "go.sum", "go.work", "go.work.sum")) for p in targets), f"{context}: Go target in Python review")
    if stack == "go":
        require(not any(p.endswith((".py", ".pyi", "pyproject.toml", "uv.lock")) for p in targets), f"{context}: Python target in Go review")
    if review["state"] == "implemented":
        require(any(changed_files(repo, sha).intersection(targets) for sha in candidates), f"{context}: no implementation commit touching mapped targets")
    else:
        files = git(repo, "--literal-pathspecs", "ls-tree", "-r", "-z", "--name-only", tested, "--", *targets)
        missing = set(targets).difference(files.decode().split("\0"))
        require(not missing, f"{context}: targets absent from tested tree {sorted(missing)}")


def review_groups(item: Record, decision: Record, jobs: list[Record], schema: int) -> list[tuple[str, Record, list[Record]]]:
    """Only legacy receipts pool implementation commits across a whole SHA."""
    if schema == 1:
        return [("", decision["reviews"], jobs)]
    context = f"#{item['n']}"
    capabilities = decision.get("capabilities", {})
    require(isinstance(capabilities, dict) and {job["capability"] for job in jobs} == capabilities.keys(), f"{context}: capability reviews must match dispatched work")
    groups = []
    for job in jobs:
        name = job["capability"]
        cap = capabilities[name]
        require(isinstance(cap, dict) and filled(cap.get("upstream")), f"{context} {name}: missing upstream behavior")
        if item["reviewPythonFromGo"]:
            require(filled(cap.get("syncCost")), f"{context} {name}: missing syncCost")
        groups.append((name, cap["reviews"], [job]))
    return groups


def candidate_commits(directory: Path, n: int, jobs: list[Record], found: dict[tuple[int, str], Record], repos: dict[str, tuple[Path, str]]) -> dict[str, list[str]]:
    candidates: dict[str, list[str]] = {side: [] for side in repos}
    for job in jobs:
        key = n, job["capability"]
        row = found.get(key, {})
        require(row.get("state") == "ready", f"{key}: missing ready receipt from {job['owner']}")
        proof(directory, row["evidence"], f"{key}")
        for side, (repo, target) in repos.items():
            require(isinstance(row[side], list) and (not row[side] or target), f"{key}: invalid {side} candidates or missing tested version")
            for sha in row[side]:
                ancestor(repo, sha, target)
                candidates[side].append(sha)
    return candidates


def legacy_present(repo: Path, sha: str, path: str, entry: str | None) -> bool:
    """Check a whole path or an exact registration in a shared file, never the working tree."""
    if not git(repo, "--literal-pathspecs", "ls-tree", "-z", "--name-only", sha, "--", path):
        return False
    return entry is None or entry.encode() in git(repo, "cat-file", "blob", f"{sha}:{path}")


def removes_legacy(repo: Path, sha: str, path: str, entry: str | None) -> bool:
    if path not in changed_files(repo, sha):
        return False
    parents = git(repo, "rev-list", "-1", "--parents", sha).decode().split()[1:]
    return bool(parents) and legacy_present(repo, parents[0], path, entry) and not legacy_present(repo, sha, path, entry)


def verify_retirement(directory: Path, job: Record, receipt: Record, cap: Record, repos: dict[str, tuple[Path, str]], candidates: dict[str, list[str]], head: str) -> list[Record]:
    n, capability = receipt["n"], job["capability"]
    label = f"#{n} {capability} retirement"
    planned = job["retirement"]["candidates"]  # Already validated for all dispatched work in assignments().
    delivered = receipt.get("retirement")
    review = cap.get("retirement")
    if not isinstance(review, dict) or not filled(review.get("reason")):
        raise ValueError(f"{label}: missing review")
    proof(directory, review.get("evidence", []), label)
    decisions = review.get("items")
    if not isinstance(delivered, dict) or not isinstance(decisions, dict) or planned.keys() != delivered.keys() or planned.keys() != decisions.keys():
        raise ValueError(f"{label}: candidates must match dispatch, receipt and review")
    limits = []
    for name, old in planned.items():
        context = f"{label} {name}"
        result = decisions[name]
        require(isinstance(result, dict), f"{context}: invalid decision")
        state = result.get("state")
        require(state in ("removed", "verified-absent", "retained") and state == delivered[name], f"{context}: unresolved or inconsistent disposition")
        require(filled(result.get("regression")), f"{context}: missing regression")
        proof(directory, result.get("evidence", []), context)
        stack, path, entry = old["stack"], old["path"], old.get("entry")
        require(stack in cap["reviews"], f"{context}: missing {stack} review")
        side = "web" if stack == "web" else "backend"
        repo, tested = repos[side]
        require(tested, f"{context}: missing testedWeb")
        # An earlier passing combination must not mask a subsequent reintroduction.
        trees = {tested, head} if side == "backend" else {tested}
        for tree in trees:
            require(legacy_present(repo, tree, path, entry) == (state == "retained"), f"{context}: {state} conflicts with {path} at {tree}")
        if state == "retained":
            require(filled(result.get("consumer")) and filled(result.get("exitWhen")), f"{context}: missing consumer or exitWhen")
            limits.append({"n": n, "capability": capability, "stack": stack, "state": state, "candidate": name, "reason": result["consumer"], "exitWhen": result["exitWhen"]})
            continue
        require(filled(result.get("migration")), f"{context}: missing migration or reference check")
        removed = any(removes_legacy(repo, sha, path, entry) for sha in candidates[side])
        if state == "removed":
            mapped = cap["reviews"][stack]
            require(mapped["state"] == "implemented" and path in mapped.get("targets", []), f"{context}: removal requires a mapped implementation")
            require(removed, f"{context}: no candidate removed {path}")
        else:
            require(not removed, f"{context}: candidate removal cannot be verified-absent")
    return limits


def verify_accepted(directory: Path, backend: Path, web: Path, current: Record, item: Record, decision: Record, jobs: list[Record], found: dict[tuple[int, str], Record], schema: int) -> list[Record]:
    n = item["n"]
    context = f"#{n}"
    require(filled(decision["note"]), f"{context}: missing integration decision")
    proof(directory, decision["evidence"], context)
    actual = current["backend"]["head"]
    tested = decision["testedBackend"]
    ancestor(backend, tested, actual)
    require(tested == actual or filled(decision["reuse"]), f"{context}: explain reuse of earlier testedBackend")
    tested_web = decision["testedWeb"]
    if tested_web:
        require(current["web"] and tested_web == current["consumerPin"], f"{context}: current consumer pin mismatch")
        ancestor(web, tested_web, current["web"]["head"])
        for sha in {actual, tested}:
            require(json.loads(git(backend, "show", f"{sha}:{PIN}"))["ref"] == tested_web, f"{context}: consumer pin mismatch at {sha}")

    limits: list[Record] = []
    repos = {"backend": (backend, tested), "web": (web, tested_web)}
    for capability, reviews, group in review_groups(item, decision, jobs, schema):
        label = f"{context} {capability}" if capability else context
        require(isinstance(reviews, dict) and review_stacks(item, schema=schema) <= reviews.keys(), f"{label}: incomplete stack reviews")
        candidates = candidate_commits(directory, n, group, found, repos)
        for name, review in reviews.items():
            state = review["state"]
            require(state in DECISIONS and filled(review["reason"]), f"{label} {name}: unresolved review")
            proof(directory, review["evidence"], f"{label} {name}")
            skipped_python = schema >= 2 and item["reviewPythonFromGo"] and name == "python" and state == "not-applicable"
            if skipped_python or state in {"out-of-scope", "upstream-placeholder"}:
                limit = {"n": n, "stack": name, "state": state, "reason": review["reason"]}
                if capability:
                    limit["capability"] = capability
                limits.append(limit)
            if name not in {"go", "python", "web"} or state not in DELIVERED:
                continue
            side = "web" if name == "web" else "backend"
            repo, target = repos[side]
            if side == "web":
                require(target, f"{label}: missing testedWeb")
            if state == "implemented":
                require(candidates[side], f"{label} {name}: missing implementation commit")
            if schema >= 2:
                verify_targets(repo, target, candidates[side], name, review, f"{label} {name}")
        if candidates["web"]:
            require(reviews.get("web", {}).get("state") == "implemented", f"{label}: Web changes require an implementation review")
        if schema >= 3:
            limits.extend(verify_retirement(directory, group[0], found[n, capability], decision["capabilities"][capability], repos, candidates, actual))
    return limits


def check(repo: Path, backend: Path, web: Path, directory: Path) -> Record:
    frozen = records(directory / "scope.json")
    schema = frozen["schema"]
    dispatched = records(directory / "dispatch.json", schema=schema)
    decisions = records(directory / "acceptance.json", schema=schema)
    actual = source(repo, frozen["afterExclusive"], frozen["upperFrozen"], len(frozen["items"]))
    actual["schema"] = schema
    if schema >= 3:
        actual["retirementReview"] = retirement_review(actual["items"])
    else:
        require("retirementReview" not in frozen, "retirementReview requires schema 3")
    for key, value in actual.items():
        require(frozen[key] == value, f"frozen {key} differs from Git")
    order = [(x["n"], x["sha"]) for x in actual["items"]]
    for label, doc in (("dispatch", dispatched), ("acceptance", decisions)):
        require(order == [(x["n"], x["sha"]) for x in doc["items"]], f"{label} item order or SHA mismatch")
    chain = [actual["afterExclusive"], *(sha for _, sha in order)]
    through = chain.index(dispatched["dispatchedLast"])
    assigned = assignments(dispatched, through, actual["items"])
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
        limits.extend(verify_accepted(directory, backend, web, current, item, decision, work["work"], found, schema))
        if gaps:
            later.append(n)
        else:
            continuous = n
    return {
        "schema": schema,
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
