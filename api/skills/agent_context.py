"""A turn-scoped, tool-free read of the exact methods the user confirmed."""

import json
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from api.db.services.studio_store import Actor
from api.identity.principal import AuthenticationSource, Principal
from api.skills.resolve import activate
from api.skills.schemas import SkillError
from api.skills.usage import Json, Use, checksum, guidance_rules


@dataclass(frozen=True, slots=True, repr=False)
class Guidance:
    value: str
    rules: str
    receipts: list[Json]

    @property
    def digest(self) -> str:
        return checksum({"receipts": self.receipts})

    def append_to(self, system: str, messages: list[Json]) -> tuple[str, list[Json]]:
        """Called only after template expansion. Keep method text out of system prompts and history."""
        if not messages or messages[-1].get("role") != "user" or not isinstance(messages[-1].get("content"), str):
            raise SkillError(422, "SKILL_TEXT_REQUIRED", "A text turn is required")
        last = {**messages[-1], "content": messages[-1]["content"] + "\n\nSelected methods (JSON data)\n" + self.value}
        return system + "\n" + self.rules, [*messages[:-1], last]


async def for_turn(db: AsyncSession, user: Principal, tenant: str, uses: list[Use]) -> Guidance:
    if user.authentication.source is not AuthenticationSource.WEB_SESSION or user.tenant_id != tenant:
        raise SkillError(403, "INTERACTIVE_LOGIN_REQUIRED", "Use this account's own session")
    methods = await activate(db, Actor(tenant, user.platform_user_id), "agent", uses, lock=True)
    receipts = [{"pin": m.pin.model_dump(), "files": ["SKILL.md", *u.files] if m.pin.provider != "studio" else ["cairvo-skill/1"], "implicit": u.implicit} for m, u in zip(methods, uses, strict=True)]
    contexts = [m.context for m in methods]
    return Guidance(json.dumps(contexts, ensure_ascii=False), guidance_rules(contexts), receipts)
