"""Decode a single local frame. Never let a caller select an upstream URL."""

from io import BytesIO

from PIL import Image, ImageOps

from common.video_protocol import MAX_FRAME_BYTES, FirstFrame, VideoError


def video_frame(raw: bytes) -> FirstFrame:
    if len(raw) > MAX_FRAME_BYTES:
        raise VideoError("video_frame_too_large", 413)
    try:
        with Image.open(BytesIO(raw)) as image:
            if image.format not in ("PNG", "JPEG", "WEBP") or image.width * image.height > 4096 * 4096 or getattr(image, "is_animated", False):
                raise VideoError("invalid_video_frame")
            image.load()
            if image.format == "WEBP" or image.getexif().get(274, 1) != 1:
                normalized = ImageOps.exif_transpose(image).convert("RGB")
                buffer = BytesIO()
                normalized.save(buffer, format="PNG")
                if buffer.tell() > MAX_FRAME_BYTES:
                    raise VideoError("video_frame_too_large", 413)
                return FirstFrame(buffer.getvalue(), "image/png")
            return FirstFrame(raw, "image/png" if image.format == "PNG" else "image/jpeg")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise VideoError("invalid_video_frame") from None
