"""Document overrides belong to one run, including its checkpoint and log."""

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session

from api.db.db_models import Document, Knowledgebase, UserCanvas
from api.db.services.document_parser_service import prepare_document_update
from api.db.services.pipeline_operation_log_service import PipelineOperationLogService
from api.utils.document_update_contract import DocumentUpdateError, DocumentUpdatePatch
from core.flow.pipeline import Pipeline, document_pipeline_dsl, pipeline_table_metadata
from tests.support.document_parser_update import definition


def test_document_parameters_preserve_other_nodes_and_input() -> None:
    base = {"pdf": {"parse_method": "naive", "output_format": "one"}, "doc": {"output_format": "one"}}
    dsl = {"components": {"parser_0": {"obj": {"component_name": "Parser", "params": copy.deepcopy(base)}}, "sink": {"obj": {"component_name": "Tokenizer", "params": {"other": [2, 3]}}}}}
    override = {"parser_0": {"pdf": {"output_format": "two"}, "docx": {"output_format": "one"}}, "unknown": False}
    effective = document_pipeline_dsl({"dsl": dsl}, override, None)
    params = effective["components"]["parser_0"]["obj"]["params"]
    assert params == {"pdf": {"output_format": "two"}, "doc": {"output_format": "one"}, "docx": {"output_format": "one"}}
    assert effective["components"]["sink"] == dsl["components"]["sink"]
    prior = copy.deepcopy(effective)
    params["pdf"]["output_format"] = "changed"
    assert override["parser_0"] == {"pdf": {"output_format": "two"}, "docx": {"output_format": "one"}}
    assert dsl["components"]["parser_0"]["obj"]["params"] == base
    assert document_pipeline_dsl(json.dumps(dsl), override, None) == PipelineOperationLogService.definition(prior)


def test_run_warns_only_about_unknown_parameters_without_logging_values(caplog: pytest.LogCaptureFixture) -> None:
    canvas = {"components": {"chunker": {"obj": {"component_name": "TokenChunker", "params": {"chunk_token_size": 42}}}}}
    config: dict[str, Any] = {"chunker": {"chunk_token_size": 256}, "llm_id": "private-model", "table_column_roles": {}, "field_map": {}, "table_column_overrides": {}, "image_context_size": 0}
    assert document_pipeline_dsl(canvas, config, None)["components"]["chunker"]["obj"]["params"]["chunk_token_size"] == 256
    assert not caplog.messages

    config.update({"Parser:removed": {"secret": "private-parameter"}, "private-key": False})
    assert document_pipeline_dsl(canvas, config, None)["components"]["chunker"]["obj"]["params"]["chunk_token_size"] == 256
    assert caplog.messages == ["Ignoring 2 parser configuration keys absent from the pipeline"]
    assert "removed" not in caplog.text and "private" not in caplog.text


def test_graph_sees_replacement_before_parameter_validation_and_never_mutates_source() -> None:
    dsl = definition()
    defaults = dsl["components"]["Parser"]["obj"]["params"]["setups"]
    defaults["pdf"] = {"output_format": "invalid", "remove_toc": True}
    original = copy.deepcopy(dsl)
    config: dict[str, Any] = {"Parser": {"pdf": {"output_format": "json"}}, "TokenChunker": {"chunk_token_size": 321}}
    effective = document_pipeline_dsl(dsl, config, None)
    pipeline = Pipeline(effective)
    try:
        parser = pipeline.get_component_obj("Parser")._param
        assert parser.setups["pdf"]["output_format"] == "json" and not parser.setups["pdf"].get("remove_toc")
        assert parser.setups["text&code"]["suffix"] == ["txt"]
        assert pipeline.get_component_obj("TokenChunker")._param.chunk_token_size == 321
        assert dsl == original
        assert "custom_header" not in effective["components"]["Parser"]["obj"]["params"]
    finally:
        pipeline._thread_pool.shutdown(wait=True)


def test_run_seeds_only_unset_extractor_and_never_rewrites_foreign_nodes() -> None:
    dsl = {"components": {key: {"obj": {"component_name": "Extractor", "params": {"llm_id": value}}} for key, value in (("E", ""), ("named", "selected"))}}
    run = document_pipeline_dsl(dsl, {"E": {"auto_questions": 0}, "other": {"llm_id": "alien"}}, "tenant")
    assert run["components"]["E"]["obj"]["params"] == {"auto_questions": 0, "llm_id": "tenant"}
    assert run["components"]["named"]["obj"]["params"]["llm_id"] == "selected"
    assert "other" not in run["components"]
    assert dsl["components"]["E"]["obj"]["params"]["llm_id"] == ""


@pytest.mark.parametrize("invalid", [{"File": {}}, {"Parser": {"outputs": {}}}, {"Parser": []}])
def test_worker_rejects_invalid_document_nodes(invalid: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="Invalid dataset parameters"):
        document_pipeline_dsl(definition(), invalid, None)


def test_table_discovery_and_flat_document_column_roles_do_not_change_the_template() -> None:
    dsl = json.loads((Path(__file__).parents[2] / "agent/templates/ingestion_pipeline_table.json").read_text())["dsl"]
    chunks = [{"chunk_data": {"key": "A", "other": "B"}}, {"chunk_data": {"key": False, "other": "B"}}]
    assert pipeline_table_metadata(dsl, "cities.TSV", chunks) == {"key": ["A", False], "other": ["B"]}
    assert pipeline_table_metadata(dsl, "cities.xlsx", []) == {}
    assert pipeline_table_metadata(dsl, "cities.pdf", chunks) is None
    config = {"table_column_mode": "manual", "table_column_roles": {"key": "indexing", "other": "metadata"}}
    local = document_pipeline_dsl(dsl, config, None)
    assert pipeline_table_metadata(local, "cities.csv", chunks) == {"other": ["B"]}
    assert pipeline_table_metadata(dsl, "cities.csv", chunks) == {"key": ["A", False], "other": ["B"]}
    assert pipeline_table_metadata(definition(), "cities.tsv", chunks) is None


@pytest.mark.parametrize("method", ["TCADP", "  tcadp parser "])
def test_external_spreadsheet_does_not_own_row_metadata(method: str) -> None:
    sheet = {"parse_method": method, "output_format": "json", "column_mode": "auto"}
    dsl = {"components": {"P": {"obj": {"component_name": "Parser", "params": {"spreadsheet": sheet}}}}}
    projected = document_pipeline_dsl(dsl, {"table_column_mode": "manual"}, None)
    assert projected == dsl
    assert pipeline_table_metadata(projected, "example.xlsx", [{"chunk_data": {"a": 1}}]) is None


@pytest.mark.parametrize("consumer", ["TableChunker", "QAChunker", "TokenChunker"])
def test_html_input_only_converts_for_table_rows(consumer: str) -> None:
    sheet = {"parse_method": "DeepDOC", "output_format": "html"}
    dsl = {
        "components": {
            "P": {"obj": {"component_name": "Parser", "params": {"setups": {"spreadsheet": sheet}}}, "downstream": ["sink"]},
            "sink": {"obj": {"component_name": consumer, "params": {}}},
        }
    }
    assert document_pipeline_dsl(dsl, None, None) == dsl
    config = {"table_column_mode": "manual", "table_column_roles": {"name": "indexing", "id": "metadata"}}
    effective = document_pipeline_dsl(dsl, config, None)
    assert sheet == {"parse_method": "DeepDOC", "output_format": "html"}
    if consumer != "TableChunker":
        assert effective == dsl
        return
    saved = effective["components"]["P"]["obj"]["params"]["setups"]["spreadsheet"]
    assert saved["output_format"] == "json" and saved["column_roles"] == config["table_column_roles"]
    assert pipeline_table_metadata(effective, "rows.tsv", [{"chunk_data": {"name": "visible", "id": "private"}}]) == {"id": ["private"]}
    assert document_pipeline_dsl(effective, None, None) == effective
    sheet["column_mode"] = "auto"
    assert pipeline_table_metadata(document_pipeline_dsl(dsl, None, None), "rows.tsv", []) == {}
    dsl["components"]["P"]["downstream"].append("other")
    assert document_pipeline_dsl(dsl, config, None) == dsl


def test_legacy_document_setup_replaces_a_direct_canvas_family() -> None:
    dsl = {"components": {"P": {"obj": {"component_name": "Parser", "params": {"pdf": {"parse_method": "deepdoc", "output_format": "json"}}}}}}
    override = {"P": {"setups": {"pdf": {"output_format": "markdown"}}}}
    effective = document_pipeline_dsl(dsl, override, None)
    assert effective["components"]["P"]["obj"]["params"] == {"pdf": {"output_format": "markdown"}}
    override["P"]["pdf"] = {"remove_toc": False}
    assert document_pipeline_dsl(dsl, override, None)["components"]["P"]["obj"]["params"] == {"pdf": {"remove_toc": False}}
    assert dsl["components"]["P"]["obj"]["params"]["pdf"]["parse_method"] == "deepdoc"
    with pytest.raises(ValueError):
        document_pipeline_dsl(dsl, {"P": {"setups": {"outputs": {}}}}, None)


@pytest.mark.parametrize(("key", "value"), [("auto_tags", -1), ("auto_tags", 1.5), ("auto_tags", True), ("auto_tags", "1"), ("auto_tags", None), ("tag_file_id", 1)])
def test_extractor_rejects_invalid_tag_parameters(key: str, value: Any) -> None:
    from core.flow.extractor.extractor import ExtractorParam

    params = ExtractorParam()
    params.check()
    assert (params.auto_tags, params.tag_file_id) == (0, "")
    setattr(params, key, value)
    with pytest.raises(ValueError, match=key):
        params.check()


def test_extractor_tag_pipeline_snapshot_accepts_explicit_zero() -> None:
    original = {"components": {"E": {"obj": {"component_name": "Extractor", "params": {"auto_tags": 2, "tag_file_id": "saved"}}}}}
    run = document_pipeline_dsl(original, {"E": {"auto_tags": 0}}, None)
    assert run["components"]["E"]["obj"]["params"] == {"auto_tags": 0, "tag_file_id": "saved"}
    assert original["components"]["E"]["obj"]["params"]["auto_tags"] == 2


def document() -> Document:
    return Document(
        id="doc",
        kb_id="kb",
        parser_id="naive",
        name="doc.txt",
        location="doc.txt",
        type="doc",
        progress=1,
        chunk_num=2,
        token_num=0,
        parser_config={"raptor": {"use_raptor": True, "future": None}, "unknown": [0]},
    )


FLOW = "a" * 32


def selected_graph() -> dict[str, Any]:
    graph = json.loads(json.dumps(definition()).replace('"Parser"', '"read"').replace('"TokenChunker"', '"split"'))
    graph["components"]["read"]["obj"]["component_name"] = "Parser"
    graph["components"]["split"]["obj"]["component_name"] = "TokenChunker"
    return graph


def edit(doc: Any, graph: dict[str, Any], payload: dict[str, Any], *, inherited: dict[str, Any] | None = None) -> Any:
    kb = Knowledgebase(id="kb", tenant_id="owner", pipeline_id=FLOW if inherited else None, parser_config=inherited or {})
    source = UserCanvas(id=FLOW, user_id="owner", canvas_category="dataflow_canvas", dsl={"dsl": graph})

    class CanvasReader(Session):
        def scalar(self, statement: Any) -> Any:
            return source if statement.column_descriptions[0]["entity"] is UserCanvas else None

    with CanvasReader() as db:
        return prepare_document_update(db, doc, kb, DocumentUpdatePatch.model_validate(payload), "owner")


@pytest.mark.parametrize("stored", [None, {}, {"suffix": ["csv"]}])
def test_sparse_document_node_patch_preserves_runtime_families_and_globals(stored: dict[str, Any] | None) -> None:
    doc = document()
    doc.pipeline_id = FLOW
    if stored is not None:
        doc.parser_config["read"] = {"setups": {"text&code": stored}}
    doc.parser_config["split"] = {"children_delimiters": ["!!"], "chunk_token_size": 100}
    graph = selected_graph()
    changes = {"read": {"text&code": {"output_format": "json"}}, "split": {"overlap": 0, "drop_empty": False, "children_delimiters": []}, "raptor": {"do_raptor": False}}
    before = copy.deepcopy((graph, doc.parser_config, changes))
    plan = edit(doc, graph, {"parser_config": changes})
    assert not plan.reset
    assert (graph, doc.parser_config, changes) == before
    config = plan.values["parser_config"]
    effective = document_pipeline_dsl(graph, config, None)
    family = {"output_format": "json", **({"suffix": ["txt"]} if stored is None else stored)}
    assert config["read"] == {"text&code": family}
    assert effective["components"]["read"]["obj"]["params"]["text&code"] == family
    assert config["split"] == {"chunk_token_size": 100, **changes["split"]}
    assert config["raptor"] == {"use_raptor": True, "future": None, "do_raptor": False}
    assert config["unknown"] == [0]


def test_switch_removes_old_node_ids_before_inheritance_and_explicit_override() -> None:
    doc = document()
    doc.pipeline_id = "b" * 32
    doc.parser_config["read"] = {"text&code": {"suffix": ["old"]}}
    inherited = {"read": {"text&code": {"suffix": ["new"]}}, "split": {"chunk_token_size": 80}}
    changes = {"read": {"setups": {"text&code": {"output_format": "json"}}}, "split": {"chunk_token_size": 12}}
    result = edit(doc, selected_graph(), {"pipeline_id": FLOW, "parser_config": changes}, inherited=inherited)
    assert result.reset and result.values["pipeline_id"] == FLOW
    assert result.values["parser_config"]["read"] == {"text&code": {"suffix": ["new"], "output_format": "json"}}
    assert result.values["parser_config"]["split"] == {"chunk_token_size": 12}
    assert inherited["split"]["chunk_token_size"] == 80


@pytest.mark.parametrize(
    "bad",
    [
        {"unknown:id": {"value": 7}},
        {"missing": {"value": 7}},
        {"read": {"setups": {"outputs": {}}}},
        {"read": {"missing": {"key": False}}},
        {"split": {"unknown": False}},
        {"split": {"inputs": {"input": "evil"}}},
        {"split": {"chunk_token_size": 0}},
        {"split": {"timeout": -1}},
        {"split": {"_is_raw_conf": False}},
        {"read": {"text&code": {"output_format": "invalid"}}},
    ],
)
def test_pipeline_patch_rejects_fields_outside_the_authorized_definition(bad: dict[str, Any]) -> None:
    with pytest.raises(DocumentUpdateError):
        edit(document(), selected_graph(), {"pipeline_id": FLOW, "parser_config": bad})
    with pytest.raises(DocumentUpdateError):
        edit(document(), selected_graph(), {"parser_config": bad})


@pytest.mark.parametrize("config", [{"File": {"name": "fake"}}, {"split": {"outputs": {}}}, {"ext": {"x": 1}}, {"field_map": {"x": 1}}, {"split": []}, {"split": {}}, {"raptor": {"future": True}}])
def test_document_node_keys_do_not_relax_global_schema(config: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        DocumentUpdatePatch.model_validate({"pipeline_id": FLOW, "parser_config": config})


def test_page_overrides_normalize_without_mutating_source_or_legacy_task_slices() -> None:
    from api.utils.document_pipeline_validation import merge_pipeline_parameters, pipeline_defaults

    graph = definition()
    setups = graph["components"]["Parser"]["obj"]["params"]["setups"]
    setups["pdf"] = {"pages": [[3, 4], [1, 2]], "output_format": "json"}
    untouched = copy.deepcopy(graph)
    previous = pipeline_defaults(graph)
    assert previous["Parser"]["pdf"]["pages"] == [[1, 4]]
    patch = {"Parser": {"pdf": {"pages": [[4, 4], [1, 2]]}, "doc": {"pages": [[3, 7], [1, 3]]}}, "pages": [[1, 2], [2, 4]]}
    config = merge_pipeline_parameters(graph, patch, previous)
    assert config["pages"] == patch["pages"] and config["Parser"]["doc"]["pages"] == [[1, 7]]
    assert config["Parser"]["pdf"] == {"pages": [[1, 2], [4, 4]], "output_format": "json"}
    assert merge_pipeline_parameters(graph, {"Parser": {"pdf": {"pages": []}}}, config)["Parser"]["pdf"]["pages"] == []
    with pytest.raises(ValueError, match="pages"):
        merge_pipeline_parameters(graph, {"Parser": {"pdf": {"pages": [[1, 2], [0, 1]]}}}, previous)
    assert graph == untouched and previous["Parser"]["pdf"]["pages"] == [[1, 4]]
