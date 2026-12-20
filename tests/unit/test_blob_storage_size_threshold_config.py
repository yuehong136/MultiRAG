"""Connector thresholds are set in bytes when the process loads the config."""

from runpy import run_path

import pytest

from common.data_source import config


@pytest.mark.parametrize(("value", "expected"), [(None, 20 * 1024 * 1024), ("52428800", 50 * 1024 * 1024), ("0", 0)])
def test_blob_storage_size_threshold(monkeypatch: pytest.MonkeyPatch, value: str | None, expected: int) -> None:
    if value is None:
        monkeypatch.delenv("BLOB_STORAGE_SIZE_THRESHOLD", raising=False)
    else:
        monkeypatch.setenv("BLOB_STORAGE_SIZE_THRESHOLD", value)
    assert run_path(config.__file__)["BLOB_STORAGE_SIZE_THRESHOLD"] == expected


@pytest.mark.parametrize("value", ["20MB", ""])
def test_invalid_blob_storage_size_threshold(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("BLOB_STORAGE_SIZE_THRESHOLD", value)
    with pytest.raises(ValueError, match="BLOB_STORAGE_SIZE_THRESHOLD must be an integer number of bytes"):
        run_path(config.__file__)
