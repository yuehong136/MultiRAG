"""Cover the operation itself and the recognizer's dynamic lookup without loading an ONNX model."""

import numpy as np
import pytest

from deepdoc.vision import operators
from deepdoc.vision.recognizer import Recognizer


@pytest.mark.parametrize(("scale", "norm"), [(True, "mean_std"), (False, "mean_std"), (False, "none")])
def test_standardize_image_scaling_and_metadata(scale: bool, norm: str) -> None:
    image = np.array([[[255, 100, 0]]], dtype=np.uint8)
    info = {"source": "page"}
    operator = operators.StandardizeImage([0.5] * 3, [0.25] * 3, is_scale=scale, norm_type=norm)
    result, meta = operator(image, info)
    expected = image / (255 if scale else 1)
    if norm == "mean_std":
        expected = (expected - 0.5) / 0.25
    np.testing.assert_allclose(result, expected, atol=1e-6)
    assert meta is info and result.dtype == np.float32


def test_recognizer_dispatches_standardize_image_by_canonical_name() -> None:
    assert not hasattr(operators, "StandardizeImag")
    recognizer = object.__new__(Recognizer)
    recognizer.input_names = ["image", "scale_factor"]
    (result,) = recognizer.preprocess([np.full((80, 76, 3), 255, dtype=np.uint8)])
    assert result["image"].shape == (1, 3, 800, 608)
    np.testing.assert_allclose(result["scale_factor"], [[10, 8]])
    np.testing.assert_allclose(result["image"][0, :, 0, 0], (1 - np.array([0.485, 0.456, 0.406])) / [0.229, 0.224, 0.225], atol=1e-6)
