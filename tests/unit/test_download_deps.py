import hashlib
from pathlib import Path

import pytest

from ragflow_deps import download_deps


def test_get_urls_pin_expected_uv_release() -> None:
    urls = download_deps.get_urls(use_china_mirrors=True)

    uv_urls = [url for url in urls if isinstance(url, str) and "/uv-" in url]
    assert uv_urls == [
        f"{download_deps.UV_RELEASE_BASE_URL}/uv-x86_64-unknown-linux-gnu.tar.gz",
        f"{download_deps.UV_RELEASE_BASE_URL}/uv-aarch64-unknown-linux-gnu.tar.gz",
    ]


def test_download_file_replaces_invalid_cached_uv(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    filename = "uv-x86_64-unknown-linux-gnu.tar.gz"
    expected_content = b"pinned uv test archive"
    expected_sha256 = hashlib.sha256(expected_content).hexdigest()
    monkeypatch.setitem(download_deps.ARTIFACT_SHA256, filename, expected_sha256)
    monkeypatch.chdir(tmp_path)
    Path(filename).write_bytes(b"stale uv archive")

    def fake_urlretrieve(url: str, output: str | Path) -> tuple[str, None]:
        assert url == "https://example.test/uv.tar.gz"
        Path(output).write_bytes(expected_content)
        return str(output), None

    monkeypatch.setattr(download_deps.urllib.request, "urlretrieve", fake_urlretrieve)

    download_deps.download_file("https://example.test/uv.tar.gz", filename)

    assert Path(filename).read_bytes() == expected_content


def test_runtime_models_are_not_build_resources() -> None:
    assert set(download_deps.BUILD_RESOURCE_REPOSITORIES).isdisjoint(
        download_deps.RUNTIME_MODEL_REPOSITORIES,
    )


def test_download_runtime_models_uses_mount_ready_flat_layout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    downloads: list[tuple[str, Path]] = []

    def fake_download_model(repository_id: str, local_directory: Path) -> None:
        downloads.append((repository_id, local_directory))

    monkeypatch.setattr(download_deps, "download_model", fake_download_model)

    download_deps.download_runtime_models(tmp_path)

    assert downloads == [(repository_id, tmp_path / repository_id.rsplit("/", maxsplit=1)[-1]) for repository_id in download_deps.RUNTIME_MODEL_REPOSITORIES]


def test_model_dir_stays_relative_to_caller(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    downloads: list[Path] = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(download_deps, "download_runtime_models", downloads.append)

    download_deps.main(["--runtime-models-only", "--runtime-model-dir", "models"])

    assert downloads == [tmp_path / "models"]


def test_native_only_keeps_prepared_libraries_and_rejects_bad_archives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import tarfile

    library = tmp_path / "lib.a"
    library.write_bytes(b"archive fixture")
    archive = tmp_path / "test.tar"
    with tarfile.open(archive, "w") as bundle:
        bundle.add(library, arcname="lib/lib.a")
    cache = tmp_path / "native"
    calls: list[str] = []

    def retrieve(url: str, target: Path) -> None:
        calls.append(url)
        target.write_bytes(archive.read_bytes())

    monkeypatch.setattr(download_deps.urllib.request, "urlretrieve", retrieve)
    url = "https://example.test/archive"
    monkeypatch.setattr(download_deps, "GO_NATIVE_LINUX_AMD64", {"test": (url, "invalid", ("lib/lib.a",))})
    command = ["--go-native-linux-amd64", str(cache)]
    with pytest.raises(RuntimeError, match="SHA256 mismatch"):
        download_deps.main(command)
    assert not list(cache.iterdir())
    monkeypatch.setattr(download_deps, "GO_NATIVE_LINUX_AMD64", {"test": (url, download_deps.calculate_sha256(archive), ("lib/lib.a",))})
    download_deps.main(command)
    download_deps.main(command)
    assert calls == [url, url]
    assert (cache / "test/lib/lib.a").read_bytes() == library.read_bytes()
    (cache / "test/lib/lib.a").unlink()
    with pytest.raises(RuntimeError, match="Incomplete native installation"):
        download_deps.main(command)


def test_go_native_component_downloads_only_the_requested_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def retrieve(url: str, target: Path) -> None:
        assert url == download_deps.GO_NATIVE_LINUX_AMD64["office_oxide"][0]
        target.write_bytes(b"wrong digest")

    monkeypatch.setattr(download_deps.urllib.request, "urlretrieve", retrieve)
    component = ["--go-native-component", "office_oxide"]
    with pytest.raises(SystemExit):
        download_deps.main(component)
    with pytest.raises(SystemExit):
        download_deps.main(["--go-native-linux-amd64", str(tmp_path), "--go-native-component", "unknown"])
    with pytest.raises(RuntimeError, match="SHA256 mismatch for office_oxide"):
        download_deps.main(["--go-native-linux-amd64", str(tmp_path), *component])
    assert not list(tmp_path.iterdir())


def test_go_only_downloader_verifies_mirror_and_installs_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import tarfile
    from collections.abc import Callable

    from ragflow_deps import download_go_deps

    original = download_go_deps.get_urls()
    assert len(original) == 5
    assert [name for _, name, _ in original[:2]] == ["stagehand-server-v3-linux-x64", "stagehand-server-v3-linux-arm64"]
    assert download_go_deps.get_urls(True) == [("https://gh-proxy.com/" + url, name, sha) for url, name, sha in original]
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "deps"
    root.mkdir()
    monkeypatch.setattr(download_go_deps, "__file__", str(root / "download_go_deps.py"))
    monkeypatch.chdir(tmp_path)
    binary = tmp_path / "file"
    binary.write_bytes(b"fixture")
    archive = tmp_path / "native.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(binary, arcname="lib/libpdfium.a")
    monkeypatch.setattr(download_deps, "GO_NATIVE_LINUX_AMD64", {"pdfium-static": ("https://example.test/archive.tgz", download_deps.calculate_sha256(archive), ("lib/libpdfium.a",))})
    calls = []

    def retrieve(url: str, target: Path, reporthook: Callable[[int, int, int], None]) -> None:
        calls.append(url)
        reporthook(1, 5, 5)
        target.write_bytes(archive.read_bytes() if url.endswith(".tgz") else binary.read_bytes())

    monkeypatch.setattr(download_go_deps.urllib.request, "urlretrieve", retrieve)
    with pytest.raises(RuntimeError, match="SHA256 mismatch"):
        download_go_deps.main([])
    assert not list(root.iterdir())
    for _, name, _ in original[:2]:
        monkeypatch.setitem(download_deps.ARTIFACT_SHA256, name, download_deps.calculate_sha256(binary))
    download_go_deps.main(["--china-mirrors"])
    download_go_deps.main([])
    assert len(calls) == 4 and all(url.startswith("https://gh-proxy.com/") for url in calls[1:])
    assert (tmp_path / "multirag-native-libs/pdfium-static/lib/libpdfium.a").read_bytes() == binary.read_bytes()
    assert (root / original[0][1]).read_bytes() == binary.read_bytes()


def test_office_archive_matches_go_binding() -> None:
    from ragflow_deps import download_go_deps

    url, digest, _ = download_deps.GO_NATIVE_LINUX_AMD64["office_oxide"]
    module = (Path(__file__).resolve().parents[2] / "go.mod").read_text(encoding="utf-8")
    assert "github.com/yfedoseev/office_oxide/go v0.1.8\n" in module
    assert url.endswith("/office_oxide/releases/download/v0.1.8/native-linux-x86_64.tar.gz")
    assert digest == "88b8a2d966805fd6000a8590aebd8c9c4f5c5ed640c1b9eef6de80383f07fe62"
    for mirror in [False, True]:
        prefix = "https://gh-proxy.com/" if mirror else ""
        assert (prefix + url, "office_oxide-linux-x86_64.tar.gz", digest) in download_go_deps.get_urls(mirror)
