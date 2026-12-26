"""Reconstruct a registered humanoid into native edit bones, weighted meshes and PBR materials."""

import hashlib
import json
import struct
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import bpy
import numpy as np
from mathutils import Vector

Json = dict[str, Any]
DTYPES = {5121: "u1", 5123: "<u2", 5125: "<u4", 5126: "<f4"}
COLORS = {"ivory": ("e8ddc1", "ebe0cf", "9e7045"), "plum": ("ae506b", "71384c", "ffbd88")}


def rgb(hexadecimal: str) -> tuple[float, ...]:
    srgb = np.frombuffer(bytes.fromhex(hexadecimal), np.uint8) / 255
    return tuple(float(x) for x in np.where(srgb > 0.04045, ((srgb + 0.055) / 1.055) ** 2.4, srgb / 12.92))


def blender(v: Any) -> Vector:
    return Vector((v[0], -v[2], v[1]))


class Source:
    """Only the curated humanoid glTF layout is supported. Never called on an upload."""

    def __init__(self, path: Path):
        raw = path.read_bytes()
        size = struct.unpack_from("<I", raw, 12)[0]
        self.gltf = json.loads(raw[20 : 20 + size])
        self.binary = memoryview(raw)[28 + size :]
        self.bones = self.gltf["skins"][0]["joints"]
        nodes = self.gltf["nodes"]
        self.names = [nodes[j]["name"] for j in self.bones]
        self.parents = {nodes[child]["name"]: nodes[i]["name"] for i in self.bones for child in nodes[i].get("children", [])}
        self.local = {nodes[i]["name"]: np.array(nodes[i]["translation"]) for i in self.bones}

    def read(self, index: int) -> np.ndarray:
        acc = self.gltf["accessors"][index]
        view = self.gltf["bufferViews"][acc["bufferView"]]
        start = view.get("byteOffset", 0)
        return np.frombuffer(self.binary[start : start + view["byteLength"]], DTYPES[acc["componentType"]]).reshape(acc["count"], -1)

    def absolute(self, name: str) -> np.ndarray:
        p = self.local[name]
        if name not in self.parents:
            return p
        return p + self.absolute(self.parents[name])


def shape(points: np.ndarray, look: Json) -> np.ndarray:
    # Match the editor's rest map before binding. No geometry is inferred from photographs.
    p = points.astype(np.float64)
    x, y, z = p.T.copy()
    face = np.clip((y - 1.54) / 0.07, 0, 1) * np.clip((z + 0.105) / 0.083, 0, 1)
    arm = np.clip((y - 0.94) / 0.205, 0, 1) * np.clip((1.52 - y) / 0.115, 0, 1)
    pony = np.clip((-z - 0.03) / 0.15, 0, 1) * np.clip((y - 1.35) / 0.14, 0, 1)
    length = pony * (look["hair"] / 100 - 1)
    p[:, 0] += np.sign(x) * np.clip(np.abs(x) - 0.036, 0, 0.158) * arm * (look["shoulders"] / 100 - 1)
    p[:, 0] += x * (face * (look["face"] / 100 - 1) + length * 0.58)
    p[:, 2] += (z + 0.024) * length
    p[:, 1] = (y + (y - 1.756) * length) * look["height"] / 100
    return p


def anchors(source: Source, take: Json) -> dict[str, Vector]:
    rest = shape(np.array([source.absolute(k) for k in source.names]), take["look"])
    for i, k in enumerate(source.names):
        if k in take["bind"]:
            rest[i] += np.array([take["bind"][k][a] for a in "xyz"]) * 0.001
    return {k: blender(v) for k, v in zip(source.names, rest, strict=True)}


def rig(source: Source, take: Json, group: Any, prefix: str) -> Any:
    points = anchors(source, take)
    arm = bpy.data.armatures.new(prefix + "_Skeleton")
    actor = bpy.data.objects.new(prefix + "_Rig", arm)
    group.objects.link(actor)
    actor.show_in_front = True
    actor["cairvo_figure"] = take["rig"]
    arm.display_type = "OCTAHEDRAL"
    bpy.context.view_layer.objects.active = actor
    actor.select_set(True)
    bpy.ops.object.mode_set(mode="EDIT")
    bones = {key: arm.edit_bones.new(key) for key in points}
    for name, bone in bones.items():
        bone.head = points[name]
        children = [k for k, parent in source.parents.items() if parent == name]
        parent = source.parents.get(name)
        target = next((k for k in children if k in ("Spine", "Neck", "Head") or k.endswith("HandMiddle1")), None)
        if name == "Head":
            bone.tail = bone.head + Vector((0, -0.02, 0.188))
        elif target or children:
            bone.tail = points[target or children[0]]
        elif parent:
            length = 0.11 if name in ("ScarfEnd", "PonyEnd") else 0.044 if name.endswith("ToeBase") else 0.018
            bone.tail = bone.head + (bone.head - points[parent]).normalized() * length
        if parent:
            bone.parent = bones[parent]
        bone.use_deform = True
        if name in take["bind"]:
            bone["cairvo_gain"] = take["bind"][name]["influence"]
    bpy.ops.object.mode_set(mode="OBJECT")
    if len(arm.bones) != len(source.bones) or any(b.length < 0.001 for b in arm.bones):
        raise ValueError("Unexpected armature")
    return actor


def pbr(name: str, tone: tuple[float, ...], metal: float, rough: float, glow: float = 0.0) -> Any:
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    shader = mat.node_tree.nodes.get("Principled BSDF")
    shader.inputs["Base Color"].default_value = (*tone, 1.0)
    shader.inputs["Metallic"].default_value = metal
    shader.inputs["Roughness"].default_value = rough
    if glow:
        shader.inputs["Emission Color"].default_value = (*tone, 1.0)
        shader.inputs["Emission Strength"].default_value = glow
    mat.diffuse_color = (*tone, 1.0)
    return mat


def picture(source: Source, index: int) -> Any:
    """A sheet embedded by the host. Packed, so the project file and every export carry it."""
    spec = source.gltf["images"][source.gltf["textures"][index]["source"]]
    view = source.gltf["bufferViews"][spec["bufferView"]]
    data = bytes(source.binary[view["byteOffset"] : view["byteOffset"] + view["byteLength"]])
    image = bpy.data.images.new(spec["name"], 8, 8)
    image.pack(data=data, data_len=len(data))
    image.source = "FILE"
    if not all(image.size) or image.colorspace_settings.name != "sRGB":
        raise ValueError("Unreadable picture")
    return image


def pictures(objects: Iterable[Any]) -> dict[str, str]:
    """Digest of every sheet these objects wear."""
    nodes = (node for ob in objects if ob.type == "MESH" for mat in ob.data.materials for node in mat.node_tree.nodes)
    return {node.image.name: hashlib.sha256(node.image.packed_file.data).hexdigest() for node in nodes if node.type == "TEX_IMAGE"}


def weld(columns: list[np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
    """Rejoin vertices a flat sheet had to repeat along a cut, in their first order. The skin and the shading stay whole."""
    _, first, member = np.unique(np.concatenate([c.astype(np.float64) for c in columns], axis=1), axis=0, return_index=True, return_inverse=True)
    order = np.argsort(first)
    return first[order], np.argsort(order)[member.ravel()]


def surface(source: Source, primitive: Json, mesh: Any, palette: str, keep: Any = slice(None)) -> None:
    spec = source.gltf["materials"][primitive["material"]]
    name = spec["name"]
    p = spec["pbrMetallicRoughness"]
    tone = p["baseColorFactor"][:3]
    channel = next((i for i, key in enumerate(("Jade", "Armor", "Gold")) if name.startswith(key)), None)
    worn = p.get("baseColorTexture")
    dye = rgb(COLORS[palette][channel]) if channel is not None and palette in COLORS and not worn else None
    mat = pbr(name, tuple(dye or tone), p["metallicFactor"], p["roughnessFactor"], 0.38 if name == "Stone" else 0.0)
    mesh.materials.append(mat)
    if worn:
        node = mat.node_tree.nodes.new("ShaderNodeTexImage")
        node.image = picture(source, worn["index"])
        node.extension = "EXTEND"
        mat.node_tree.links.new(node.outputs["Color"], mat.node_tree.nodes.get("Principled BSDF").inputs["Base Color"])
    if "COLOR_0" in primitive["attributes"]:
        rgba = source.read(primitive["attributes"]["COLOR_0"])[keep].astype(np.float32) / 65535
        if dye:
            rgba[:, :3] *= np.array(dye) * (6 if channel == 0 else 2.9)
        vcol = mesh.color_attributes.new(name="Pigment", type="FLOAT_COLOR", domain="POINT")
        vcol.data.foreach_set("color", rgba.clip(0, 1).ravel())
        color = mat.node_tree.nodes.new("ShaderNodeVertexColor")
        color.layer_name = vcol.name
        shader = mat.node_tree.nodes.get("Principled BSDF")
        mat.node_tree.links.new(color.outputs[0], shader.inputs["Base Color"])


def construct(path: Path, take: Json, prefix: str) -> Json:
    source = Source(path)
    collection = bpy.data.collections.new("01 · " + prefix)
    bpy.context.scene.collection.children.link(collection)
    arm = rig(source, take, collection, prefix)
    gain = np.exp2(np.array([take["bind"].get(name, {}).get("influence", 0) for name in source.names]) / 30)
    maximum = 0.0
    vertices = 0
    triangles = 0
    compartments = {}
    for key in ("Figure", "Plate", "Banner"):
        group = bpy.data.collections.new(key)
        collection.children.link(group)
        compartments[key] = group
    for spec in source.gltf["meshes"]:
        name = spec["name"]
        part = "Plate" if name.endswith("Plate") else "Banner" if name.endswith("Banner") else "Figure"
        prim = spec["primitives"][0]
        attrib = prim["attributes"]
        keep: Any = slice(None)
        faces = source.read(prim["indices"]).reshape(-1, 3)
        sheet = None
        if "TEXCOORD_0" in attrib:
            sheet = source.read(attrib["TEXCOORD_0"])[faces.ravel()]
            keep, member = weld([source.read(attrib[key]) for key in ("POSITION", "JOINTS_0", "WEIGHTS_0", "COLOR_0") if key in attrib])
            faces = member[faces]
        points = shape(source.read(attrib["POSITION"])[keep], take["look"])
        points = points[:, [0, 2, 1]]
        points[:, 1] *= -1
        mesh = bpy.data.meshes.new(name)
        mesh.from_pydata(points.tolist(), [], faces.tolist())
        mesh.update()
        mesh.polygons.foreach_set("use_smooth", np.ones(len(faces), dtype=bool))
        if sheet is not None:
            # glTF counts rows from the top, Blender from the bottom.
            mesh.uv_layers.new(name="Sheet").data.foreach_set("uv", np.stack([sheet[:, 0], 1 - sheet[:, 1]], axis=1).astype(np.float32).ravel())
        ob = bpy.data.objects.new(prefix + "_" + name, mesh)
        ob["part"] = part
        compartments[part].objects.link(ob)
        ob.parent = arm
        surface(source, prim, mesh, take["look"]["palette"], keep)
        skin = ob.modifiers.new(name=prefix + " Skin", type="ARMATURE")
        skin.object = arm
        joints = source.read(attrib["JOINTS_0"])[keep]
        weights = source.read(attrib["WEIGHTS_0"])[keep] * gain[joints]
        weights /= weights.sum(axis=1, keepdims=True)
        if not np.isfinite(weights).all() or weights.min() < 0:
            raise ValueError("Invalid skin weights")
        maximum = max(maximum, float(np.max(abs(weights.sum(axis=1) - 1))))
        for b in np.unique(joints[weights > 0]):
            group = ob.vertex_groups.new(name=source.names[int(b)])
            rows, cols = np.where((joints == b) & (weights > 0))
            influence = weights[rows, cols]
            rigid = rows[influence == 1].tolist()
            if rigid:
                group.add(rigid, 1.0, "REPLACE")
            for item in np.where(influence < 1)[0]:
                group.add([int(rows[item])], float(influence[item]), "REPLACE")
        if (part == "Banner" and not take["look"]["scarf"]) or (part == "Plate" and not take["look"]["armor"]):
            ob.hide_render = True
            ob.hide_set(True)
        vertices += len(points)
        triangles += len(faces)
    return {
        "bones": len(arm.data.bones),
        "vertices": vertices,
        "triangles": triangles,
        "parts": {name: len(g.objects) for name, g in compartments.items()},
        "weight_error": maximum,
        "surfaces": pictures(arm.children),
    }
