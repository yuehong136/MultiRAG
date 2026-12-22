"""Entrypoint inside the pinned image. Each invocation gets an empty tmpfs."""

import hashlib
import json
import os
import platform
import resource
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path("/runtime")
OUT = Path("/out")
LIMIT = 8 * 1024 * 1024
CHILD = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "LANG": "C.UTF-8",
    "HOME": "/tmp",
    "XDG_CONFIG_HOME": "/tmp/config",
    "XDG_CACHE_HOME": "/tmp/cache",
    "NO_COLOR": "1",
    "NODE_ENV": "production",
    "REMOTION_DISABLE_TELEMETRY": "1",
}


def check(ok: bool) -> None:
    if not ok:
        raise ValueError("invalid isolated result")


def isolated() -> None:
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    check(os.getuid() == os.getgid() == 65532)
    check(int(status["NoNewPrivs"]) == 1 and int(status["CapEff"], 16) == 0 and int(status["Seccomp"]) == 2)
    check(len(Path("/proc/net/route").read_text().strip().splitlines()) == 1)
    check(not Path("/var/run/docker.sock").exists() and bool(os.statvfs(ROOT).f_flag & os.ST_RDONLY))
    for folder, limit in ((OUT, 24), (Path("/tmp"), 512)):
        fs = os.statvfs(folder)
        check(fs.f_blocks * fs.f_frsize <= limit * 1024 * 1024 and bool(fs.f_flag & os.ST_NOEXEC))
    cgroup = Path("/sys/fs/cgroup")
    check(int((cgroup / "memory.max").read_text()) <= 1536 * 1024 * 1024)
    check(int((cgroup / "pids.max").read_text()) <= 128)
    quota, period = map(int, (cgroup / "cpu.max").read_text().split())
    check(0 < quota <= period * 2)
    check(0 < resource.getrlimit(resource.RLIMIT_FSIZE)[1] <= 256 * 1024 * 1024)


def run(*args: str, timeout: int = 18, capture: bool = True) -> bytes:
    completed = subprocess.run(args, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if capture else subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=CHILD, timeout=timeout, check=True)
    return completed.stdout or b""


def versions() -> bytes:
    import PIL

    packages = {lib: json.loads((ROOT / "node_modules" / lib / "package.json").read_bytes())["version"] for lib in ("remotion", "three", "react")}
    return json.dumps(
        {
            "python": platform.python_version(),
            "pillow": PIL.__version__,
            **packages,
            "node": run("/usr/local/bin/node", "-v").decode().strip(),
            "ffmpeg": run("/usr/bin/ffmpeg", "-version").decode().split()[2],
            "chromium": run("/usr/bin/dpkg-query", "-W", "-f=${Version}", "chromium-headless-shell").decode(),
            "lock": hashlib.sha256((ROOT / "package-lock.json").read_bytes()).hexdigest(),
        },
        sort_keys=True,
    ).encode()


def read_one(file: Path) -> bytes:
    info = file.lstat()
    check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= LIMIT)
    with os.fdopen(os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        data = source.read(LIMIT + 1)
        check(os.fstat(source.fileno()).st_ino == info.st_ino and len(data) == info.st_size)
    return data


def render(profile: str) -> bytes:
    check(bool(os.statvfs("/input").f_flag & os.ST_RDONLY))
    if profile == "python":
        run("/usr/bin/python3", "-I", "-B", "/input/package/scripts/run.py", capture=False)
        result = OUT / "plate.png"
    else:
        run("/usr/local/bin/node", "/runtime/render.mjs", timeout=125, capture=False)
        result = OUT / "turn.mp4"
    check(list(OUT.iterdir()) == [result])
    return read_one(result)


def probe(source: Path) -> None:
    stream = json.loads(
        run(
            "/usr/bin/ffprobe",
            "-v",
            "error",
            "-max_alloc",
            "67108864",
            "-protocol_whitelist",
            "file",
            "-f",
            "mov",
            "-show_entries",
            "stream=codec_type,codec_name,pix_fmt,width,height,nb_frames,duration,r_frame_rate,start_time",
            "-of",
            "json",
            str(source),
        )
    )
    (video,) = stream["streams"]
    check(video["codec_type"] == "video" and video["codec_name"] == "h264" and video["pix_fmt"] == "yuv420p")
    check((video["width"], video["height"]) == (960, 540) and video["r_frame_rate"] == "24/1" and int(video["nb_frames"]) == 72)
    check(abs(float(video["duration"]) - 3) < 0.001 and abs(float(video["start_time"])) < 0.001)


def verify(profile: str) -> bytes:
    """A second clean container gets only the proposed artifact, never the package."""
    check(not Path("/input").exists())
    data = sys.stdin.buffer.read(LIMIT + 1)
    check(0 < len(data) <= LIMIT)
    candidate = OUT / "incoming"
    candidate.write_bytes(data)
    if profile == "python":
        from PIL import Image

        Image.MAX_IMAGE_PIXELS = 1280 * 720
        with Image.open(candidate, formats=["PNG"]) as plate:
            check(plate.size == (1280, 720) and plate.mode == "RGB" and not getattr(plate, "is_animated", False))
            plate.verify()
        with Image.open(candidate, formats=["PNG"]) as plate:
            clean = Image.frombytes("RGB", plate.size, plate.tobytes())
            clean.save(OUT / "checked.png", format="PNG")
        return read_one(OUT / "checked.png")

    check(data[4:8] == b"ftyp")
    probe(candidate)
    output = OUT / "checked.mp4"
    opts = ["/usr/bin/ffmpeg", "-nostdin", "-v", "error", "-xerror", "-max_alloc", "67108864", "-protocol_whitelist", "file,pipe", "-threads", "2", "-filter_threads", "1", "-f", "mov", "-i"]
    limits = ["-map", "0:v:0", "-an", "-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1", "-frames:v", "73", "-fps_mode", "passthrough"]
    run(*opts, str(candidate), *limits, "-c:v", "libx264", "-threads", "2", "-pix_fmt", "yuv420p", "-crf", "16", "-movflags", "+faststart", str(output))
    probe(output)
    decoded = run(*opts, str(output), *limits, "-f", "framehash", "-hash", "sha256", "pipe:1")
    frames = [line.split(b",")[-1].strip() for line in decoded.splitlines() if not line.startswith(b"#")]
    check(len(frames) == 72 and len(set(frames)) >= 24)
    return read_one(output)


def main() -> None:
    isolated()
    stage, profile = sys.argv[1:]
    check(profile in {"python", "remotion"})
    if stage == "probe":
        data = versions()
    elif stage == "run":
        data = render(profile)
    elif stage == "verify":
        data = verify(profile)
    else:
        raise ValueError("unknown stage")
    sys.stdout.buffer.write(data)


if __name__ == "__main__":
    main()
