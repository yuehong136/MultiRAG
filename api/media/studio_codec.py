"""Bounded media probe and editing proxies. Only local, typed inputs reach FFmpeg."""

import hashlib
import json
import math
import shutil
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from api.media.studio_protocol import FPS, MAX_FRAMES, StudioError
from api.media.studio_script import RATE, TICK

MAX_UPLOAD = 128 * 1024 * 1024
MAX_PROXY = 192 * 1024 * 1024
MAX_PIXELS = 24_000_000
Json = dict[str, Any]


@dataclass(slots=True)
class Prepared:
    kind: str
    properties: Json
    files: dict[str, tuple[Path, str]]


def sha(path: Path) -> str:
    with path.open("rb") as fp:
        return hashlib.file_digest(fp, "sha256").hexdigest()


def command(binary: str, args: list[str], *, timeout: int = 60) -> bytes:
    exe = shutil.which(binary)
    if not exe:
        raise StudioError("media_unavailable", 503)
    try:
        # No shell, inherited service credentials, stdout metadata dumps or playlist sources.
        return subprocess.run(
            [exe, "-v", "error", "-max_alloc", "134217728", *args], env={"LC_ALL": "C"}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, check=True
        ).stdout
    except subprocess.TimeoutExpired:
        raise StudioError("media_timeout", 408) from None
    except (OSError, subprocess.CalledProcessError):
        raise StudioError("invalid_media") from None


def local_input(path: Path, demux: str) -> list[str]:
    return ["-protocol_whitelist", "file", "-threads", "2", "-f", demux, "-i", str(path)]


def ffmpeg(args: list[str], *, timeout: int = 120) -> bytes:
    return command("ffmpeg", ["-nostdin", "-y", "-filter_threads", "2", "-filter_complex_threads", "2", *args], timeout=timeout)


def probe(path: Path, demux: str, *, video_config: bool = False) -> Json:
    extra = ",pix_fmt,sample_aspect_ratio,extradata_hash" if video_config else ""
    try:
        raw = command(
            "ffprobe",
            [
                "-show_entries",
                f"stream=codec_type,codec_name,width,height,duration,nb_frames,avg_frame_rate,start_time,sample_rate,duration_ts,time_base{extra}:format=duration",
                *(["-show_data_hash", "sha256"] if video_config else []),
                "-of",
                "json",
                *local_input(path, demux),
            ],
            timeout=15,
        )
        if len(raw) > 65536:
            raise StudioError("invalid_media")
        doc: Json = json.loads(raw)
        if not 1 <= len(doc["streams"]) <= 12:
            raise StudioError("invalid_media")
        return doc
    except (TypeError, KeyError, ValueError):
        raise StudioError("invalid_media") from None


def photo(path: Path) -> Image.Image:
    try:
        with Image.open(path, formats=("PNG", "JPEG", "WEBP")) as source:
            if source.width * source.height > MAX_PIXELS or max(source.size) > 12000 or getattr(source, "is_animated", False):
                raise StudioError("invalid_media")
            return ImageOps.exif_transpose(source).convert("RGBA")
    except (Image.DecompressionBombError, OSError, ValueError, OverflowError, SyntaxError):
        raise StudioError("invalid_media") from None


def write_poster(image: Image.Image, dest: Path | BytesIO) -> None:
    image.thumbnail((420, 320), Image.Resampling.LANCZOS)
    image.save(dest, format="WEBP", quality=82)


def movie_poster(movie: Path) -> Path:
    """Only sample the delivered movie. Source footage can contain unapproved frames."""
    poster = ffmpeg([*local_input(movie, "mov"), "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1"])
    thumb = movie.with_suffix(".poster.webp")
    with Image.open(BytesIO(poster)) as image:
        write_poster(image, thumb)
    return thumb


def _image(path: Path) -> Prepared:
    proxy = path.with_suffix(".proxy.png")
    thumb = path.with_suffix(".poster.webp")
    with photo(path) as image:
        w, h = image.size
        image.thumbnail((1920, 1920), Image.Resampling.LANCZOS)
        image.save(proxy, format="PNG")
        write_poster(image, thumb)
    with Image.open(path) as im:
        mime = Image.MIME[im.format or "PNG"]
    return Prepared("image", {"width": w, "height": h, "frames": 0, "sound": False}, {"original": (path, mime), "proxy": (proxy, "image/png"), "poster": (thumb, "image/webp")})


def _demux(header: bytes) -> str:
    if header[4:8] == b"ftyp":
        return "mov"
    if header.startswith(b"\x1aE\xdf\xa3"):
        return "matroska"
    if header.startswith(b"RIFF") and header[8:12] == b"WAVE":
        return "wav"
    if header.startswith(b"fLaC"):
        return "flac"
    if header.startswith(b"OggS"):
        return "ogg"
    if header.startswith(b"ID3") or (len(header) > 2 and header[0] == 255 and header[1] & 0xE0 == 0xE0):
        return "mp3"
    return ""


def _envelope(proxy: Path) -> list[int]:
    samples = ffmpeg([*local_input(proxy, "mov"), "-vn", "-ac", "1", "-ar", "400", "-f", "u8", "pipe:1"])
    width = max(1, math.ceil(len(samples) / 160))
    return [max(abs(x - 128) for x in samples[i : i + width]) for i in range(0, len(samples), width)]


def prepare(path: Path) -> Prepared:
    if not 0 < path.stat().st_size <= MAX_UPLOAD:
        raise StudioError("media_too_large", 413)
    with path.open("rb") as fp:
        demux = _demux(fp.read(32))
    if not demux:
        return _image(path)
    info = probe(path, demux)
    streams = info["streams"]
    v = next((x for x in streams if x["codec_type"] == "video" and x["codec_name"] not in ("mjpeg", "png")), None)
    audio = next((x for x in streams if x["codec_type"] == "audio"), None)
    if not v and not audio:
        raise StudioError("invalid_media")
    if v and (v.get("width", 0) * v.get("height", 0) not in range(1, 16_000_001) or max(v["width"], v["height"]) > 8192):
        raise StudioError("invalid_media")
    try:
        seconds = float(info["format"]["duration"])
        if not 0 < seconds <= MAX_FRAMES / FPS:
            raise StudioError("media_duration")
    except (ValueError, TypeError, KeyError):
        raise StudioError("invalid_media") from None
    proxy = path.with_suffix(".proxy.mp4")
    args = local_input(path, demux) + ["-map_metadata", "-1", "-map_chapters", "-1", "-sn", "-dn"]
    if v:
        args += [
            "-map",
            f"0:{streams.index(v)}",
            "-vf",
            f"fps={FPS},scale=w='if(gte(dar,16/9),1280,max(2,trunc(360*dar)*2))':h='if(gte(dar,16/9),max(2,trunc(640/dar)*2),720)',setsar=1",
            "-c:v",
            "libx264",
            "-threads",
            "2",
            "-crf",
            "20",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "24",
        ]
    if audio:
        args += ["-map", "0:a:0", "-c:a", "aac", "-af", "aresample=48000:async=1:first_pts=0", "-ar", "48000", "-ac", "2", "-b:a", "160k"]
    ffmpeg([*args, "-movflags", "+faststart", "-t", str(MAX_FRAMES // FPS), "-fs", str(MAX_PROXY), str(proxy)], timeout=180)
    if proxy.stat().st_size >= MAX_PROXY:
        raise StudioError("media_too_large", 413)
    actual = probe(proxy, "mov")["streams"]
    try:
        stream = next(i for i in actual if i["codec_type"] == ("video" if v else "audio"))
        frames = int(stream["nb_frames"]) if v else math.floor(float(stream["duration"]) * FPS)
    except (KeyError, StopIteration, ValueError, TypeError):
        raise StudioError("invalid_media") from None
    if not 0 < frames <= MAX_FRAMES:
        raise StudioError("media_duration")
    if audio and not any(i["codec_type"] == "audio" for i in actual):
        raise StudioError("invalid_sound")
    props: Json = {
        "frames": frames,
        "sound": bool(audio),
        "width": stream.get("width", 0),
        "height": stream.get("height", 0),
        "source_width": (v or {}).get("width", 0),
        "source_height": (v or {}).get("height", 0),
        "source_rate": (v or {}).get("avg_frame_rate"),
        "source_seconds": seconds,
    }
    if audio:
        # Presentation duration on the normalized proxy includes any partial
        # video frame at the end. Do not count AAC padding as dialogue.
        track = next(i for i in actual if i["codec_type"] == "audio")
        try:
            count = round(int(track["duration_ts"]) * Fraction(track["time_base"]) * RATE)
        except (ValueError, TypeError, KeyError, ZeroDivisionError):
            raise StudioError("invalid_sound") from None
        if not 0 < count <= MAX_FRAMES * TICK:
            raise StudioError("invalid_sound")
        props["audio_samples"] = count
        props["waveform"] = _envelope(proxy)
    mime = {"wav": "audio/wav", "flac": "audio/flac", "ogg": "audio/ogg", "mp3": "audio/mpeg", "matroska": "video/webm" if v else "audio/webm", "mov": "video/mp4" if v else "audio/mp4"}[demux]
    files = {"original": (path, mime), "proxy": (proxy, "video/mp4" if v else "audio/mp4")}
    if v:
        files["poster"] = (movie_poster(proxy), "image/webp")
    return Prepared("video" if v else "audio", props, files)
