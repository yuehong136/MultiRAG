"""Two live web identities, one explicitly enabled project owner."""

from typing import Any

import pytest

from common.app_config import get_app_config
from tests.support.creative_studio import Workbench, key, wait


class Team(Workbench):
    def __init__(self, env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(env, monkeypatch)
        flags = get_app_config().creative_studio
        flags.production = flags.enabled
        flags.collaboration = frozenset([env["ids"]["owner"]])
        self.ids = env["ids"]
        self.path = self.start()
        self.pid = self.path.split("/")[-1]
        self.rev = self.data("GET", self.path)["revision"]
        self.bid = self.rev["branch_id"]
        self.team = f"/creative/team/{self.pid}/{self.bid}"
        self.mine = f"{self.path}/branches/{self.bid}"

    def admit(self, who: str = "normal", role: str = "editor", expected: int = 201) -> str:
        r = self.request("POST", self.team + "/members", expected, json={"user_id": self.ids[who], "role": role}, headers={"Idempotency-Key": key()})
        if expected != 201:
            return ""
        return next(m["id"] for m in r.json()["data"]["members"] if m["user_id"] == self.ids[who])

    def checkout(self, who: str = "normal") -> tuple[str, str]:
        secret = key() + key()
        info = self.data("POST", self.team + "/checkout", actor=who, json={"action": "acquire", "proof": secret}, headers=self.headers)
        return secret, info["checkout"]["id"]

    @property
    def headers(self) -> dict[str, str]:
        return {"If-Match": '"' + self.rev["id"] + '"', "Idempotency-Key": key()}

    def image(self) -> str:
        return str(self.data("POST", self.path + "/samples/windward", 201, json={"index": 0, "name": "Sail"}, headers=self.headers)["id"])


def screen(s: Team, *, still: bool = False) -> str:
    if still:
        file = s.data("POST", s.path + "/boards", 201, headers=s.headers, json={"revision_id": s.rev["id"], "name": "Still"})
    else:
        item = s.data("POST", s.path + "/exports", 202, headers=s.headers, json={"revision_id": s.rev["id"], "kind": "review"})
        file = wait(s, s.path + "/jobs/" + item["id"])
        assert file["state"] == "complete"
    r = s.data("POST", s.team + "/reviews", 201, headers=s.headers, json={"revision_id": s.rev["id"], "title": "Screening", "kind": "board" if still else "review", "media_id": file["id"]})
    return s.team + "/reviews/" + r["id"]


def add_cut(s: Team) -> None:
    shot = key()
    s.rev["document"].update(shots=[{"id": shot, "title": "A", "note": "private direction"}], clips=[{"id": key(), "shot_id": shot, "frames": 18}])
    s.rev = s.save(s.path, s.rev)
