"""Fixed, offline render contract inputs shared by provider tests."""

import time
from pathlib import Path

from agent.sandbox.studio.journal import Journal
from agent.sandbox.studio.protocol import (
    Approval,
    Case,
    Environment,
    Launch,
    Spec,
    Toolchain,
    package_digest,
)
from api.skills.usage import Pin, checksum


def env(store: Journal) -> Environment:
    tools = Toolchain(python="3.11", pillow="9", node="v24", remotion="4", react="19", three="0.188", chromium="156", ffmpeg="5", lock="a" * 64)
    return Environment(registry=store.identity, image="sha256:" + "f" * 64, tools=tools)


def launch(store: Journal, rid: str = "1" * 32) -> Launch:
    layer = {"x": 10, "y": 20, "width": 500, "height": 500, "pivot": {"x": 120, "y": 400, "angle": 10}}
    spec = Spec.model_validate({"format": "wide", "layers": [layer], "focus": 0, "palette": "brass"})
    base = Path(__file__).resolve().parents[2] / "agent/sandbox/studio/examples/lan-registration"
    files = {name: (base / name).read_text() for name in ["SKILL.md", "scripts/run.py"]}
    pin = Pin(provider="assets", space_id="a" * 32, skill_id="b" * 32, version_id="c" * 32, version="1.0.0", digest=package_digest("python", files))
    case = Case(profile="python", pin=pin, revision_id="d" * 32, layer_id="e" * 32, environment=env(store).fingerprint(), palette=spec.palette, input_digest=checksum(spec.model_dump()))
    auth = Approval(case=case, scope="3" * 64, run_id=rid, expires=int(time.time()) + 120)
    return Launch(approval=auth, confirmation=auth.proof(), spec=spec, files=files)
