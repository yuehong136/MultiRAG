"""Explicit scopes at the application boundary. Drawings use the displayed aperture, not the page."""

from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from api.media.studio_protocol import Frame, Id, Name, Span, Strict

TeamRole = Literal["editor", "reviewer", "approver"]
Secret = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Point = Annotated[int, Field(ge=0, le=10000)]
Body = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000, pattern=r"^[^\x00-\x08\x0b-\x1f]+$")]


class Admit(Strict):
    user_id: Id
    role: TeamRole


class Checkout(Strict):
    action: Literal["acquire", "renew", "release", "break"]
    proof: Secret | None = None
    checkout_id: Id | None = None

    @model_validator(mode="after")
    def scope(self) -> Self:
        if (self.action == "break") != (self.proof is None) or (self.action == "acquire") != (self.checkout_id is None):
            raise ValueError("checkout proof")
        return self


class OpenReview(Strict):
    revision_id: Id
    media_id: Id
    kind: Literal["review", "board"]
    title: Name


class IssuePass(Strict):
    title: str = Field(min_length=1, max_length=80, pattern=r"^[^\x00-\x1f]+$")
    hours: Literal[1, 24, 72, 168]
    feedback: bool
    secret: Secret


class Mark(Strict):
    tool: Literal["pin", "arrow", "draw", "box"]
    points: list[Point] = Field(min_length=2, max_length=512)
    color: Literal["amber", "mint", "rose"] = "amber"

    @model_validator(mode="after")
    def geometry(self) -> Self:
        n = len(self.points)
        if n % 2 or (self.tool == "pin" and n != 2) or (self.tool in ("arrow", "box") and n != 4) or (self.tool == "draw" and n < 4):
            raise ValueError("invalid stroke")
        if self.tool in ("arrow", "box") and self.points[:2] == self.points[2:]:
            raise ValueError("empty annotation")
        if self.tool == "box" and (self.points[0] == self.points[2] or self.points[1] == self.points[3]):
            raise ValueError("empty box")
        return self


class Note(Strict):
    body: Body
    start: Frame
    end: Span
    marks: list[Mark] = Field(default_factory=list, max_length=12)
    blocking: bool = False
    thread_id: Id | None = None
    to_guest: bool = False

    @model_validator(mode="after")
    def bounds(self) -> Self:
        if self.end <= self.start or sum(len(m.points) for m in self.marks) > 2048 or (self.thread_id and (self.marks or self.blocking)):
            raise ValueError("invalid review interval")
        return self


class Resolve(Strict):
    resolved: bool
    serial: int = Field(ge=1)


class Decision(Strict):
    action: Literal["request", "approve", "reopen", "publish"]
    serial: int = Field(ge=1)
    reason: str = Field(default="", max_length=400, pattern=r"^[^\x00-\x1f]*$")
    proof: Secret | None = None

    @model_validator(mode="after")
    def release(self) -> Self:
        if (self.action == "publish") != (self.proof is not None) or (self.action == "request" and not self.reason.strip()):
            raise ValueError("decision")
        return self
