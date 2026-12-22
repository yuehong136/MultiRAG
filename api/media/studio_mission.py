"""Typed project edits. Planning can describe a change but cannot grant a tool or a model."""

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from api.media.studio_protocol import Id, Key, Strict
from api.media.studio_recipe import Controls
from api.skills.usage import MAX_GUIDES, Host, Use

MAX_TARGETS = 12
MAX_SEQUENCE = 36
MAX_SCENES = 18
MAX_REVIEW = 3
MAX_STILLS = 8
MAX_SKILLS = 6
MAX_OUTPUT = 3600
MAX_PAID = 6
Proof = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
FieldSet = Literal["notes", "lines", "looks", "frames"]
Source = Literal["push", "drift", "reveal", "cover", "relight", "animate"] | Id
Language = Literal["zh", "en"]


class ReceiptLookup(Strict):
    branch_id: Id
    request_id: Key


class Arc(Strict):
    pace: Literal["rise", "steady", "release"]
    samples: list[Id] = Field(max_length=MAX_STILLS)
    auto_trial: bool


class Methods(Strict):
    host: Host
    uses: list[Use] = Field(min_length=1, max_length=MAX_GUIDES)

    @property
    def native(self) -> list[str]:
        return [u.pin.skill_id for u in self.uses if u.pin.provider == "studio"]


class Scope(Strict):
    revision_id: Id
    language: Language
    targets: list[Id] = Field(min_length=1, max_length=MAX_SEQUENCE)
    references: list[Id] = Field(default_factory=list, max_length=MAX_TARGETS)
    fields: list[FieldSet] = Field(default_factory=list, max_length=4)
    skills: list[Id] = Field(default_factory=list, max_length=MAX_SKILLS)
    # Optional, consciously selected generation routes. The planner never sees registration IDs.
    image_id: Id | None = None
    video_id: Id | None = None
    previous_id: Id | None = None
    arc: Arc | None = Field(default=None, exclude_if=lambda v: v is None)
    methods: Methods | None = Field(default=None, exclude_if=lambda v: v is None)
    inspect_id: Id | None = Field(default=None, exclude_if=lambda v: v is None)
    # Explicit permission for a single local camera alternative on this subset.
    reframe: list[Id] = Field(default_factory=list, max_length=MAX_REVIEW, exclude_if=lambda v: not v)

    @model_validator(mode="after")
    def unique(self) -> Self:
        for ids in (self.targets + self.references, self.fields, self.skills):
            if len(ids) != len(set(ids)):
                raise ValueError("duplicate scope")
        if self.methods:
            if self.inspect_id or self.image_id or self.video_id:
                raise ValueError("Keep review and paid generation separate from method activation")
            custom = [*self.skills, *self.methods.native]
            if len(custom) > MAX_SKILLS or len(set(custom)) != len(custom):
                raise ValueError("Choose distinct operations")
        if self.reframe and (not self.inspect_id or len(set(self.reframe)) != len(self.reframe) or not set(self.reframe) <= set(self.targets)):
            raise ValueError("explicit repair scope")
        if self.inspect_id:
            if self.arc or self.previous_id or self.references or self.skills or self.image_id or self.video_id:
                raise ValueError("separate read set")
            if len(self.targets) > MAX_REVIEW or "frames" not in self.fields or not set(self.fields) <= {"frames", "looks"}:
                raise ValueError("invalid inspection scope")
        if self.arc:
            samples = set(self.arc.samples)
            if len(samples) != len(self.arc.samples) or not samples <= set(self.targets + self.references) or bool(samples) != ("frames" in self.fields):
                raise ValueError("explicit sampling")
            if self.arc.auto_trial and (self.image_id or self.video_id):
                raise ValueError("automatic trials are local only")
        elif len(self.targets) > MAX_TARGETS:
            raise ValueError("mission scope")
        return self


class Brief(Strict):
    scope: Scope
    model_id: Id | None = None
    goal: str = Field(default="", max_length=1200, pattern=r"^[^\x00-\x09\x0b-\x1f\x7f]*$", repr=False)

    @model_validator(mode="after")
    def mode(self) -> Self:
        if self.model_id and not self.goal.strip():
            raise ValueError("empty goal")
        if not self.model_id and self.scope.methods and any(u.pin.provider != "studio" for u in self.scope.methods.uses):
            raise ValueError("Instruction documents require an explicit planner")
        if not self.model_id and (self.goal or self.scope.fields or self.scope.previous_id or self.scope.image_id or self.scope.video_id):
            raise ValueError("unexpected model input")
        return self


class Decision(Strict):
    target_id: Id
    source: Source
    controls: Controls = Field(default_factory=Controls)
    # Only editable title text or the visible, proposed generation direction.
    value: str = Field(default="", max_length=480, pattern=r"^[^\x00-\x09\x0b-\x1f\x7f]*$", repr=False)


class Draft(Strict):
    reuse_from: Id | None = Field(default=None, exclude_if=lambda v: v is None)
    steps: list[Decision] = Field(min_length=1, max_length=MAX_SEQUENCE)

    @model_validator(mode="after")
    def distinct(self) -> Self:
        if len({s.target_id for s in self.steps}) != len(self.steps):
            raise ValueError("duplicate step")
        return self


class Consent(Strict):
    proof: Proof
    calls: int = Field(ge=0, le=MAX_PAID)
    usd_micros: int = Field(ge=0, le=10**12)
    cny_micros: int = Field(ge=0, le=10**12)
    unpriced: int = Field(ge=0, le=MAX_PAID)
    accept_metered: bool = False
    accept_unknown: bool = False
    acknowledge_previous: bool = False


class PlanRequest(Strict):
    expires: int
    brief: Brief
    consent: Consent


class BatchRequest(Strict):
    draft: Draft
    expires: int | None = Field(default=None, gt=0, exclude_if=lambda v: v is None)
    shoots: list[Id] = Field(min_length=1, max_length=MAX_SEQUENCE)
    consent: Consent


class Control(Strict):
    action: Literal["pause", "stop", "resume"]
    epoch: int = Field(ge=0)
    consent: Consent | None = None

    @model_validator(mode="after")
    def approve(self) -> Self:
        if (self.action == "resume") != bool(self.consent):
            raise ValueError("approval mismatch")
        return self


class Pick(Strict):
    shoot_id: Id
    variant: int = Field(ge=0, le=3)


class Assembly(Strict):
    picks: list[Pick] = Field(min_length=1, max_length=MAX_SEQUENCE)
    comparison: Proof | None = None
    keep: list[Id] = Field(default_factory=list, max_length=MAX_REVIEW)

    @model_validator(mode="after")
    def distinct(self) -> Self:
        if len({p.shoot_id for p in self.picks}) != len(self.picks):
            raise ValueError("duplicate pick")
        if self.keep and (not self.comparison or len(set(self.keep)) != len(self.keep)):
            raise ValueError("expected distinct retained placements and a comparison")
        return self


# Strict, simple JSON schema for the planner. No arbitrary project identifiers, file paths, budgets or executable text.
class Suggestion(Strict):
    slot: int
    option: int
    reason: str
    strength: int
    mirror: bool
    reverse: bool
    value: str


class Treatment(Strict):
    title: str
    overview: str
    attention: list[str]
    beats: list[Suggestion]
