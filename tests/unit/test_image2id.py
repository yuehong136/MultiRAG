from io import BytesIO
from typing import Any
from unittest.mock import Mock

import pytest
from PIL import Image

from core.utils.base64_image import image2id
from core.utils.lazy_image import LazyImage


@pytest.mark.parametrize("mode", ["RGB", "RGBA", "P"])
async def test_shared_image_can_supply_multiple_chunk_previews(mode: str) -> None:
    writer = Mock()
    with Image.new(mode, (16, 8)) as image:
        for key in ("first", "next"):
            chunk: dict[str, Any] = {"image": image}
            await image2id(chunk, writer, key, "docs")
            assert chunk == {"img_id": f"docs-{key}"}
            assert image.load() is not None
            with Image.open(BytesIO(writer.call_args.kwargs["binary"])) as preview:
                assert (preview.format, preview.mode, preview.size) == ("JPEG", "RGB", image.size)
    assert writer.call_count == 2


async def test_closed_image_does_not_leave_a_false_storage_reference() -> None:
    writer = Mock()
    image = Image.new("P", (8, 8))
    image.close()
    chunk = {"image": image}
    await image2id(chunk, writer, "closed")
    writer.assert_not_called()
    assert not chunk


async def test_detached_lazy_image_is_released_before_storage_failure() -> None:
    with BytesIO() as buf, Image.new("RGB", (8, 8)) as image:
        image.save(buf, "PNG")
        lazy = LazyImage([buf.getvalue()])
    detached = lazy.to_pil()
    chunk = {"image": lazy}
    with pytest.raises(OSError, match="upload failed"):
        await image2id(chunk, Mock(side_effect=OSError("upload failed")), "lazy")
    assert not chunk
    with pytest.raises(ValueError, match="closed"):
        detached.load()
    with lazy as decoded:
        assert decoded.size == (8, 8)


async def test_encoded_images_are_forwarded_without_reencoding() -> None:
    writer = Mock()
    chunk = {"image": b"encoded bytes"}
    await image2id(chunk, writer, "encoded")
    writer.assert_called_once_with(bucket="imagetemps", fnm="encoded", binary=b"encoded bytes")
