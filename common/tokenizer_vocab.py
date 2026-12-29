"""Shared cl100k resource policy for the application and dependency setup."""

import hashlib
import os
from pathlib import Path

from common.file_utils import get_project_base_directory

VOCAB_URL = "https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken"
CACHE_NAME = hashlib.sha1(VOCAB_URL.encode(), usedforsecurity=False).hexdigest()
VOCAB_SHA256 = "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"
VOCAB_NAME = "cl100k_base.tiktoken"


def vocabulary_paths() -> list[Path]:
    root = Path(get_project_base_directory())
    candidates = [Path(directory, CACHE_NAME) for name in ("TIKTOKEN_CACHE_DIR", "DATA_GYM_CACHE_DIR") if (directory := os.getenv(name))]
    candidates += [root / CACHE_NAME, root / VOCAB_NAME, root / "ragflow_deps" / VOCAB_NAME]
    return list(dict.fromkeys(path.absolute() for path in candidates))


def validate_vocabulary(data: bytes, source: str) -> None:
    if hashlib.sha256(data).hexdigest() != VOCAB_SHA256:
        raise ValueError(f"cl100k_base SHA-256 mismatch in {source}")


def read_vocabulary() -> tuple[Path, bytes]:
    paths = vocabulary_paths()
    for path in paths:
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        if not path.is_file():
            raise OSError(f"Expected a regular cl100k_base file at {path}")
        data = path.read_bytes()
        validate_vocabulary(data, str(path))
        return path, data
    raise FileNotFoundError(f"Missing cl100k_base. Set TIKTOKEN_CACHE_DIR or run scripts/provision_tokenizer.py --download. Checked {', '.join(map(str, paths))}")
