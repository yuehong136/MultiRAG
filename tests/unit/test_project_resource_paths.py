import io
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


def test_read_only_vocabulary_precedence(vocabulary: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, first, second = (tmp_path / name for name in ("project", "cache", "gym"))
    monkeypatch.setenv("RAG_PROJECT_BASE", str(app))
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(first))
    monkeypatch.setenv("DATA_GYM_CACHE_DIR", str(second))
    for candidate in (app / "ragflow_deps" / VOCAB_NAME, app / VOCAB_NAME, app / CACHE_NAME, second / CACHE_NAME, first / CACHE_NAME):
        candidate.parent.mkdir(exist_ok=True, parents=True)
        candidate.write_bytes(vocabulary)
        assert read_vocabulary() == (candidate, vocabulary)
    preferred = first / CACHE_NAME
    for broken in (b"", b"YQ== 0\n", b"not the vocabulary"):
        preferred.write_bytes(broken)
        with pytest.raises(ValueError, match=CACHE_NAME):
            token_utils._cl100k_encoder()
        assert preferred.read_bytes() == broken
    preferred.unlink()
    preferred.mkdir()
    with pytest.raises(OSError, match=CACHE_NAME):
        read_vocabulary()


def test_offline_startup_is_read_only(vocabulary: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = """
import sys
def block_network(event, args):
    if event in {"socket.connect", "socket.getaddrinfo"}:
        raise AssertionError("unexpected network access")
sys.addaudithook(block_network)
from common.token_utils import encoder
print(encoder.encode("hello world"))
"""

    def startup() -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-B", "-c", script], capture_output=True, text=True, timeout=30)

    missing = startup()
    assert missing.returncode != 0 and str(tmp_path / CACHE_NAME) in missing.stderr
    bundled = tmp_path / "ragflow_deps" / VOCAB_NAME
    bundled.parent.mkdir()
    bundled.write_bytes(vocabulary)
    bundled.chmod(0o444)
    with ThreadPoolExecutor(max_workers=3) as workers:
        for result in workers.map(lambda _: startup(), range(3)):
            assert result.returncode == 0, result.stderr
            assert result.stdout.strip() == "[15339, 1917]"
    assert bundled.read_bytes() == vocabulary and not (tmp_path / CACHE_NAME).exists()
    cache = tmp_path / CACHE_NAME
    cache.write_bytes(b"bad")
    broken = startup()
    assert broken.returncode != 0 and "SHA-256" in broken.stderr and str(cache) in broken.stderr
    assert cache.read_bytes() == b"bad"
    cache.write_bytes(vocabulary)
    original = cache.stat().st_mtime_ns
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path))
    assert startup().returncode == 0
    assert cache.read_bytes() == vocabulary and cache.stat().st_mtime_ns == original


def test_offline_encoder_matches_locked_cl100k(vocabulary: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import tiktoken
    from tiktoken import load
    from tiktoken_ext import openai_public

    monkeypatch.setattr(load, "read_file", lambda url: pytest.fail("unexpected network read"))
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path))
    (tmp_path / CACHE_NAME).write_bytes(vocabulary)
    oracle = tiktoken.Encoding(**openai_public.cl100k_base())
    encoder = token_utils._cl100k_encoder()
    assert encoder.special_tokens_set == oracle.special_tokens_set and encoder.n_vocab == oracle.n_vocab
    for special in oracle.special_tokens_set:
        assert encoder.encode(special, allowed_special="all") == oracle.encode(special, allowed_special="all")
    samples = {
        "": 0,
        "hello": 1,
        "hello world": 2,
        "hello, world!": 4,
        "世界": 3,
        "Hello 世界 🌍": 8,
        "RAGFlow": 3,
        "1234567890": 4,
        "a  b": 3,
        "hello\nworld": 3,
        "user@example.com": 3,
        "https://example.com/path?x=1": 9,
        "func main() {}": 4,
        "aaaaaaaaaa": 2,
        "中文字符测试": 4,
        "🚀🔥": 6,
        "state-of-the-art": 4,
        '"quoted"': 3,
        "The quick brown fox jumps over the lazy dog.": 10,
        "Café naïve résumé": 8,
        "x² + y² = z²": 8,
        "混合 English 和 中文 的 sentence。": 10,
        "tokenization is the process of splitting text into tokens": 10,
        "人工智能正在改变世界，这是毫无疑问的事实。": 25,
        "SELECT * FROM users WHERE id = 1;": 10,
        "こんにちは世界": 4,
        "안녕하세요": 5,
    }
    for text, count in samples.items():
        assert encoder.encode(text) == oracle.encode(text)
        assert token_utils.num_tokens_from_string(text) == count, text
    for text in ("12345 \r\n next\n\n", "IT'S  βé\u0301 🚀  abc", "\t\nx\r\nend  "):
        assert encoder.encode(text) == oracle.encode(text)
