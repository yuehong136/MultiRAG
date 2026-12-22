"""Cross-check offline GameDirector receipts against the selected Studio cut and a range replay."""

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from tools.studio_director.stage import FPS, Json, manifest, require, sha


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read(path: Path) -> Json:
    doc = json.loads(path.read_bytes())
    require(isinstance(doc, dict), "Expected a document")
    return dict(doc)


def checked_digest(path: Path, checked: Json) -> str:
    payload = path.read_bytes()
    require(json.loads(payload) == checked, "Reviewed file changed")
    return sha(payload)


def check_receipt(folder: Path, summary: Json, identifier: str) -> Json:
    receipt = read(folder / "receipt.json")
    take = receipt["take"]
    n = summary["frameCount"]
    require(
        take["timelineId"] == identifier and take["state"] == "Completed" and take["capturedFrames"] == n and all(take[k] == v for k, v in summary.items()),
        "Bad capture receipt",
    )
    # Match hashes against GD's compiled files, not the input JSON. GD writes
    # additional defaults and fingerprints the mounted presentation.
    require(read(folder / "timeline.json")["id"] == identifier, "Wrong timeline")
    return receipt


def measure(stage: Path, folder: Path) -> tuple[Json, Json, list[str]]:
    clock = read(stage / "adapter/clock.json")
    observed = read(folder / "measure.json")
    check_view = clock["checkView"]
    require(type(check_view) is bool, "Unspecified viewpoint")
    for shot in clock["shots"]:
        key = shot["key"]
        require(key in {f"S0{i}" for i in range(1, 9)} and digest(stage / f"adapter/{key}.glb") == shot["digest"], "Scene asset changed")
    authored, timeline = manifest(clock["shots"], clock["source"], check_view)
    require(timeline == read(stage / "timeline.json") and authored == read(stage / "adapter/manifest.json"), "Changed stage")
    require(observed["authoredTimelineSha256"] == digest(stage / "timeline.json"), "Wrong authored timeline")
    require(read(folder / "manifest.json")["gameVersion"] == authored["gameVersion"], "Source or view mismatch")
    require(all(digest(folder / f"{k}.json") == observed[k + "Sha256"] for k in ("timeline", "manifest")), "Wrong compiled content")
    count = clock["count"]
    require(
        0 < count <= 1152 and clock["fps"] == observed["fps"] == FPS and observed["frames"] == list(range(count)) and len(observed["rows"]) == count,
        "Incomplete measurement",
    )
    summary = {"frameCount": count, "captureFromFrame": 0, "frameRate": FPS, "width": observed["width"], "height": observed["height"]}
    receipt = check_receipt(folder, summary, timeline["id"])
    hashes = []
    for i, (row, sample) in enumerate(zip(observed["rows"], receipt["measures"], strict=True)):
        require(
            i == row["frame"] and abs(row["time"] - i / FPS) < 1e-9 and all(row[k] == sample[k] for k in ("frame", "time", "composition", "camera")),
            "Frame does not match measurement receipt",
        )
        hashes.append(digest(folder / f"frames/{i:06}.png"))
    return clock, observed, hashes


def verify_take(folder: Path, measured: Json, hashes: list[str]) -> str:
    take = read(folder / "take.json")
    n = len(hashes)
    require(
        take["state"] == "Verified"
        and take["frameCount"] == n
        and take["frameRate"] == FPS
        and take["captureFromFrame"] == 0
        and all(take[k] == measured[k] for k in ("timelineSha256", "manifestSha256", "width", "height"))
        and all(digest(folder / f"{k}.json") == take[k + "Sha256"] for k in ("timeline", "manifest")),
        "Take differs from measured cut",
    )
    receipt = check_receipt(folder, {k: take[k] for k in ("takeId", "frameCount", "captureFromFrame", "frameRate", "width", "height")}, take["timelineId"])
    require([review["frame"] for review in receipt["reviews"]] == list(range(0, n, FPS)), "Review cadence diverged")
    for review in receipt["reviews"]:
        require(measured["rows"][review["frame"]]["composition"] == review["composition"], "Review sample diverged")
    frames = (folder / "frames.jsonl").read_text(encoding="utf-8").splitlines()
    require(len(frames) == n, "Picture list diverged")
    for i, (line, checksum) in enumerate(zip(frames, hashes, strict=True)):
        item = json.loads(line)
        require(item["frameIndex"] == i and item["sha256"] == checksum == digest(folder / f"frames/{i:06}.png"), "Picture diverged")
    video = digest(folder / "picture.mp4")
    require(take["video"] == "picture.mp4" and video == take["videoSha256"], "Video diverged")
    return video


def replay(original: tuple[Json, Json, list[str]], partial: tuple[Json, Json, list[str]]) -> Json:
    full, a, hashes = original
    cut, b, again = partial
    begin = cut["shots"][0]["at"]
    offset = begin - full["shots"][0]["at"]
    end = offset + len(again)
    require(
        full["source"] == cut["source"] and full["checkView"] == cut["checkView"] and 0 <= offset < end <= len(hashes) and again == hashes[offset:end],
        "Replay source, viewpoint or pixels diverged",
    )
    for row, ref in zip(b["rows"], a["rows"][offset:end], strict=True):
        require(
            row["frame"] + offset == ref["frame"] and abs(row["time"] + offset / FPS - ref["time"]) < 1e-9 and all(row[k] == ref[k] for k in ("camera", "horizonRoll", "composition")),
            "Replay pose or camera diverged",
        )
    return {"start": begin, "end": begin + len(again), "identical": len(again), "frameListSha256": sha(bytes.fromhex("".join(again)))}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", type=Path)
    parser.add_argument("measure", type=Path)
    parser.add_argument("take", type=Path)
    parser.add_argument("--replay", type=Path, nargs=2, metavar=("STAGE", "MEASURE"))
    args = parser.parse_args()
    original = measure(args.stage, args.measure)
    clock, observed, hashes = original
    result: dict[str, Any] = {
        "schema": "studio-gd-proof/1",
        "source": clock["source"],
        "view": "check" if clock["checkView"] else "source",
        "frames": clock["count"],
        "fps": clock["fps"],
        "contract": observed["contract"],
        "timelineSha256": observed["timelineSha256"],
        "manifestSha256": observed["manifestSha256"],
        "clockSha256": checked_digest(args.stage / "adapter/clock.json", clock),
        "measurementSha256": checked_digest(args.measure / "measure.json", observed),
        "videoSha256": verify_take(args.take, observed, hashes),
        "frameListSha256": sha(bytes.fromhex("".join(hashes))),
    }
    if args.replay:
        result["replay"] = replay(original, measure(*args.replay))
    print(json.dumps(result, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
