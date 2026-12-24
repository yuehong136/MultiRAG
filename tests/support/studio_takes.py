"""Two takes of one shot over real HTTP and SQL. The private server's arithmetic is kept, its process is replaced unless an engine is installed."""

import asyncio
import json
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from agent.sandbox.production import broker, choreography, phrases, policy
from agent.sandbox.production.edits import compose
from agent.sandbox.production.locomotion import direct, install
from api.db.services import studio_performance, studio_planner
from api.media.studio_blocking import Performance
from api.media.studio_moves import Preview, preview
from mcp import Tool
from tests.support.creative_studio import key
from tests.support.studio_performance import ASSET, Scene, sample
from tests.support.studio_performance import install as publish
from tests.support.studio_walk import movement_schema, walk

Json = dict[str, Any]
SKILL = "grounded-acting"
CALM: Json = {"label": "克制", "note": "Hold back", "strength": 70, "accents": [{"control": "look", "frame": 60, "by": -12}]}
RUSH: Json = {"label": "急切", "note": "Press on", "strength": 118, "accents": [{"control": "silk", "frame": 40, "by": 30}]}


class Stage:
    """The calculation of the private server without its process. A test may break or hold one call."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.broken: set[str] = set()
        self.wrong: set[str] = set()
        self.held: str | None = None
        self.release = threading.Event()
        self.seeds: list[int] = []
        self.sampling = self.most = 0

    @asynccontextmanager
    async def connect(self, root: Path, spec: Json, guides: dict[str, bytes]) -> AsyncIterator[Any]:
        stage = self

        class Take(broker.Session):
            instructions = {name: text.decode() for name, text in guides.items()}

            def __init__(self) -> None:
                self.spec = spec
                name = choreography.TOOLS[spec["intent"]]
                self.tools = {name: Tool(name=name, description="Move", input_schema=movement_schema())}
                source = spec["source"]
                self.scene = {"rig": source["rig"], "format": spec["format"], "armor": True, "ribbon": True, "pinned": source["pins"]}

            def trace(self, name: str) -> Json:
                method = spec["methods"][0]
                return {
                    "protocol": "test",
                    "skill": name,
                    **{k: method[k] for k in ("version", "digest")},
                    "considered": [name],
                    **{k: spec[k] for k in ("engine", "build", "asset")},
                    "calls": [choreography.TOOLS[spec["intent"]]],
                }

            async def call(self, tool: str, args: Json, progress: Any = None) -> Json:
                assert tool == choreography.TOOLS[spec["intent"]]
                stage.calls.append(args["note"])
                stage.sampling += 1
                stage.most = max(stage.most, stage.sampling)
                try:
                    if stage.held == args["note"]:
                        await asyncio.to_thread(stage.release.wait, 30)
                finally:
                    stage.sampling -= 1
                if args["note"] in stage.broken:
                    raise broker.Unavailable
                choice = phrases.Phrase.model_validate(args)
                joints = None
                if tool == "generate_locomotion":
                    request = direct.config(spec, choice)
                    stage.seeds.append(request["seed"])
                    joints = walk(request)
                result = {**choreography.proposal(spec, tool, choice, joints), **({"source_joints": joints} if joints else {})}
                return {**result, "approval": "0" * 64} if args["note"] in stage.wrong else result

        yield Take()


class Pair(Scene):
    def __init__(self, env: Json, patch: pytest.MonkeyPatch, *, engine: bool = False) -> None:
        super().__init__(env, patch)
        self.stage = Stage()
        if not engine:
            patch.setattr(studio_performance, "ready", lambda: True)
            patch.setattr(policy, "asset_file", lambda _p, _d: Path("/unused"))
            patch.setattr(broker, "connect", self.stage.connect)
            patch.setattr(install, "runtime", lambda _root, verify=False: True)

        async def paid(*args: Any, **kwargs: Any) -> None:
            pytest.fail("A model was called")

        for name in ("choose", "structured", "invoke"):
            patch.setattr(studio_planner, name, paid)
        publish(env, self.space, SKILL)
        self.pin = next(c["pin"] for c in self.data("GET", self.route)["choices"] if c["name"] == SKILL)
        walk = phrases.Score.model_validate({"action": "approach", "travel_cm": 80, "beat": 33, "strength": 94, "lead": "L", "facing": 0, "accents": []})
        self.source = preview(Preview(source=Performance.model_validate({**sample(), "frames": 120, "pins": ["distance"]}), preset=walk))
        self.rev = self.data("GET", self.path)["revision"]
        self.rev["document"]["clips"][0].update(frames=120, performance=self.source)
        self.rev = self.save(self.path, self.rev)
        self.url = self.path + "/takes"

    def body(self, **changes: Any) -> Json:
        move = {"action": "approach", "travel_cm": 40, "beat": 33, "lead": "R", "facing": 0}
        base = {"revision_id": self.rev["id"], "clip_id": self.clip, "asset": ASSET, "pin": self.pin, "source": self.source, "feet": "source", "move": move, "versions": [CALM, RUSH]}
        return {**base, **changes}

    def order(self, body: Json | None = None, unique: str | None = None) -> list[Json]:
        items = self.data("POST", self.url, 202, json=body or self.body(), headers={"Idempotency-Key": unique or key()})["items"]
        assert [i["group"]["key"] for i in items] == ["A", "B"] and {i["group"]["id"] for i in items} == {items[0]["id"]}
        return items

    def pair(self, **changes: Any) -> list[Json]:
        return [self.finish(item["id"]) for item in self.order(self.body(**changes))]

    def draft(self, job: Json) -> Json:
        patch = job["motion"]["patch"]
        take = compose(self.source, patch["tracks"], None, patch["contacts"])
        assert policy.digest(take) == job["directive"]["approval"]
        return take

    def choose(self, job: Json, previous: str | None = None, expected: int = 200, **changes: Any) -> Json:
        body = {"job_id": job["id"], "approval": job["directive"]["approval"], "previous": previous, **changes}
        return self.request("POST", f"{self.url}/{job['group']['id']}/choice", expected, json=body).json()

    def edit(self, take: Json, expected: int = 200) -> Json:
        """Only the preflight, which is where a page first learns of a refusal."""
        document = json.loads(json.dumps(self.rev["document"]))
        document["clips"][0]["performance"] = take
        reply = self.request("POST", self.mine + "/preview", expected, json={"label": "Take", "document": document}, headers={"If-Match": '"' + self.rev["id"] + '"'})
        return reply.json()

    def adopt(self, take: Json) -> Json:
        self.rev["document"]["clips"][0]["performance"] = take
        self.rev = self.save(self.path, self.rev, "Adopted")
        return self.rev


def until(ready: Any, limit: int = 25) -> None:
    end = time.monotonic() + limit
    while not ready():
        assert time.monotonic() < end
        time.sleep(0.05)
