"""Exercise the multipart boundary without a model download or external service."""

from io import BytesIO
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from deepdoc.server import deepdoc_server as server
from deepdoc.server.adapters.dla_adapter import DLAAdapter
from deepdoc.server.adapters.tsr_adapter import TSRAdapter


def test_service_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []

    class Models:
        def __init__(self) -> None:
            events.append("loaded")

        def close(self) -> None:
            events.append("closed")

        def predict(self, task: str, image: Image.Image) -> dict[str, Any]:
            events.append(task)
            assert image.mode == "RGB" and image.size == (7, 4)
            return {"output": [[[]]]} if task in ("det", "rec") else {"bboxes": []}

    monkeypatch.setattr(server, "Models", Models)
    payload = BytesIO()
    Image.new("L", (7, 4)).save(payload, "PNG")
    files = {"request": ("page.png", payload.getvalue(), "image/png")}
    with TestClient(server.app) as client:
        assert client.get("/health").text == "ok"
        assert client.get("/model").json()["model"] == "oss"
        for task in ("dla", "tsr"):
            assert client.post(f"/predict/{task}", files=files).json() == {"bboxes": []}
        for operator in ("det", "rec"):
            assert client.post("/predict/ocr", files=files, data={"operator": operator}).json() == {"output": [[[]]]}
        assert client.post("/predict/ocr", files=files, data={"operator": "invalid"}).status_code == 422
        assert client.post("/predict/dla", files={"request": b"invalid"}).status_code == 400
        monkeypatch.setattr(server, "MAX_PIXELS", 20)
        assert client.post("/predict/tsr", files=files).status_code == 413
        monkeypatch.setattr(server, "MAX_BYTES", 5)
        assert client.post("/predict/dla", files=files).status_code == 413
    assert events == ["loaded", "dla", "tsr", "det", "rec", "closed"]


def test_model_labels_and_clipping(monkeypatch: pytest.MonkeyPatch) -> None:
    class Layout:
        def forward(self, *_args: Any, **_kwargs: Any) -> list[list[dict[str, Any]]]:
            return [[{"type": "Equation", "bbox": [-3, 2, 15, 6], "score": 0.7}]]

    layout = DLAAdapter()
    tsr = TSRAdapter()
    monkeypatch.setattr(layout, "_layouter", Layout())
    monkeypatch.setattr(tsr, "_tsr", lambda *_args, **_kwargs: [[{"label": "table column", "x0": 2, "top": -4, "x1": 5, "bottom": 11, "score": 0.8}]])
    img = Image.new("RGB", (10, 10))
    regions = layout(img)
    cells = tsr(img)
    assert regions == [[0, 2, 10, 6, 0.7, 8]]
    assert cells == [[2, 0, 5, 10, 0.8, 1]]
    assert all(isinstance(value, float) for row in regions + cells for value in row)
