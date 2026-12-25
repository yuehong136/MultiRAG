"""Whoever closes a Run must not be able to continue it."""

from __future__ import annotations

import subprocess
import sys

import pytest

# STATUS_DLL_INIT_FAILED. Windows could not start the process at all, so it says nothing about the imports.
_NOT_STARTED = 0xC0000142
_LOOK = """
import sys
import api.db.services.canvas_run_access, api.run_platform.__main__, api.run_platform.dispatcher, api.run_platform.maintenance, api.run_platform.settler
heavy = {"litellm", "openai", "anthropic", "langfuse", "torch", "onnxruntime", "deepdoc", "core"}
print(sorted(name for name in sys.modules if name.split(".")[0] in heavy or name.startswith(("agent.canvas", "agent.component", "agent.progress", "agent.tools", "api.run_platform.worker"))))
"""


def test_a_settler_loads_no_graph_and_no_model() -> None:
    result = subprocess.run([sys.executable, "-c", _LOOK], capture_output=True, text=True, check=False)
    if result.returncode == _NOT_STARTED and not result.stdout.strip():
        pytest.skip("The interpreter did not start")
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().splitlines()[-1] == "[]"
