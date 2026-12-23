"""One CPU-only constrained diffusion sample. Runs with -I in a networkless process."""

import json
import os
import resource
import sys
from pathlib import Path
from typing import Any


def limits() -> None:
    resource.setrlimit(resource.RLIMIT_CPU, (180, 200))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (8 << 20, 8 << 20))
    resource.setrlimit(resource.RLIMIT_NOFILE, (192, 192))


def gait(model: Any, n: int, travel: float, first: str = "L") -> list[Any]:
    from kimodo.constraints import EndEffectorConstraintSet
    import torch

    skeleton = model.skeleton
    count = max(2, min(round(travel / 0.30) + 1, 5))
    step = travel / (count - 1)
    head = max(2, round(0.11 * n))
    end = n - 1 - head
    at = [0, *(round(head + i * (end - head) / count) for i in range(count + 1)), n - 1]
    positions = skeleton.neutral_joints.float().repeat(len(at), 1, 1)
    positions[:, :, 1] += 1.006
    rotations = torch.eye(3).repeat(len(at), skeleton.dim, 1, 1)
    left = right = 0.0
    for i in range(1, len(at)):
        if 1 < i < len(at) - 1:
            target = step * min(count - 1, i - 1)
            if (i % 2 == 0) == (first == "L"):
                left = target
            else:
                right = target
        z = (left + right) / 2
        positions[i, :, 2] += z
        positions[i, :, 1] -= min(0.052, (left - right) ** 2 * 0.16)
        for side, off in [("Left", left), ("Right", right)]:
            for name in (side + "Foot", side + "ToeBase"):
                j = skeleton.bone_index[name]
                positions[i, j, 1] = skeleton.neutral_joints[j, 1] + 1.006
                positions[i, j, 2] += off - z
    return [EndEffectorConstraintSet(skeleton, torch.tensor(at), positions, rotations, positions[:, 0, [0, 2]], joint_names=["LeftFoot", "RightFoot"])]


def generate(config: dict[str, int], folder: Path) -> dict[str, Any]:
    sys.path.insert(0, str(folder / "code"))
    import torch
    import kimodo

    class NoLanguage(torch.nn.Module):
        def forward(self, texts: list[str]) -> tuple[Any, list[int]]:
            if any(text.strip() for text in texts):
                raise ValueError("Constraint mode accepts no text")
            return torch.zeros(len(texts), 1, 4096), [0] * len(texts)

    n, seed, cm, side = (config[k] for k in ("samples", "seed", "cm", "right"))
    if not (25 <= n <= 180 and 0 <= seed <= 0x7FFFFFFF and 24 <= cm <= 118 and side in (0, 1)):
        raise ValueError("Invalid direction")
    torch.set_num_threads(5)
    torch.set_num_interop_threads(1)
    model = kimodo.load_model("kimodo-soma-rp-v1.2", device="cpu", text_encoder=NoLanguage())
    if model.skeleton.dim != 30 or model.fps != 30:
        raise ValueError("Unsupported skeleton")
    torch.manual_seed(seed)
    with torch.inference_mode():
        poses = model("", n, 18, constraint_lst=gait(model, n, cm / 100, "R" if side else "L"), first_heading_angle=torch.zeros(1), return_numpy=True, post_processing=False)
    # SOMA-30 user constraints, SOMA-77 runtime FK, then the same semantic joints as BVH.
    order = ["Hips", "Neck1", "Head", *(s + k for s in ("Left", "Right") for k in ("Arm", "ForeArm", "Hand", "Leg", "Shin", "Foot", "ToeBase"))]
    indices = [model.skeleton.somaskel77.bone_index[k] for k in order]
    rows = poses["posed_joints"][:, indices].reshape(n, -1)
    result = [[round(float(x) * 1000) for x in row] for row in rows]
    return {"version": "joints/1", "samples": result}


if __name__ == "__main__":
    limits()
    root = Path(sys.argv[1])
    os.environ["CHECKPOINT_DIR"] = str(root)
    args = json.loads(sys.stdin.buffer.read(512))
    if set(args) != {"samples", "seed", "cm", "right"} or any(type(x) is not int for x in args.values()):
        raise ValueError("Invalid controller")
    value = generate(args, root)
    Path("sample.tmp").write_bytes(json.dumps(value, separators=(",", ":"), allow_nan=False).encode())
    os.replace("sample.tmp", "sample.json")
