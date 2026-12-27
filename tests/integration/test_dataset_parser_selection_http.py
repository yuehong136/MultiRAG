"""Parser transitions through canonical REST, with independent tenant-scoped SQL readback."""

from typing import Any

import sqlalchemy as sa

from api.db.db_models import Document, Knowledgebase
from tests.integration.test_dataset_contract_http import api, create, stored
from tests.integration.test_dataset_contract_http import contracts as contracts
from tests.integration.test_dataset_contract_http import existing_pipeline as existing_pipeline
from tests.support.dataset_management_http import management_api as management_api
from tests.support.dataset_management_http import request_api, sql_state


def test_retired_tag_no_write_or_implicit_reactivation(contracts: dict[str, Any]) -> None:
    env = contracts
    identifier = env["datasets"][0]
    path = "/datasets/" + identifier
    with env["engine"].begin() as conn:
        conn.execute(sa.update(Knowledgebase).where(Knowledgebase.id == identifier).values(parser_id="tag", parser_config={"legacy": True}))
        conn.execute(sa.update(Document).where(Document.kb_id == identifier).values(parser_id="tag"))
    before = sql_state(env)
    assert api(env, "GET", path)["data"]["chunk_method"] == "tag"
    for body in ({"chunk_method": "tag"}, {"ext": {"parser_id": "tag"}}, {"ext": {"chunk_method": "tag"}}):
        for method, url in (("POST", "/datasets"), ("PUT", path)):
            response = request_api(env, method, url, credential=env["keys"][0], payload={"name": "rejected-tag", **body})
            assert response.status_code == 422, response.text
    denied = request_api(env, "PUT", path, credential=env["keys"][1], payload={"chunk_method": "book"})
    assert denied.json()["code"] != 0
    assert sql_state(env) == before
    with env["engine"].connect() as reader:
        assert reader.scalar(sa.select(Knowledgebase.id).where(Knowledgebase.name == "rejected-tag")) is None
    assert api(env, "PUT", path, {"description": "retained"})["data"]["chunk_method"] == "tag"
    assert stored(env, identifier)["parser_config"] == {"legacy": True}
    with env["engine"].begin() as conn:
        conn.execute(sa.update(Knowledgebase).where(Knowledgebase.id == identifier).values(pipeline_id="f" * 32))
    canvas = stored(env, identifier)
    assert request_api(env, "PUT", path, credential=env["keys"][0], payload={"ext": {"pipeline_id": ""}}).json()["code"] != 0
    assert stored(env, identifier) == canvas
    assert api(env, "PUT", path, {"chunk_method": "book"})["data"]["chunk_method"] == "book"
    migrated = stored(env, identifier)
    assert migrated["parser_id"] == "book" and not migrated["pipeline_id"] and "legacy" not in migrated["parser_config"]
    assert sql_state(env)[Document.__tablename__] == before[Document.__tablename__]
    assert stored(env, create(env, chunk_method="general")["id"])["parser_id"] == "general"


def test_dataset_pdf_page_selection_roundtrip(existing_pipeline: tuple[dict[str, Any], str, str]) -> None:
    env, _, key = existing_pipeline

    def config(pages: Any) -> dict[str, Any]:
        return {"Parser": {"pdf": {"pages": pages}}}

    dataset = create(env, parse_type=2, pipeline_id=key, parser_config=config([[4, 4], [1, 2], [2, 2]]))
    identifier = dataset["id"]
    path = "/datasets/" + identifier

    def check(reply: dict[str, Any], expected: list[list[int]]) -> None:
        sql = stored(env, identifier)
        assert sql["pipeline_id"] == key
        assert reply["parser_config"] == api(env, "GET", path)["data"]["parser_config"] == sql["parser_config"]
        assert sql["parser_config"]["Parser"]["pdf"] == {"parse_method": "plain_text", "output_format": "markdown", "remove_toc": False, "pages": expected}

    check(dataset, [[1, 2], [4, 4]])
    check(api(env, "PUT", path, {"parser_config": config([[3, 4], [1, 2]])})["data"], [[1, 4]])
    before = sql_state(env)
    for pages in ([[0, 1]], [[1, 2], [4, 3]], [[1.5, 3]], [[1]], "1-3"):
        bad = request_api(env, "PUT", path, credential=env["keys"][0], payload={"parser_config": config(pages)})
        assert bad.status_code == 200 and bad.json()["code"] != 0
    for method in ("docs@MinerU", "OCR@PaddleOCR", "alias@SoMark", "test@rev@OpenDataLoader"):
        conf = {"Parser": {"pdf": {"parse_method": method, "lang": "English", "pages": [[1, 2]]}}}
        denied = request_api(env, "PUT", path, credential=env["keys"][0], payload={"parser_config": conf})
        assert denied.status_code == 200 and denied.json()["code"] != 0
    assert sql_state(env) == before
    check(api(env, "PUT", path, {"parser_config": config([])})["data"], [])
