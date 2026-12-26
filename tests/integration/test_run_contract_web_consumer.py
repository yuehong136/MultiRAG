"""The Web generates its types from a copy of the client contract. An outdated copy fails here."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.support.web_consumer import pinned_web_checkout

CONTRACT = Path(__file__).resolve().parents[2] / "api/run_platform/protocol/generated/client.schema.json"


@pytest.mark.external_consumer
def test_the_web_has_the_contract_of_this_version() -> None:
    checkout, web_sha = pinned_web_checkout()
    copy = checkout / "src/lib/runs/client.schema.json"
    assert json.loads(copy.read_text(encoding="utf-8")) == json.loads(CONTRACT.read_text(encoding="utf-8")), f"Run `npm run runs:types -- --from <this file>` in the Web, which is at {web_sha}"
