"""Verify the offline vocabulary. Only explicit dependency setup may download it."""

import argparse
import os
import sys
import urllib.request
from pathlib import Path
from tempfile import NamedTemporaryFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.tokenizer_vocab import VOCAB_URL, read_vocabulary, validate_vocabulary, vocabulary_paths


def provision(*, download: bool = False) -> Path:
    try:
        return read_vocabulary()[0]
    except FileNotFoundError:
        if not download:
            raise
    # A deployment may mount a read-only project and supply a writable cache.
    target = vocabulary_paths()[0]
    with urllib.request.urlopen(VOCAB_URL, timeout=60) as response:
        content = response.read(2 * 1024 * 1024)
    validate_vocabulary(content, VOCAB_URL)
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, delete_on_close=False) as temporary:
        temporary.write(content)
        temporary.close()
        try:
            os.link(temporary.name, target)
        except FileExistsError:
            # Another installer won the race. Validate exactly what will be used.
            pass
    return read_vocabulary()[0]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download", action="store_true", help="Fetch cl100k_base only when all local sources are missing.")
    args = parser.parse_args()
    try:
        source = provision(download=args.download)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(f"Verified cl100k_base at {source}")


if __name__ == "__main__":
    main()
