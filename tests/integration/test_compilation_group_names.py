"""Template names are scoped to one persisted compilation group."""

from typing import Any
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import CompilationTemplateGroup
from tests.support.agent_update_release import release_api as release_api


def test_group_local_template_names(release_api: dict[str, Any]) -> None:
    env = release_api
    owners = env["owners"][:2]
    base = env["base"] + "/api/v1/compilation-template-groups"
    headers = {"Authorization": f"Bearer {env['jwts'][0]}"}
    for retired in ("/compilation_template_groups", "/compilation_template_groups/x", "/compilation_templates/builtins", "/compilation_templates/wiki_presets"):
        assert env["client"].get(env["base"] + "/api/v1" + retired, headers=headers, timeout=30).status_code == 404
    names = [uuid4().hex for _ in range(2)]
    tree = {"kind": "tree", "name": "Shared", "config": {"raptor": {}}}
    predicate = sa.and_(CompilationTemplateGroup.tenant_id.in_(owners), CompilationTemplateGroup.name.in_(names))

    def send(method: str, payload: dict[str, Any], group_id: str = "", actor: int = 0) -> Any:
        url = f"{base}/{group_id}" if group_id else base
        return env["client"].request(method, url, json=payload, headers={"Authorization": f"Bearer {env['jwts'][actor]}"}, timeout=30)

    def snapshot() -> dict[str, Any]:
        with Session(env["engine"]) as reader:
            return {group.id: (group.name, group.tenant_id, group.templates) for group in reader.scalars(sa.select(CompilationTemplateGroup).where(predicate))}

    assert not snapshot()
    try:
        created = []
        for actor, name in [(0, names[0]), (0, names[1]), (1, names[0])]:
            response = send("POST", {"name": name, "templates": [tree]}, actor=actor)
            assert response.status_code == 200 and response.json()["code"] == 0, response.text
            created.append(response.json()["data"])
        before = snapshot()
        assert len(before) == 3 and len({item["templates"][0]["id"] for item in created}) == 3
        first, second, foreign = created
        duplicates = {"templates": [tree, {**tree, "name": " Shared "}]}
        for response in [
            send("POST", {"name": names[0], **duplicates}),
            send("PUT", duplicates, first["id"]),
        ]:
            assert response.status_code == 422 and "Duplicate template name within group" in response.text, response.text
        assert send("PUT", {"templates": [tree]}, foreign["id"]).json()["code"] != 0
        wrong_id = {**tree, "id": second["templates"][0]["id"]}
        assert send("PUT", {"templates": [wrong_id]}, first["id"]).json()["code"] != 0
        assert snapshot() == before

        child = {**tree, "id": first["templates"][0]["id"]}
        for updated in [{**child, "name": "Edited"}, child]:
            saved = send("PUT", {"templates": [updated]}, first["id"])
            assert saved.status_code == 200 and saved.json()["code"] == 0, saved.text
            after = snapshot()
            assert after[first["id"]][2][0]["id"] == child["id"]
            assert after[first["id"]][2][0]["name"] == updated["name"]
            assert after[second["id"]] == before[second["id"]]
            assert after[foreign["id"]] == before[foreign["id"]]
    finally:
        with env["engine"].begin() as db:
            db.execute(sa.delete(CompilationTemplateGroup).where(predicate))
        assert not snapshot()
