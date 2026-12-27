from io import BytesIO
from typing import Any
from unittest.mock import Mock

import pytest
from PIL import Image

from common import config_utils, deepdoc_config
from common.app_config import AppConfig, AppConfigError
from deepdoc.parser.pdf_parser import RAGFlowPdfParser
from deepdoc.vision import LayoutRecognizer as ExportedLayoutRecognizer
from deepdoc.vision import layout_recognizer


@pytest.fixture(autouse=True)
def config(monkeypatch: pytest.MonkeyPatch) -> AppConfig:
    cfg = AppConfig()
    cfg._raw = {}
    monkeypatch.setattr(deepdoc_config, "get_app_config", lambda: cfg)
    for variable in ("DEEPDOC_URL", "TENSORRT_DLA_SVR", "PDF_PARSER_PAGE_BATCH_SIZE"):
        monkeypatch.delenv(variable, raising=False)
    return cfg


def test_deepdoc_defaults_and_canonical_config_priority(config: AppConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    assert deepdoc_config.get_deepdoc_config().page_batch_size == 50
    monkeypatch.setenv("PDF_PARSER_PAGE_BATCH_SIZE", "7")
    monkeypatch.setenv("TENSORRT_DLA_SVR", "legacy")
    assert deepdoc_config.get_deepdoc_config().page_batch_size == 7
    monkeypatch.setenv("DEEPDOC_URL", "current")
    assert deepdoc_config.get_deepdoc_config().dla_url == "current"
    config._raw = {"deepdoc": {"page_batch_size": 9, "dla_url": "configured"}}
    assert deepdoc_config.get_deepdoc_config().page_batch_size == 9
    assert deepdoc_config.get_deepdoc_config().dla_url == "configured"
    config._raw["deepdoc"]["dla_url"] = ""
    assert deepdoc_config.get_deepdoc_config().dla_url == ""  # explicit disable


def test_canonical_environment_overrides_file_section(config: AppConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MULTIRAG_DEEPDOC__PAGE_BATCH_SIZE", "3")
    monkeypatch.setenv("MULTIRAG_DEEPDOC__DLA_URL", "canonical")
    merged: dict[str, Any] = {"deepdoc": {"page_batch_size": 11, "dla_url": "file"}}
    config_utils._apply_env_overlay(merged)
    config._raw = merged
    assert deepdoc_config.get_deepdoc_config().page_batch_size == 3
    assert deepdoc_config.get_deepdoc_config().dla_url == "canonical"
    monkeypatch.setenv("MULTIRAG_DEEPDOC__DLA_URL", "")
    config_utils._apply_env_overlay(merged)
    assert deepdoc_config.get_deepdoc_config().dla_url == ""


@pytest.mark.parametrize("value", ["invalid", "0", "-1"])
def test_batch_size_validation(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("PDF_PARSER_PAGE_BATCH_SIZE", value)
    with pytest.raises(AppConfigError, match="page_batch_size"):
        deepdoc_config.get_deepdoc_config()


class RemoteClient:
    def predict(self, images: list[Image.Image]) -> list[list[dict[str, Any]]]:
        return [[{"type": "text", "score": 0.99, "bbox": [1, 1, 90, 40]}] for _ in images]


@pytest.mark.parametrize("variable", ["DEEPDOC_URL", "TENSORRT_DLA_SVR"])
@pytest.mark.parametrize("recognizer_type", [layout_recognizer.LayoutRecognizer, ExportedLayoutRecognizer])
def test_remote_branch_skips_models_download_and_runs_existing_calls(monkeypatch: pytest.MonkeyPatch, variable: str, recognizer_type: Any) -> None:
    monkeypatch.setenv(variable, "remote-config")
    urls: list[str] = []

    def client(url: str) -> RemoteClient:
        urls.append(url)
        return RemoteClient()

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Remote selection must not load or download a local model")

    monkeypatch.setattr(layout_recognizer.LayoutRecognizer, "_create_remote_client", staticmethod(client))
    monkeypatch.setattr(layout_recognizer.Recognizer, "__init__", forbidden)
    monkeypatch.setattr(layout_recognizer, "snapshot_download", forbidden)
    recognizer = recognizer_type("layout")
    image = Image.new("RGB", (100, 100))
    raw = recognizer.forward([image])
    assert raw[0][0]["type"] == "text"
    boxes, layouts = recognizer([image], [[{"text": "Body", "x0": 2, "x1": 30, "top": 2, "bottom": 15, "page_number": 1}]], scale_factor=1)
    assert boxes[0]["layout_type"] == "text" and layouts[0][0]["type"] == "text"
    assert urls == ["remote-config"]


def test_missing_remote_client_fails_before_models_or_download(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPDOC_URL", "unavailable")

    def missing(module: str) -> Any:
        raise ModuleNotFoundError(name=module)

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Missing remote client must fail before local initialization")

    monkeypatch.setattr(layout_recognizer, "import_module", missing)
    monkeypatch.setattr(layout_recognizer.Recognizer, "__init__", forbidden)
    monkeypatch.setattr(layout_recognizer, "snapshot_download", forbidden)
    with pytest.raises(RuntimeError, match="deployment-provided"):
        ExportedLayoutRecognizer("layout")


@pytest.mark.parametrize("download_needed", [False, True])
def test_local_mode_preserves_model_fallback(monkeypatch: pytest.MonkeyPatch, download_needed: bool) -> None:
    initialized: list[str] = []
    downloads: list[str] = []

    def model_init(self: Any, labels: list[str], domain: str, directory: str) -> None:
        initialized.append(directory)
        if download_needed and len(initialized) == 1:
            raise ValueError("model missing")

    def download(**kwargs: Any) -> str:
        downloads.append(kwargs["repo_id"])
        return "/test/downloaded"

    monkeypatch.setattr(layout_recognizer.Recognizer, "__init__", model_init)
    monkeypatch.setattr(layout_recognizer, "snapshot_download", download)
    recognizer = ExportedLayoutRecognizer("layout")
    assert recognizer.client is None
    assert len(initialized) == (2 if download_needed else 1)
    assert downloads == (["InfiniFlow/deepdoc"] if download_needed else [])


@pytest.mark.parametrize("recognizer_type", [ExportedLayoutRecognizer, layout_recognizer.AscendLayoutRecognizer])
def test_mixed_figure_and_equation_crops_keep_their_page_and_region(recognizer_type: Any) -> None:
    detections = [{"type": label, "score": 0.99, "bbox": [20, top, 100, top + 40]} for label, top in (("equation", 20), ("figure", 100), ("figure", 180), ("equation", 260))]
    layouts = [detections, detections[:1]]
    model = recognizer_type.__new__(recognizer_type)
    model.garbage_layouts = ["footer", "header", "reference"]
    if recognizer_type is layout_recognizer.AscendLayoutRecognizer:
        model.preprocess = Mock(return_value=[{"image": i} for i in range(2)])
        model.session = Mock()
        model.session.infer.return_value = [None]
        model.postprocess = Mock(side_effect=layouts)
    else:
        model.client = Mock()
        model.client.predict.return_value = layouts
    parser = RAGFlowPdfParser.__new__(RAGFlowPdfParser)
    parser.layouter = model
    parser.page_from = 0
    parser.page_images = [Image.new("RGB", (120, 320), "white") for _ in range(2)]
    parser.page_cum_height = [0, 160, 320]
    colors = [(200, 0, 0), (0, 200, 0), (0, 0, 200), (200, 200, 0), (0, 200, 200)]
    for index, detection in enumerate(detections):
        parser.page_images[0].paste(colors[index], tuple(detection["bbox"]))
    parser.page_images[1].paste(colors[-1], tuple(detections[0]["bbox"]))

    def line(text: str, top: int, page: int = 1) -> dict[str, Any]:
        return {"text": text, "x0": 15, "x1": 45, "top": top, "bottom": top + 6, "page_number": page}

    # A caption supplies display text for a region with no OCR tokens inside.
    parser.boxes = [
        [line("Fig. 1", 31), line("upper", 51), line("lower", 62), line("Fig. 2", 111), line("a=b", 132)],
        [line("Fig. 3", 31, 2)],
    ]
    parser._layouts_rec(2)
    figures = [(box["page_number"], box["layoutno"], box["text"]) for box in parser.boxes if box["layout_type"] == "figure"]
    assert sorted(figures) == [
        (1, "equation-0", ""),
        (1, "equation-1", "a=b"),
        (1, "figure-0", "lower"),
        (1, "figure-0", "upper"),
        (1, "figure-1", ""),
        (2, "equation-0", ""),
    ]
    assert [page[0]["page_number"] for page in parser.page_layout] == [0, 1]
    crops = parser._extract_table_figure(need_image=True, ZM=2, return_html=False, need_position=True)
    assert len(crops) == 5
    by_content = {}
    for (image, text), pos in crops:
        encoded = BytesIO()
        image.save(encoded, format="PNG")
        with Image.open(encoded) as restored:
            by_content[text[0].strip()] = (restored.getpixel((2, 2)), pos[0][0])
    assert by_content == {
        "Fig. 1": (colors[0], 0),
        "upper\nlower": (colors[1], 0),
        "Fig. 2": (colors[2], 0),
        "a=b": (colors[3], 0),
        "Fig. 3": (colors[4], 1),
    }
