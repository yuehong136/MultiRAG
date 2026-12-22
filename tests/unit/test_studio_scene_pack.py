"""An untrusted client cannot substitute a file, a take or a different type of package."""

from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import pytest
from pydantic import ValidationError

from api.media import studio_scene_pack as pack
from api.media.studio_protocol import Export, StudioError

KEY = "1" * 32


def test_legacy_export_fingerprints_and_scene_request() -> None:
    old = {"revision_id": KEY, "kind": "package"}
    assert Export.model_validate(old).model_dump() == old
    scene = {"jobs": [KEY], "title": {"name": "岚", "caption": "星引"}}
    assert Export.model_validate({**old, "scenes": scene}).model_dump()["scenes"] == scene
    invalid = [
        {"scenes": scene, "kind": "review"},
        {"exchange": {}, "scenes": scene},
        *[{"scenes": {**scene, "jobs": ids}} for ids in ([], [KEY, KEY], ["/path"], [str(i) * 32 for i in range(9)])],
        {"scenes": {**scene, "python": "print(0)"}},
        {"scenes": {**scene, "title": {"name": "\n", "caption": "bad"}}},
    ]
    for change in invalid:
        with pytest.raises(ValidationError):
            Export.model_validate({**old, **change})


@pytest.mark.parametrize("compression,path", [(ZIP_STORED, "../escape"), (ZIP_DEFLATED, "Scene.blend")])
def test_reject_file_substitution_before_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compression: int, path: str) -> None:
    def restore(_space: str, _ref: dict, dest: Path) -> None:
        with ZipFile(dest, "x", compression=compression) as z:
            for p in sorted(pack.BASE):
                z.writestr(path if p == "Scene.blend" else p, b"example")

    monkeypatch.setattr(pack.storage, "restore", restore)
    take = pack.Take(KEY, KEY, KEY, {}, KEY, {}, {}, {}, KEY)
    with pytest.raises(StudioError, match="invalid_scene_bundle"):
        pack.restore(tmp_path / "S01", "unit", take, "wide")
    assert not (tmp_path / "escape").exists()
