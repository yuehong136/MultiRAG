import base64
import logging
from collections.abc import Callable
from io import BytesIO
from typing import Any

from PIL import Image

from common.misc_utils import thread_pool_exec
from core.utils.lazy_image import open_image_for_processing

test_image_base64 = "iVBORw0KGgoAAAANSUhEUgAAAGQAAABkCAIAAAD/gAIDAAAA6ElEQVR4nO3QwQ3AIBDAsIP9d25XIC+EZE8QZc18w5l9O+AlZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBWYFZgVmBT+IYAHHLHkdEgAAAABJRU5ErkJggg=="
test_image = base64.b64decode(test_image_base64)


async def image2id(d: dict[str, Any], storage_put_func: Callable[..., Any], objname: str, bucket: str = "imagetemps") -> None:
    from core.svr.task_executor_limiter import minio_limiter

    image = d.pop("image", None)
    if not image:
        return

    def encode_image() -> bytes | None:
        img, close_after = open_image_for_processing(image, allow_bytes=False)
        if isinstance(img, (bytes, bytearray)):
            return bytes(img)
        if not isinstance(img, Image.Image):
            return None

        # A parser may reuse a PIL image in several chunks. Only detached
        # lazy images and the copies we create belong to this worker.
        owned_images = [img] if close_after else []
        try:
            img.load()
            if img.mode in ("RGBA", "P"):
                img = img.convert("RGB")
                owned_images.append(img)
            with BytesIO() as buf:
                img.save(buf, format="JPEG")
                return buf.getvalue()
        except (OSError, ValueError) as exc:
            logging.warning("Saving image exception: %s", exc)
            return None
        finally:
            for owned in owned_images:
                try:
                    owned.close()
                except Exception:
                    logging.warning("Could not close the temporary image", exc_info=True)

    jpeg_binary = await thread_pool_exec(encode_image)
    if jpeg_binary is None:
        return

    async with minio_limiter:
        await thread_pool_exec(lambda: storage_put_func(bucket=bucket, fnm=objname, binary=jpeg_binary))
    d["img_id"] = f"{bucket}-{objname}"


def parse_storage_composite_id(composite_id: str) -> tuple[str, str] | None:
    """Split image2id's bucket-key ID, preserving the opaque object key."""
    bucket, separator, key = composite_id.partition("-")
    if not separator or not bucket or not key:
        return None
    return bucket, key


def id2image(image_id: str | None, storage_get_func: Callable[..., bytes | None]) -> Image.Image | None:
    if not image_id:
        return None
    parsed = parse_storage_composite_id(image_id)
    if parsed is None:
        return None
    bkt, nm = parsed
    try:
        blob = storage_get_func(bucket=bkt, filename=nm)
        if not blob:
            return
        return Image.open(BytesIO(blob))
    except Exception as e:
        logging.exception(e)
