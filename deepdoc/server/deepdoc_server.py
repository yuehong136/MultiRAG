"""Local CPU inference service for the Go PDF parser's multipart protocol."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from threading import Lock
from typing import Any, Literal

import cv2
import numpy as np
from fastapi import FastAPI, Form, HTTPException, UploadFile
from fastapi.responses import PlainTextResponse
from PIL import Image
from starlette.datastructures import UploadFile as FormUpload

from common.deepdoc_config import get_deepdoc_config
from deepdoc.server.adapters.dla_adapter import DLAAdapter
from deepdoc.server.adapters.tsr_adapter import TSRAdapter
from deepdoc.vision.ocr import OCR

MAX_BYTES = 16 * 1024 * 1024
MAX_PIXELS = 25_000_000


class Models:
    def __init__(self) -> None:
        if get_deepdoc_config().dla_url:
            raise RuntimeError("DeepDoc server requires local models. Clear deepdoc.dla_url and DEEPDOC_URL.")
        self.layout = DLAAdapter()
        self.layout.load()
        self.tables = TSRAdapter()
        self.tables.load()
        self.ocr = OCR()

    def close(self) -> None:
        for model in [*self.ocr.text_detector, *self.ocr.text_recognizer]:
            model.close()

    def predict(self, task: str, image: Image.Image) -> dict[str, Any]:
        if task == "dla":
            return {"bboxes": self.layout(image)}
        if task == "tsr":
            return {"bboxes": self.tables(image)}
        bgr = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2BGR)
        if task == "det":
            quads = [box.tolist() for box, _ in self.ocr.detect(bgr) or ()]
            return {"output": [[quads]]}
        # Keep the recognizer's confidence in the wire response.
        results, _ = self.ocr.text_recognizer[0]([bgr])
        return {"output": [[[[text if score >= self.ocr.drop_score else "", float(score)] for text, score in results]]]}


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    models = Models()
    app.state.models = models
    try:
        yield
    finally:
        models.close()
        del app.state.models


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
# Serialize model access and bound decoded-image memory per worker.
_inference = Lock()


def predict(task: str, upload: FormUpload) -> dict[str, Any]:
    if upload.size is None or not 0 < upload.size <= MAX_BYTES:
        raise HTTPException(413, detail="Invalid image size")
    with _inference:
        try:
            with Image.open(upload.file, formats=("JPEG", "PNG")) as image:
                if image.width * image.height > MAX_PIXELS:
                    raise HTTPException(413, detail="Image dimensions too large")
                rgb = image.convert("RGB")
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise HTTPException(400, detail="Invalid image") from exc
        return app.state.models.predict(task, rgb)


@app.get("/health", response_class=PlainTextResponse)
def health() -> str:
    return "ok"


@app.get("/model")
def model() -> dict[str, str]:
    return {"model": "oss", "version": "1.0"}


@app.post("/predict/dla")
def layout(request: UploadFile) -> dict[str, Any]:
    return predict("dla", request)


@app.post("/predict/tsr")
def table_structure(request: UploadFile) -> dict[str, Any]:
    return predict("tsr", request)


@app.post("/predict/ocr")
def ocr(request: UploadFile, operator: Literal["det", "rec"] = Form(...)) -> dict[str, Any]:
    return predict(operator, request)
