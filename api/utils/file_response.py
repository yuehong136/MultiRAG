"""MIME and disposition rules for agent-generated files and document previews."""

import re
from urllib.parse import quote, urlencode

from starlette.responses import Response

CONTENT_TYPE_MAP = {
    # Office
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "doc": "application/msword",
    "pdf": "application/pdf",
    "csv": "text/csv",
    "xls": "application/vnd.ms-excel",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    # Text/code
    "txt": "text/plain",
    "py": "text/plain",
    "js": "text/plain",
    "java": "text/plain",
    "c": "text/plain",
    "cpp": "text/plain",
    "h": "text/plain",
    "php": "text/plain",
    "go": "text/plain",
    "ts": "text/plain",
    "sh": "text/plain",
    "cs": "text/plain",
    "kt": "text/plain",
    "sql": "text/plain",
    # Web
    "md": "text/markdown",
    "markdown": "text/markdown",
    "mdx": "text/markdown",
    "htm": "text/html",
    "html": "text/html",
    "json": "application/json",
    # Image formats
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "bmp": "image/bmp",
    "tiff": "image/tiff",
    "tif": "image/tiff",
    "webp": "image/webp",
    "svg": "image/svg+xml",
    "ico": "image/x-icon",
    "avif": "image/avif",
    "heic": "image/heic",
    # Video formats
    "mp4": "video/mp4",
    "avi": "video/x-msvideo",
    "mov": "video/quicktime",
    "mkv": "video/x-matroska",
    "webm": "video/webm",
    "wmv": "video/x-ms-wmv",
    "flv": "video/x-flv",
    # PPTX
    "ppt": "application/vnd.ms-powerpoint",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


FORCE_ATTACHMENT_EXTENSIONS = {
    "htm",
    "html",
    "shtml",
    "xht",
    "xhtml",
    "xml",
    "mhtml",
    "svg",
}


FORCE_ATTACHMENT_CONTENT_TYPES = {
    "text/html",
    "image/svg+xml",
    "application/xhtml+xml",
    "text/xml",
    "application/xml",
    "multipart/related",
}


def should_force_attachment(ext: str | None, content_type: str | None = None) -> bool:
    normalized_ext = (ext or "").strip().lower().strip(".")
    if normalized_ext in FORCE_ATTACHMENT_EXTENSIONS:
        return True
    normalized_type = (content_type or "").partition(";")[0].strip().lower()
    return normalized_type in FORCE_ATTACHMENT_CONTENT_TYPES


def sanitize_content_disposition_filename(filename: str | None) -> str | None:
    if not filename:
        return None
    name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    name = re.sub(r"[\x00-\x1f\x7f]", "_", name)
    return name if name not in ("", ".", "..") else None


def resolve_attachment_content_type(ext: str | None = None, mime_type: str | None = None) -> tuple[str, str]:
    # Both inputs are caller controlled. Only emit known types and never let a
    # hint override an active-content extension.
    suffix = (ext or "").strip().lower().strip(".")
    mime = (mime_type or "").partition(";")[0].strip().lower()
    if should_force_attachment(suffix, mime):
        if mime in FORCE_ATTACHMENT_CONTENT_TYPES:
            return mime, suffix
        return CONTENT_TYPE_MAP.get(suffix, "application/octet-stream"), suffix
    if mime:
        for known_ext, known_type in CONTENT_TYPE_MAP.items():
            if mime == known_type:
                return mime, known_ext
        return "application/octet-stream", suffix
    return CONTENT_TYPE_MAP.get(suffix, "application/octet-stream"), suffix


def apply_download_file_response_headers(response: Response, content_type: str, ext: str | None = None, filename: str | None = None) -> Response:
    response.headers["Content-Type"] = content_type
    response.headers["X-Content-Type-Options"] = "nosniff"
    safe = sanitize_content_disposition_filename(filename)
    response.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(safe, safe='')}" if safe else "attachment"
    return response


def apply_preview_file_response_headers(response: Response, content_type: str, ext: str | None = None, filename: str | None = None) -> Response:
    safe = sanitize_content_disposition_filename(filename)
    if should_force_attachment(ext, content_type) or (safe and should_force_attachment(safe.rsplit(".", 1)[-1])) or content_type == "application/octet-stream":
        return apply_download_file_response_headers(response, content_type, ext, safe)
    response.headers["Content-Type"] = content_type
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Disposition"] = f"inline; filename*=UTF-8''{quote(safe, safe='')}" if safe else "inline"
    return response


def agent_attachment_preview_path(attachment_id: str, *, ext: str | None = None, mime_type: str | None = None) -> str:
    query = {key: value for key, value in (("ext", ext), ("mime_type", mime_type)) if value}
    suffix = f"?{urlencode(query)}" if query else ""
    return f"/api/v1/agents/attachments/{quote(attachment_id, safe='')}/preview{suffix}"
