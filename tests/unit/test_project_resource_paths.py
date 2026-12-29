import io
import os
import subprocess
import sys
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from common import file_utils, token_utils
from common.tokenizer_vocab import CACHE_NAME, VOCAB_NAME, VOCAB_URL, read_vocabulary
from scripts import provision_tokenizer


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


@pytest.fixture
def vocabulary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> bytes:
    data = read_vocabulary()[1]
    for name in ("TIKTOKEN_CACHE_DIR", "DATA_GYM_CACHE_DIR", "RAG_PROJECT_BASE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RAG_DEPLOY_BASE", str(tmp_path))
    return data


def test_provision_requires_opt_in_and_publishes_once(vocabulary: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = Path(provision_tokenizer.__file__)
    missing = subprocess.run([sys.executable, "-B", str(script)], cwd=tmp_path, capture_output=True, text=True)
    assert missing.returncode != 0 and str(tmp_path / CACHE_NAME) in missing.stderr and "--download" in missing.stderr
    assert not list(tmp_path.iterdir())

    def fetch(url: str, *, timeout: int) -> io.BytesIO:
        assert url == VOCAB_URL and timeout > 0
        return io.BytesIO(vocabulary)

    monkeypatch.setattr(provision_tokenizer.urllib.request, "urlopen", fetch)
    cache = tmp_path / "cache"
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(cache))
    target = cache / CACHE_NAME
    with ThreadPoolExecutor(max_workers=5) as workers:
        assert list(workers.map(lambda _: provision_tokenizer.provision(download=True), range(10))) == [target] * 10
    assert list(cache.iterdir()) == [target] and target.read_bytes() == vocabulary
    original = target.stat()
    monkeypatch.setattr(provision_tokenizer.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("unexpected download"))
    assert provision_tokenizer.provision(download=True) == target
    assert target.stat().st_ino == original.st_ino and target.stat().st_mtime_ns == original.st_mtime_ns
    ready = subprocess.run([sys.executable, "-B", str(script)], cwd=tmp_path, capture_output=True, text=True, check=True)
    assert str(target) in ready.stdout


def test_provision_never_publishes_a_partial_table(vocabulary: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupted(url: str, *, timeout: int) -> io.BytesIO:
        raise urllib.error.URLError("interrupted")

    monkeypatch.setattr(provision_tokenizer.urllib.request, "urlopen", interrupted)
    with pytest.raises(urllib.error.URLError, match="interrupted"):
        provision_tokenizer.provision(download=True)
    monkeypatch.setattr(provision_tokenizer.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(vocabulary[:42]))
    with pytest.raises(ValueError, match="SHA-256"):
        provision_tokenizer.provision(download=True)
    assert not list(tmp_path.iterdir())
    target = tmp_path / CACHE_NAME
    target.write_bytes(b"corrupt")
    (tmp_path / VOCAB_NAME).write_bytes(vocabulary)
    monkeypatch.setattr(provision_tokenizer.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("unexpected download"))
    with pytest.raises(ValueError, match=CACHE_NAME):
        provision_tokenizer.provision(download=True)
    assert target.read_bytes() == b"corrupt"
