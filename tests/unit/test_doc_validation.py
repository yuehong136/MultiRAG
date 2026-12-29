import pytest
from pydantic import ValidationError

from api.utils.document_parser_mode import resolve_parser_mode
from api.utils.document_update_contract import DocumentUpdatePatch


def test_document_parser_patch_bounds_and_omissions() -> None:
    with pytest.raises(ValidationError) as exc:
        DocumentUpdatePatch.model_validate({"parser_config": {"chunk_token_num": 0}})
    assert "chunk_token_num" in str(exc.value)
    patch = {"parser_config": {"chunk_token_num": 256}}
    assert DocumentUpdatePatch.model_validate(patch).model_dump(exclude_unset=True) == patch


@pytest.mark.parametrize("patch", [{"enabled": 2}, {"token_count": None}, {"progress": None}, {"chunk_count": None}, {"chunk_num": 1}, {"parser_id": "naive"}])
def test_document_patch_rejects_null_and_legacy_inputs(patch: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        DocumentUpdatePatch.model_validate(patch)


@pytest.mark.parametrize(("file_type", "filename", "required"), [("visual", "image.jpg", "picture"), ("doc", "slides.pptx", "presentation")])
def test_file_specific_parser_selection(file_type: str, filename: str, required: str) -> None:
    with pytest.raises(ValueError, match=f"requires the {required} builtin parser"):
        resolve_parser_mode("naive", None, chunk_method="naive", file_type=file_type, filename=filename)
    assert resolve_parser_mode("naive", None, chunk_method=required, file_type=file_type, filename=filename).parser_id == required


def test_uuid_imports_accept_other_versions_but_not_malformed_values() -> None:
    from uuid import UUID, uuid1, uuid4

    from pydantic_core import PydanticCustomError

    from api.utils.validation_utils import validate_uuid1_hex

    for identifier in (uuid1(), uuid4(), UUID("01954212-3456-7abc-9012-1234567890ab")):
        assert validate_uuid1_hex(identifier) == validate_uuid1_hex(str(identifier)) == identifier.hex
    for invalid in ("not-an-id", None, 12):
        with pytest.raises(PydanticCustomError) as exc:
            validate_uuid1_hex(invalid)
        assert exc.value.type == "invalid_uuid_format"
