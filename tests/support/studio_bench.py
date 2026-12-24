"""Studio projects of growing size: one shot, a skill library, planned missions and a long-form reel."""

import json
import time
from io import BytesIO
from typing import Any

import pytest
from PIL import Image
from sqlalchemy.orm import Session

from api.db.db_models import TenantModel, TenantModelInstance, TenantModelProvider
from api.db.model_contract import MODEL_TYPE_BITS
from api.db.services import studio_planner
from api.media.studio_recipe import BUILTINS
from common.app_config import get_app_config
from tests.support.creative_studio import Workbench, key
from tests.support.skill_use import call, grant

Json = dict[str, Any]


def picture(color: str) -> bytes:
    blob = BytesIO()
    with Image.new("RGB", (300, 300), color) as image:
        image.save(blob, format="PNG")
    return blob.getvalue()


class Bench(Workbench):
    def __init__(self, env: Json, patch: pytest.MonkeyPatch) -> None:
        super().__init__(env, patch)
        self.path = self.start()
        self.runs = self.path + "/shoots"
        rev = self.data("GET", self.path)["revision"]
        self.clip, self.layer, self.shot = key(), key(), key()
        self.image = self.upload("red")
        take = key()
        doc = rev["document"]
        doc["board"]["layers"] = [{"kind": "image", "asset_id": self.image, "id": self.layer}]
        doc["shots"] = [{"id": self.shot, "title": "Editor", "takes": [{"id": take, "asset_id": self.image}]}]
        doc["clips"] = [{"id": self.clip, "shot_id": self.shot, "take_id": take, "fit": "cover", "frames": 72}]
        self.rev = self.save(self.path, rev)
        self.match = {"If-Match": '"' + self.rev["id"] + '"'}
        self.initial: Json = {"revision_id": self.rev["id"], "target_id": self.clip, "variants": [{}], "action": "frame", "start": 20, "end": 21, "frame": 20}

    def upload(self, color: str) -> str:
        item = self.data("POST", self.path + "/uploads", 201, files={"file": ("frame.png", picture(color), "image/png")}, headers={"Idempotency-Key": key()})
        return str(item["id"])

    def model(self, video: bool = False) -> str:
        model, instance, provider = key(), key(), key()
        with Session(self.env["engine"]) as db:
            db.add(TenantModelProvider(id=provider, tenant_id=self.env["ids"]["owner"], provider_name="VolcEngine" if video else "OpenAI"))
            db.flush()
            db.add(TenantModelInstance(id=instance, provider_id=provider, instance_name="trial", api_key="test-only-secret"))
            db.flush()
            db.add(
                TenantModel(
                    id=model,
                    provider_id=provider,
                    instance_id=instance,
                    model_name="doubao-seedance-2-5-flash-261115" if video else "gpt-image-2.5-flare",
                    model_type=MODEL_TYPE_BITS["video_generation" if video else "image_generation"],
                )
            )
            db.commit()
        get_app_config().creative_studio.trial_models[model] = frozenset(["pair", "first", "references"] if video else ["mask", "whole", "markup"])
        return model

    def quote(self, payload: Json, request: str | None = None) -> Json:
        return self.data("POST", self.runs, 201, headers={**self.match, "Idempotency-Key": request or key()}, json=payload)

    def approve(self, offer: Json, payload: Json, expected: int = 202, request: str | None = None, **overrides: Any) -> Json:
        cost = offer["scope"]["cost"]
        body = {
            "direction": payload,
            "proof": offer["proof"],
            "max_calls": cost["calls"],
            "currency": cost["currency"],
            "budget_micros": cost["amount_micros"],
            "accept_metered": True,
            "accept_unknown": True,
            **overrides,
        }
        r = self.request("POST", self.runs + "/" + offer["id"] + "/approve", expected, headers={**self.match, "Idempotency-Key": request or key()}, json=body)
        return r.json().get("data", r.json())

    def wait(self, job: Json) -> Json:
        for _ in range(180):
            status = self.data("GET", self.runs + "/" + job["id"])
            if status["state"] not in ("queued", "running"):
                return status
            time.sleep(0.08)
        pytest.fail("receipt timeout")

    def recent(self) -> Json:
        return self.data("GET", self.runs + "?branch_id=" + self.rev["branch_id"])


LIB = "/creative/skills"


class Lab(Bench):
    def __init__(self, env: Json, patch: pytest.MonkeyPatch) -> None:
        super().__init__(env, patch)
        flags = get_app_config().creative_studio
        flags.enabled = frozenset([*flags.enabled, env["ids"]["normal"], env["ids"]["admin"], env["ids"]["invite"], env["ids"]["inactive"]])
        flags.skills = flags.enabled
        flags.production = flags.enabled
        flags.collaboration = frozenset([env["ids"]["owner"]])
        self.body: Json = {"package": {"schema_version": "cairvo-skill/1", "title": "小幅推进", "recipe": BUILTINS["push"].model_dump()}, "visibility": "private"}

    def put(self, body: Json, prior: Json | None = None, *, request: str | None = None, actor: str = "owner", expected: int = 201) -> Json:
        headers = {"Idempotency-Key": request or key()}
        url = LIB
        if prior:
            url += f"/{prior['series_id']}/editions"
            headers["If-Match"] = f'"{prior["id"]}"'
        result = self.request("POST", url, expected, actor=actor, headers=headers, json=body).json()
        return result.get("data", result)

    def trial(self, source: str, expected: int = 201, value: str = "", **change: Any) -> Json:
        body = {"revision_id": self.rev["id"], "target_id": self.clip, "start": 5, "end": 21, "frame": 8, "language": "zh", "skill": {"source": source, "value": value}, **change}
        return self.request("POST", self.path + "/skill-quotes", expected, json=body, headers={**self.match, "Idempotency-Key": key()}).json().get("data", {})

    def retire(self, edition: Json) -> Json:
        return self.data("POST", LIB + "/" + edition["series_id"] + "/retire", 201, headers={"If-Match": f'"{edition["id"]}"', "Idempotency-Key": key()})

    def chat(self) -> str:
        mid = self.model()
        with Session(self.env["engine"]) as db:
            model = db.get(TenantModel, mid)
            assert model
            model.model_name = "gpt-5.4-mini"
            model.model_type = MODEL_TYPE_BITS["chat"]
            db.commit()
        get_app_config().creative_studio.trial_models[mid] = frozenset(["ideas"])
        return mid


def consent(offer: Json, **overrides: Any) -> Json:
    return {
        "proof": offer["proof"],
        **{field: offer["budget"][field] for field in ("calls", "cny_micros", "usd_micros", "unpriced")},
        "accept_metered": True,
        "accept_unknown": True,
        "acknowledge_previous": True,
        **overrides,
    }


class Stage(Lab):
    def __init__(self, env: Json, patch: pytest.MonkeyPatch) -> None:
        super().__init__(env, patch)
        self.flags = get_app_config().creative_studio
        self.flags.director = self.flags.enabled
        self.base = self.path + "/missions"
        self.second = key()
        self.hidden = key()
        doc = self.rev["document"]
        doc["shots"][0]["note"] = "private note"
        doc["clips"].extend([{**doc["clips"][0], "id": self.second}, {**doc["clips"][0], "id": self.hidden, "locked": True}])
        self.sync()
        self.calls: list[Json] = []

        async def simulate(_cfg: Json, content: Json, _rules: str, _schema: type[Any], name: str, _limit: int, *, stills: tuple[bytes, ...]) -> tuple[str, Json]:
            assert name == "studio_treatment"
            self.calls.append({"content": content, "stills": stills, "rules": _rules})
            beats = [{"slot": c["slot"], "option": 1, "reason": "Open", "value": "", "strength": 94, "reverse": False, "mirror": False} for c in content["slots"] if c["editable"]]
            raw = {"title": "Departure", "overview": "Slow down", "attention": ["Match shots"], "beats": beats}
            return json.dumps(raw), {"tokens": 20, "input": 10, "output": 10}

        patch.setattr(studio_planner, "structured", simulate)

    def sync(self) -> None:
        self.rev = self.save(self.path, self.rev, "two beats")
        self.match = {"If-Match": '"' + self.rev["id"] + '"'}

    def brief(self, model: str | None = None, **extras: Any) -> Json:
        return {"scope": {"revision_id": self.rev["id"], "targets": [self.second, self.clip], "language": "zh", **extras}, "model_id": model, "goal": "private goal" if model else ""}

    def send(self, suffix: str, payload: Json, expected: int = 200, request: str | None = None) -> Json:
        response = self.request("POST", self.base + suffix, expected, headers={**self.match, "Idempotency-Key": request or key()}, json=payload).json()
        return response.get("data", response)

    def full(self, mid: str) -> Json:
        return self.data("GET", self.base + "/" + mid)

    def done(self, mid: str) -> Json:
        for _ in range(220):
            result = self.full(mid)["mission"]
            if result["state"] not in ("queued", "running", "sending", "stopping", "pausing"):
                return result
            time.sleep(0.07)
        pytest.fail("mission timeout")

    def prepare(self, brief: Json) -> Json:
        offer = self.send("/quote", brief)
        return {"brief": brief, "expires": offer["expires"], "consent": consent(offer)}

    def schedule(self, plan: Json, **edits: Json) -> tuple[str, Json, Json]:
        path = "/" + plan["id"]
        draft = {
            "steps": [{**{field: beat[field] for field in ("target_id", "source", "value", "controls")}, **edits.get(beat["target_id"], {})} for beat in plan["proposal"]["beats"] if beat["source"]]
        }
        quote = self.send(path + "/preflight", draft, 201)
        body = {"draft": draft, "shoots": [item["offer"]["id"] for item in quote["entries"]], "consent": consent(quote)}
        return path + "/batches", body, quote

    def propose(self, **opts: Any) -> Json:
        mission = self.send("", self.prepare(self.brief(**opts)), 202)
        return self.done(mission["id"])


class Reel(Stage):
    def __init__(self, env: Json, patch: pytest.MonkeyPatch) -> None:
        super().__init__(env, patch)
        self.flags.sequence = self.flags.enabled
        self.role, self.old, self.new, self.third, self.fourth = (key() for _ in range(5))
        # Release the last placement before inserting shots ahead of it, then protect it again in the new cut.
        self.rev["document"]["clips"][-1]["locked"] = False
        self.sync()
        doc = self.rev["document"]
        doc["clips"][-1]["locked"] = True
        clips = doc["clips"]
        scenes = [{"id": key(), "title": title, "note": "unpublished stage note"} for title in ("Quay", "Swell", "Return")]
        doc["book"] = {
            "episodes": [{"id": key(), "title": "Tide", "scenes": scenes}],
            "roles": [{"id": self.role, "kind": "prop", "versions": [{"id": self.old, "name": "Ochre"}, {"id": self.new, "name": "Vermilion", "note": "custom sail"}]}],
        }
        clips[2:2] = [{**clips[0], "id": self.third}, {**clips[0], "id": self.fourth}]
        for i, c in enumerate(clips[:4]):
            pins = [] if i == 1 else [{"role_id": self.role, "version_id": self.new if i == 0 else self.old, "exception": "flashback" if i == 3 else ""}]
            c["script"] = {"scene_id": scenes[min(i, 2)]["id"], "pins": pins}
        self.sync()
        self.map = self.path + "/continuity"


def sequence(b: Reel, model: str | None = None, automatic: bool = True) -> Json:
    return b.brief(
        model, targets=[b.fourth, b.second, b.clip], arc={"pace": "rise", "samples": [b.fourth, b.clip] if model else [], "auto_trial": automatic}, fields=["looks", "frames"] if model else []
    )


def suggest(content: Json) -> str:
    links = [{"scene": g["scene"], "entry": "Harbour", "exit": "Wake", "match": "Pale sky"} for g in content["sequence"]["groups"] if g["editable"]]
    beats = [{"slot": c["slot"], "option": 1, "reason": "Pull closer", "value": "", "strength": 90, "reverse": False, "mirror": False} for c in content["slots"] if c["editable"]]
    return json.dumps({"title": "Return", "overview": "Build tension", "attention": [], "beats": beats, "links": links})


def assessment(content: Json) -> str:
    findings: Json = {"title": "Compare takes", "overview": "Check the horizon"}
    for slot in content["slots"]:
        active = slot["slot"] == 2
        findings["shot_" + str(slot["slot"])] = {
            "subject": "unknown",
            "framing": {"concern": "watch", "reframe": {"option": 3, "strength": 78, "mirror": False, "reverse": False}} if active else "clear",
            "continuity": "unknown",
            "primary": slot["evidence"][-1]["image"],
            "supporting": [],
            "observation": "A tight crop",
            "recommendation": "Allow more space",
        }
    return json.dumps(findings)


def choose(b: Stage, patch: pytest.MonkeyPatch) -> Json:
    grant(b.env, patch)
    row = b.put(b.body)
    where = {"provider": "studio", "space_id": row["series_id"], "skill_id": row["id"]}
    item = call(b.env, "/skill-use/preview", json={"host": "agent", "address": where})
    return {"host": "agent", "uses": [{"pin": item["pin"], "implicit": False, "files": []}]}
