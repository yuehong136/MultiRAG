from typing import Any

import numpy as np
import pytest

from deepdoc.vision.inference_cache import InferenceCache
from deepdoc.vision.ocr import OCR
from deepdoc.vision.recognizer import Recognizer


def test_prediction_isolation_ttl_and_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [0.0]
    monkeypatch.setattr("deepdoc.vision.inference_cache.time", type("Clock", (), {"monotonic": lambda: clock[0]}))
    calls = []
    cache = InferenceCache(capacity=1, ttl=30.0)
    page = np.zeros((3, 4), dtype=np.uint8)

    def infer() -> list[dict[str, Any]]:
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeError("model failed")
        return [{"bbox": [len(calls)]}]

    with pytest.raises(RuntimeError):
        cache.predict("DLA", [page], infer)
    cache.predict("DLA", [page], infer)[0]["bbox"].append(99)
    assert cache.predict("DLA", [page.copy()], infer) == [{"bbox": [2]}]
    clock[0] += 31
    assert cache.predict("DLA", [page], infer) == [{"bbox": [3]}]
    assert cache.predict("TSR", [page], infer) == [{"bbox": [4]}]
    assert cache.predict("DLA", [page], infer) == [{"bbox": [5]}]
    assert cache.predict("DLA", [page.T], infer) == [{"bbox": [6]}]
    assert InferenceCache().predict("DLA", [page.T], infer) == [{"bbox": [7]}]


def test_vision_entrypoints_reuse_model_local_predictions(monkeypatch: pytest.MonkeyPatch) -> None:
    page = np.zeros((4, 5, 3), dtype=np.uint8)
    ocr = OCR.__new__(OCR)
    ocr._cache = InferenceCache()
    seen = []

    def detector(image: np.ndarray) -> tuple[np.ndarray, float]:
        seen.append("detect")
        return np.zeros((1, 4, 2)), 0.0

    def recognize(images: list[np.ndarray]) -> tuple[list[tuple[str, float]], float]:
        seen.append("recognize")
        return [("ok", 0.9)], 0.0

    def regions(*args: Any) -> list[list[dict[str, Any]]]:
        seen.append("regions")
        return [[{"type": "text"}]]

    ocr.text_detector = [detector]
    ocr.text_recognizer = [recognize]
    ocr.drop_score = 0.5
    model = Recognizer.__new__(Recognizer)
    model._cache = InferenceCache()
    monkeypatch.setattr(model, "_predict_regions", regions)
    for _ in range(2):
        assert len(list(ocr.detect(page))) == 1
        assert ocr.recognize_batch([page]) == ["ok"]
        assert model([page]) == [[{"type": "text"}]]
    assert seen == ["detect", "recognize", "regions"]
    model([page], thr=0.9)
    page[0, 0] = 1
    model([page])
    assert seen[-3:] == ["regions"] * 3
