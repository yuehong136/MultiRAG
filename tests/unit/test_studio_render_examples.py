"""Import the exact reviewed fixtures as data, never as Python modules."""

from pathlib import Path

import pytest

from api.skills.import_sources import ImportSpec
from api.skills.imports import resolve

EXAMPLES = Path(__file__).resolve().parents[2] / "agent/sandbox/studio/examples"


@pytest.mark.parametrize(
    ("name", "entrypoint", "deps", "digest"),
    [
        ("lan-registration", "scripts/run.py", [("python", "PIL")], "c1f5cecd1cffb5fa95e8b36a2d20b6b0da4dc327e937b023113554275aea6d03"),
        ("lan-orrery", "scripts/index.tsx", [("node", "react"), ("node", "remotion"), ("node", "three")], "97e47bc593e4ef4b0be63fd2dbf34a6cbdddde6c6beaef600c279d9cbe5a4d99"),
    ],
)
def test_studio_skill_examples_need_explicit_review(name: str, entrypoint: str, deps: list[tuple[str, str]], digest: str) -> None:
    root = EXAMPLES / name
    files = ["SKILL.md", entrypoint]
    data = [(root / path).read_bytes() for path in files]
    _, inspected = resolve(ImportSpec(kind="directory", paths=files), data)
    assert inspected is not None
    assert b"disable-model-invocation: true" in data[0]
    assert inspected.package.content_digest == digest
    assert inspected.metadata["decision"] == "review"
    assert inspected.metadata["findings"] == [{"code": "script", "file": entrypoint, "level": "review"}]
    assert [(d["kind"], d["name"]) for d in inspected.metadata["dependencies"]] == deps
