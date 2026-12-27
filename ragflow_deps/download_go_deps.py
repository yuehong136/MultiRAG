#!/usr/bin/env python3
"""Prepare Linux Stagehand binaries and native archives without loading Python models.

Run from the project root with ``uv run python ragflow_deps/download_go_deps.py``.
"""

import argparse
import sys
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory

if __package__:
    from . import download_deps
else:
    import download_deps


def get_urls(use_china_mirrors: bool = False) -> list[tuple[str, str, str]]:
    prefix = "https://gh-proxy.com/" if use_china_mirrors else ""
    urls = []
    for arch in ("x64", "arm64"):
        filename = f"stagehand-server-v3-linux-{arch}"
        urls.append((f"{prefix}{download_deps.STAGEHAND_RELEASE}/{filename}", filename, download_deps.ARTIFACT_SHA256[filename]))
    for name, (url, digest, _) in download_deps.GO_NATIVE_LINUX_AMD64.items():
        filename = "office_oxide-linux-x86_64.tar.gz" if name == "office_oxide" else url.rsplit("/", 1)[-1]
        urls.append((prefix + url, filename, digest))
    return urls


def download_with_progress(url: str, filename: Path, digest: str) -> None:
    if filename.is_file() and download_deps.calculate_sha256(filename) == digest:
        return

    def report(blocks: int, block_size: int, total: int) -> None:
        if sys.stdout.isatty() and total > 0:
            print(f"\r{filename.name} {min(1, blocks * block_size / total):.1%}", end="", flush=True)

    print(f"Downloading {filename.name}")
    with TemporaryDirectory(dir=filename.parent) as tmp:
        archive = Path(tmp) / filename.name
        urllib.request.urlretrieve(url, archive, reporthook=report)
        if download_deps.calculate_sha256(archive) != digest:
            raise RuntimeError(f"SHA256 mismatch for {filename.name}")
        archive.replace(filename)
    if sys.stdout.isatty():
        print()


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--china-mirrors", action="store_true", help="Use China-accessible mirrors")
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parent
    urls = get_urls(args.china_mirrors)
    for url, filename, digest in urls:
        download_with_progress(url, root / filename, digest)
    archives = {name: root / item[1] for name, item in zip(download_deps.GO_NATIVE_LINUX_AMD64, urls[2:], strict=True)}
    download_deps.download_go_native(Path.home() / "multirag-native-libs", archives=archives)


if __name__ == "__main__":
    main()
