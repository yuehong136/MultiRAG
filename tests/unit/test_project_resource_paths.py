import os
from pathlib import Path

import pytest

from common import file_utils, token_utils


def test_base_directory_observes_overrides_and_caches_only_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("RAG_PROJECT_BASE", raising=False)
    monkeypatch.delenv("RAG_DEPLOY_BASE", raising=False)
    monkeypatch.setattr(file_utils, "PROJECT_BASE", None)
    default = file_utils.get_project_base_directory()
    assert Path(default) == Path(__file__).resolve().parents[2]
    monkeypatch.setattr(file_utils, "_default_project_base_directory", lambda: pytest.fail("fallback not cached"))
    monkeypatch.setenv("RAG_DEPLOY_BASE", str(tmp_path))
    assert file_utils.get_project_base_directory("model") == str(tmp_path / "model")
    monkeypatch.setenv("RAG_PROJECT_BASE", str(tmp_path / "app"))
    assert file_utils.get_project_base_directory("model") == str(tmp_path / "app" / "model")
    monkeypatch.setenv("RAG_PROJECT_BASE", "")
    monkeypatch.delenv("RAG_DEPLOY_BASE")
    assert file_utils.get_project_base_directory() == default


def test_offline_vocabulary_matches_tiktoken_and_preserves_existing_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from tiktoken import load

    monkeypatch.setenv("RAG_PROJECT_BASE", str(tmp_path))
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", "previous")
    monkeypatch.setattr(load, "read_file", lambda url: pytest.fail("unexpected network read"))
    bundled = tmp_path / "ragflow_deps" / "cl100k_base.tiktoken"
    bundled.parent.mkdir()
    bundled.write_bytes(b"YQ== 0\n")
    assert token_utils._ensure_tiktoken_cache() == str(tmp_path)
    assert os.environ["TIKTOKEN_CACHE_DIR"] == str(tmp_path)
    bundled.write_bytes(b"replacement")
    token_utils._ensure_tiktoken_cache()
    assert load.load_tiktoken_bpe("https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken") == {b"a": 0}
    assert len(list(tmp_path.iterdir())) == 2
