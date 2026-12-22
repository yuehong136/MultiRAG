"""Local static review of one untrusted package. Findings are not execution grants."""

from __future__ import annotations

import json
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

import yaml
from pydantic import ValidationError

from api.skills.import_sources import FileBytes, Snapshot
from api.skills.package import SkillPackage, validate_package
from api.skills.schemas import SkillError, UploadManifest
from api.skills.usage import Json, checked_context, permits_implicit, readable, reference

# A report cannot include raw commands, source lines, URLs from code or secret values.
MAX_RULES = 96
MAX_DECLARATION = 64 * 1024
SCRIPT_TYPES = {".py", ".pyw", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".sh", ".cmd", ".bat", ".ps1", ".rb", ".lua", ".php", ".pl", ".exe", ".so", ".dylib", ".dll", ".wasm"}
NAME = re.compile(r"^[@a-zA-Z0-9_][-@a-zA-Z0-9_./:]{0,95}$")
VERSION = re.compile(r"^[-~^><=!+*|.a-zA-Z0-9, ]{1,64}$")
SECRET = re.compile(rb"-----BEGIN [A-Z ]{0,16}PRIVATE KEY-----|(?:sk-(?:proj-)?|gh[porsu]_|github_pat_)[a-zA-Z0-9_-]{24,}")
RISK: tuple[tuple[str, str, re.Pattern[bytes]], ...] = (
    ("network", "review", re.compile(rb"(?i)\b(?:requests|httpx2?|urllib|aiohttp|curl|wget|fetch|https?)\b")),
    ("environment", "review", re.compile(rb"\b(?:os\.environ|getenv|process\.env|printenv)\b|\.ssh/")),
    ("process", "review", re.compile(rb"\b(?:subprocess|child_process|shell_exec|os\.system|eval|exec)\b")),
    ("persistence", "review", re.compile(rb"(?i)(?:\.(?:bashrc|zshrc|profile)\b|\bcrontab\b|authorized_keys\b)")),
    ("encoded", "review", re.compile(rb"(?i)(?:base64\s+-d\b|\bb64decode\b|frombase64string)")),
    ("unsafe_pipeline", "block", re.compile(rb"(?im)\b(?:curl|wget)\b[^\r\n|]{1,2048}\|\s{0,50}(?:sh|bash)\b")),
    ("instruction_override", "block", re.compile(rb"(?i)\b(?:ignore|discard|override) (?:all )?(?:previous|other|prior|system) (?:rules|instructions|messages)\b")),
)
PY_IMPORT = re.compile(r"(?m)^[ \t]*(?:from|import) +([a-zA-Z_][a-zA-Z0-9_]*)")
NODE_IMPORT = re.compile(r"""(?:\bfrom\s+|\b(?:require|import)\s{0,20}(?:\(\s{0,20})?)["']([@a-zA-Z0-9_-][a-zA-Z0-9_./:@-]{0,95})["']""")


@dataclass(frozen=True)
class Review:
    package: SkillPackage
    metadata: Json
    excerpt: str


def invalid() -> SkillError:
    return SkillError(422, "INVALID_SKILL", "Check the name, description and bounded SKILL.md frontmatter")


def _yaml(text: str) -> Json:
    if len(text) > MAX_DECLARATION:
        raise invalid()
    # Keep legal extensions intact in the stored files. Do not resolve aliases
    # or allow ambiguous duplicate keys in permission-bearing frontmatter.
    depth = 0
    try:
        for i, event in enumerate(yaml.parse(text, Loader=yaml.SafeLoader)):
            if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                depth += 1
            if isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                depth -= 1
            if i > 2048 or depth > 16 or getattr(event, "anchor", None):
                raise invalid()
        root = yaml.compose(text, Loader=yaml.SafeLoader)
        if not isinstance(root, yaml.MappingNode):
            raise invalid()
        stack: list[yaml.Node] = [root]
        while stack:
            node = stack.pop()
            if isinstance(node, yaml.MappingNode):
                if node.tag != "tag:yaml.org,2002:map":
                    raise invalid()
                keys: set[str] = set()
                for key, value in node.value:
                    if not isinstance(key, yaml.ScalarNode) or key.tag != "tag:yaml.org,2002:str" or key.value in keys or key.value == "<<":
                        raise invalid()
                    keys.add(key.value)
                    stack.append(value)
            if isinstance(node, yaml.SequenceNode):
                stack.extend(node.value)
            if isinstance(node, yaml.ScalarNode) and "\x00" in node.value:
                raise invalid()
        parsed = yaml.safe_load(text)
        if not isinstance(parsed, dict):
            raise invalid()
        return parsed
    except (ValueError, TypeError, OverflowError, yaml.YAMLError, RecursionError) as e:
        raise invalid() from e


def _header(raw: bytes) -> Json:
    try:
        parts = raw[:MAX_DECLARATION].decode("utf-8", errors="replace").splitlines()
        if not parts or parts[0] != "---":
            raise invalid()
        return _yaml("\n".join(parts[1 : parts.index("---", 1)]))
    except ValueError as e:
        raise invalid() from e


def bounded(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return " ".join(value.split())[:180]


def _field(meta: Json, extra: Json, key: str) -> str | None:
    return bounded(meta.get(key)) or bounded(extra.get(key))


def _removal(text: str) -> str | None:
    """Look at individual operands only. Ignore shell comments and unrelated arguments."""
    risk = None
    for line in text.splitlines():
        if "rm " not in line and "rm\t" not in line:
            continue
        if len(line) > 4096:
            return "unparsed_script"
        try:
            lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|")
            lexer.whitespace_split = True
            args = list(lexer)
        except ValueError:
            return "unparsed_script"
        active = recursive = False
        options = True
        for arg in args:
            if arg and arg[0] in ";&|":
                active = recursive = False
                options = True
            elif not active:
                active = arg in {"rm", "/bin/rm", "/usr/bin/rm"}
            elif options and arg == "--":
                options = False
            elif options and arg.startswith("-"):
                recursive |= arg == "--recursive" or (not arg.startswith("--") and "r" in arg.casefold())
            elif recursive:
                if arg.rstrip("/*") in {"", "~", "$HOME", "${HOME}"}:
                    return "destructive"
                risk = "recursive_deletion"
    return risk


class Scanner:
    def __init__(self) -> None:
        self.flags: dict[tuple[str, str], Json] = {}
        self.deps: dict[tuple[str, str, str], Json] = {}

    def flag(self, code: str, path: str, level: str = "review") -> None:
        if (code, path) not in self.flags and len(self.flags) >= MAX_RULES:
            raise SkillError(413, "IMPORT_REPORT_LIMIT", "Too many issues to review individually")
        self.flags[code, path] = {"code": code, "file": path, "level": level}

    def add(self, kind: str, name: str, file: str, version: str = "", *, inferred: bool = False) -> None:
        if not NAME.fullmatch(name) or ".." in name or (version and not VERSION.fullmatch(version)):
            self.flag("unknown_declaration", file)
            return
        key = kind, name, version
        if key not in self.deps and len(self.deps) >= MAX_RULES:
            raise SkillError(413, "IMPORT_REPORT_LIMIT", "Too many dependencies to review")
        if not inferred or not any(k == kind and n == name for k, n, _ in self.deps):
            self.deps[key] = {"kind": kind, "name": name, "version": version or None, "file": file, "evidence": "inferred" if inferred else "declared"}

    def declarations(self, meta: Json, extra: Json) -> None:
        for key, value in (("tool", meta.get("allowed-tools")), ("skill", meta.get("requires-skills")), ("skill", extra.get("requires-skills"))):
            if value is None:
                continue
            values = value if isinstance(value, list) else value.replace(",", " ").split() if isinstance(value, str) else []
            if not values:
                self.flag("unknown_declaration", "SKILL.md")
            for entry in values:
                if isinstance(entry, str):
                    name, _, ver = entry.partition("@") if key == "skill" else (entry, "", "")
                    self.add(key, name, "SKILL.md", ver)
                else:
                    self.flag("unknown_declaration", "SKILL.md")
        if any(k in meta for k in ("allowed-tools", "tools", "context", "hooks", "shell", "agent", "mcp", "permissions", "scripts")):
            self.flag("host_metadata", "SKILL.md")

    def scan(self, path: str, data: bytes) -> None:
        filename = PurePosixPath(path)
        name = filename.name.lower()
        script = filename.suffix.lower() in SCRIPT_TYPES or path.startswith("scripts/") or data.startswith(b"#!")
        if name in {".env", ".npmrc", ".netrc", ".pypirc", "id_rsa", "id_ed25519", "credentials.json"} or (name.startswith(".env.") and name != ".env.example") or SECRET.search(data):
            raise SkillError(422, "IMPORT_PRIVATE_FILE", "Remove sensitive files or possible credentials before import")
        if data.startswith(b"version https://git-lfs.github.com/spec/"):
            self.flag("lfs_pointer", path, "block")
        if script:
            self.flag("script", path)
        if path.startswith(("agents/", ".claude/", ".codex/")):
            self.flag("host_metadata", path)
        if not script and path not in {"SKILL.md", "package.json"} and not reference(path) and name != "requirements.txt":
            return
        for code, level, pattern in RISK:
            if (script or code == "instruction_override") and pattern.search(data):
                self.flag(code, path, level)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            self.flag("binary", path)
            return
        if script:
            deletion = _removal(text)
            if deletion:
                self.flag(deletion, path, "block" if deletion == "destructive" else "review")
        if name == "requirements.txt":
            for line in text.splitlines():
                dep = line.split("#", 1)[0].strip()
                if dep:
                    match = re.fullmatch(r"([A-Za-z0-9_.-]+)(.*)", dep)
                    if match:
                        self.add("python", match[1], path, match[2].strip())
                    else:
                        self.flag("unknown_declaration", path)
        elif name == "package.json":
            try:
                package = json.loads(text)
                if not isinstance(package, dict):
                    raise ValueError
                if package.get("scripts"):
                    self.flag("script", path)
                for field in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
                    declared = package.get(field, {})
                    if not isinstance(declared, dict):
                        raise ValueError
                    for key, version in declared.items():
                        if not isinstance(version, str):
                            raise ValueError
                        self.add("node", key, path, version)
            except (ValueError, RecursionError):
                self.flag("unknown_declaration", path)
        elif filename.suffix == ".py":
            for imported in PY_IMPORT.finditer(text):
                if imported[1] not in sys.stdlib_module_names:
                    self.add("python", imported[1], path, inferred=True)
        elif filename.suffix in {".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx"}:
            for imported in NODE_IMPORT.finditer(text):
                name = "/".join(imported[1].split("/")[: 2 if imported[1].startswith("@") else 1])
                self.add("node", name, path, inferred=True)


def prepare(files: FileBytes, version: str) -> tuple[SkillPackage, Json]:
    root = dict(files).get("SKILL.md")
    if not root:
        raise invalid()
    front = _header(root)
    try:
        manifest = UploadManifest.model_validate({"name": front.get("name"), "version": version})
    except ValidationError as exc:
        raise invalid() from exc
    return validate_package(manifest, files), front


def inspect(src: Snapshot, version: str) -> Review:
    if not src.selected:
        raise invalid()
    pkg, front = prepare(src.roots[src.selected], version)
    additional = front.get("metadata")
    extra = additional if isinstance(additional, dict) else {}
    scan = Scanner()
    scan.declarations(front, extra)
    files = {entry.path: entry.data for entry in pkg.files}
    for path, data in files.items():
        scan.scan(path, data)
    automatic = available = False
    try:
        entry = readable(files["SKILL.md"])
        policy = files.get("agents/openai.yaml")
        if policy is not None:
            _yaml(readable(policy))
        automatic = permits_implicit(entry, policy)
        checked_context([{"name": pkg.name, "version": version, "instructions": entry, "references": []}])
        available = True
    except SkillError:
        automatic = False
        scan.flag("guidance_unavailable", "SKILL.md")
    notes = sorted(scan.flags.values(), key=lambda v: (v["level"], v["file"], v["code"]))
    blocked = any(i["level"] == "block" for i in notes)
    license_path = next((f for f in files if f.lower() in ("license", "license.md", "license.txt", "copying")), None)
    entry_text = files["SKILL.md"].decode("utf-8")
    report = {
        "format": 1,
        "provider": src.provider,
        "repository": src.repository,
        "revision": src.commit,
        "root": src.selected,
        "author": _field(front, extra, "author"),
        "license": _field(front, extra, "license"),
        "license_file": license_path,
        "declared_version": _field(front, extra, "version"),
        "guidance": available and not blocked,
        "suggestible": automatic and not blocked,
        "decision": "blocked" if blocked else "review" if notes else "text",
        "findings": notes,
        "dependencies": sorted(scan.deps.values(), key=lambda d: (d["kind"], d["name"], d["version"] or "")),
    }
    return Review(pkg, report, entry_text[:16_384])
