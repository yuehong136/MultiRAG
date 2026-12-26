"""Author only a thin, portable composition above Blender's untouched binary layer."""

import hashlib
import json
import math
from importlib import import_module
from importlib.metadata import version
from pathlib import Path
from typing import Any

from pxr import Usd, UsdGeom, UsdLux, UsdShade, UsdSkel, UsdUtils

Meta = dict[str, Any]
TARGET = "Scene.usda"
WARDROBE = "Wardrobe"
TOOL = "openusd_composition__set_variant_selection"


def require(value: Any) -> None:
    if not value:
        raise ValueError("Scene readback mismatch")


def read(name: str) -> Meta:
    return json.loads(Path(name).read_bytes())


def write(name: str, payload: Meta) -> None:
    Path(name).write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False), encoding="utf8")


def clock(stage: Any, frames: int) -> None:
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.z)
    UsdGeom.SetStageMetersPerUnit(stage, 1.0)
    stage.SetFramesPerSecond(24)
    stage.SetTimeCodesPerSecond(24)
    stage.SetStartTimeCode(1)
    stage.SetEndTimeCode(frames)


def check_clock(stage: Any, frames: int) -> None:
    require(UsdGeom.GetStageUpAxis(stage) == UsdGeom.Tokens.z and UsdGeom.GetStageMetersPerUnit(stage) == 1)
    require(stage.GetFramesPerSecond() == stage.GetTimeCodesPerSecond() == 24)
    require(stage.GetStartTimeCode() == 1 and stage.GetEndTimeCode() == frames)


def check_portable(name: str, pictures: dict[str, str]) -> None:
    """Nothing outside this folder, and no picture other than the ones the take was approved with."""
    layers, assets, missing = UsdUtils.ComputeAllDependencies(str(Path(name).resolve()))
    require(layers and not missing)
    require({Path(item).resolve() for item in assets} == {Path(item).resolve() for item in pictures})
    for item, digest in pictures.items():
        path = Path(item)
        require(not path.is_symlink() and path.resolve().is_relative_to(Path.cwd()) and hashlib.sha256(path.read_bytes()).hexdigest() == digest)
    for layer in layers:
        require(Path(layer.realPath).resolve().is_relative_to(Path.cwd()))
        require(all(item.startswith("./") and ".." not in item for item in layer.GetExternalReferences()))


def skins(stage: Any) -> dict[str, Any]:
    return {prim.GetParent().GetName(): prim for prim in stage.Traverse() if prim.IsA(UsdGeom.Mesh) and prim.HasAPI(UsdSkel.BindingAPI)}


def visible(part: Meta, selection: str) -> bool:
    if selection != "Original" and part["part"] == "Plate":
        return selection == "Armored"
    return part["shown"]


def wardrobe(parts: Meta) -> str:
    plates = [item for item in parts.values() if item["part"] == "Plate"]
    return ("Unarmored" if any(item["shown"] for item in plates) else "Armored") if plates else "Original"


def compose(ref: Meta) -> None:
    stage = Usd.Stage.CreateNew(str(Path(TARGET).absolute()))
    clock(stage, len(ref["pose"]))
    base = stage.DefinePrim("/Stage", "Xform")
    require(base.GetReferences().AddReference("./Shot.usdc", "/Stage"))
    stage.SetDefaultPrim(base)
    if not ref["show_prop"]:
        UsdGeom.Imageable(stage.GetPrimAtPath("/Stage/Armillary")).MakeInvisible()
    parts = ref["parts"]
    require(skins(stage).keys() == parts.keys())
    options = base.GetVariantSets().AddVariantSet(WARDROBE)
    for name in dict.fromkeys(("Original", wardrobe(parts))):
        require(options.AddVariant(name) and options.SetVariantSelection(name))
        with options.GetVariantEditContext():
            for key, prim in skins(stage).items():
                if not visible(parts[key], name):
                    UsdGeom.Imageable(prim).MakeInvisible()
    require(options.SetVariantSelection("Original"))
    stage.GetRootLayer().Save()


def select(name: str) -> None:
    # Invoke the adapter's published action in-process. Do not start a TCP
    # listener or give the model the adapter's general file/scripting tools.
    from dcc_mcp_openusd.runtime import detect_runtime
    from dcc_mcp_openusd.server import OpenUsdMcpServer

    cwd = str(Path.cwd())
    server = OpenUsdMcpServer(project_dir=cwd, enable_telemetry=False, enable_gateway_failover=False, enable_file_logging=False, enable_job_persistence=False)
    require(detect_runtime().has_pxr)
    server.register_builtin_actions(include_bundled=False)
    require(server.load_skill("openusd-composition"))
    require(any(s["name"] == TOOL for s in server.list_actions("openusd")))
    path = str(Path(TARGET).absolute())
    stage = Usd.Stage.Open(path)
    require(name in stage.GetDefaultPrim().GetVariantSet(WARDROBE).GetVariantNames())
    action = import_module("dcc_mcp_openusd.skills.openusd-composition.scripts.set_variant_selection")
    result = action.main(stage_file=path, prim_path="/Stage", variant_set_name=WARDROBE, variant_name=name)
    require(result.get("success") is True)


def appearance(stage: Any, parts: Meta, name: str) -> int:
    meshes = skins(stage)
    require(len(meshes) == len(parts))
    require(stage.GetDefaultPrim().GetVariantSet(WARDROBE).GetVariantSelection() == name)
    shown = 0
    for key, value in parts.items():
        on = UsdGeom.Imageable(meshes[key]).ComputeVisibility(1) != UsdGeom.Tokens.invisible
        require(on == visible(value, name))
        shown += int(on)
    return shown


def flatten(matrix: Any) -> list[float]:
    return [matrix[i][j] for j in range(4) for i in range(4)]


def delta(values: list[float], original: list[float]) -> float:
    error = 0.0
    for x, y in zip(values, original, strict=True):
        require(math.isfinite(x) and math.isfinite(y))
        error = max(error, abs(x - y))
    return error


def check_skin(meshes: dict[str, Any], parts: Meta, bones: int) -> Meta:
    vertices = 0
    worst = 0.0
    for name, prim in meshes.items():
        binds = UsdSkel.BindingAPI(prim)
        weight = binds.GetJointWeightsPrimvar()
        indices = binds.GetJointIndicesPrimvar().ComputeFlattened(1)
        data = weight.ComputeFlattened(1)
        stride = weight.GetElementSize()
        count = len(UsdGeom.Mesh(prim).GetPointsAttr().Get(1))
        require(stride > 0 and count == parts[name]["vertices"] and len(data) == len(indices) == count * stride)
        require(min(indices) >= 0 and max(indices) < bones and all(math.isfinite(w) and w >= 0 for w in data))
        vertices += count
        for i in range(0, len(data), stride):
            worst = max(worst, abs(sum(data[i : i + stride]) - 1))
    require(worst < 1e-4)
    return {"vertices": vertices, "parts": len(meshes), "weight_error": worst}


def inspect(stage: Any, ref: Meta) -> Meta:
    poses = ref["pose"]
    check_clock(stage, len(poses))
    (skel,) = [UsdSkel.Skeleton(p) for p in stage.Traverse() if p.IsA(UsdSkel.Skeleton)]
    (camera,) = [p for p in stage.Traverse() if p.IsA(UsdGeom.Camera)]
    (star,) = [p for p in stage.Traverse() if p.GetName() == "Armillary"]
    (anim,) = [p for p in stage.Traverse() if p.IsA(UsdSkel.Animation)]
    cache = UsdSkel.Cache()
    cache.Populate(UsdSkel.Root.Find(skel.GetPrim()), Usd.PrimDefaultPredicate)
    query = cache.GetSkelQuery(skel)
    joints = [x.rsplit("/", 1)[-1] for x in query.GetJointOrder()]
    require(anim and joints and len(joints) == len(set(joints)) and set(joints) == poses[0]["bones"].keys())
    errors = {"rig": 0.0, "camera": 0.0, "prop": 0.0, "lens_mm": 0.0}
    for i, pose in enumerate(poses, 1):
        time = Usd.TimeCode(i)
        transforms = UsdGeom.XformCache(time)
        rig = transforms.GetLocalToWorldTransform(skel.GetPrim())
        for name, joint in zip(joints, query.ComputeJointSkelTransforms(time), strict=True):
            errors["rig"] = max(errors["rig"], delta(flatten(joint * rig), pose["bones"][name]))
        for key, prim in [("camera", camera), ("prop", star)]:
            errors[key] = max(errors[key], delta(flatten(transforms.GetLocalToWorldTransform(prim)), pose[key]))
        # mm in Blender vs tenths of a world unit in USD.
        lens = UsdGeom.Camera(camera).GetFocalLengthAttr().Get(time) * 100
        errors["lens_mm"] = max(errors["lens_mm"], delta([lens], [pose["focal"]]))
    require(max(errors.values()) < 0.0002)
    return {
        "frames": len(poses),
        "fps": 24,
        "bones": len(joints),
        "errors": errors,
        "camera": str(camera.GetPath()),
        "animation": str(anim.GetPath()),
        "materials": sum(p.IsA(UsdShade.Material) for p in stage.Traverse()),
        "lights": sum(p.HasAPI(UsdLux.LightAPI) for p in stage.Traverse()),
        **check_skin(skins(stage), ref["parts"], len(joints)),
    }


def run(step: str) -> None:
    ref = read("reference.json")
    option = wardrobe(ref["parts"])
    if step == "compose":
        check_clock(Usd.Stage.Open(str(Path("Shot.usdc").absolute())), len(ref["pose"]))
        compose(ref)
        select(option)
    elif step == "restore":
        stage = Usd.Stage.Open(str(Path(TARGET).absolute()))
        shown = appearance(stage, ref["parts"], option)
        write("variant.json", {"selection": option, "visible": shown})
        select("Original")
    else:
        stage = Usd.Stage.Open(str(Path(TARGET).absolute()))
        check_portable(TARGET, ref["textures"])
        show_prop = UsdGeom.Imageable(stage.GetPrimAtPath("/Stage/Armillary")).ComputeVisibility(1) != UsdGeom.Tokens.invisible
        require(show_prop == ref["show_prop"])
        shown = appearance(stage, ref["parts"], "Original")
        receipt = {"tool": TOOL, "transport": "adapter-in-process", "first": read("variant.json"), "restored": {"selection": "Original", "visible": shown}}
        versions = {k: version(k) for k in ("usd-core", "dcc-mcp-core", "dcc-mcp-openusd", "opentimelineio")}
        audit = inspect(stage, ref)
        binding = ref["binding"]
        require(all(binding[k] == audit[k] for k in ("bones", "vertices", "parts")))
        require(binding["version"] == version("dcc-mcp-blender"))
        write(
            "Validation.json",
            {
                "projection": ref["projection"],
                "versions": {"bpy": ref["version"], **versions},
                "wardrobe": receipt,
                "prop_visible": show_prop,
                "binding": binding,
                "textures": ref["textures"],
                **audit,
            },
        )
