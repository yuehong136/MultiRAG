"""Bake the 24 fps control rig into native armature, lens, light and prop tracks."""

from math import cos, pi, sin
from typing import Any

import bpy
from geometry import blender
from mathutils import Euler, Matrix, Quaternion, Vector
from scenery import create_stage

Json = dict[str, Any]
X, Y, Z = Vector((1, 0, 0)), Vector((0, 1, 0)), Vector((0, 0, 1))
CONVERT = Quaternion(X, pi / 2)
SIDES = [("Left", "L", 1), ("Right", "R", -1)]


def sample(row: list[Json], frame: int) -> float:
    if frame <= row[0]["frame"]:
        return float(row[0]["value"])
    for a, b in zip(row, row[1:], strict=False):
        if frame < b["frame"]:
            t = (frame - a["frame"]) / (b["frame"] - a["frame"])
            if a["ease"] == "smooth":
                t = t**2 * (3 - 2 * t)
            if a["ease"] == "hold":
                t = 0.0
            return float(a["value"] + (b["value"] - a["value"]) * t)
    return float(row[-1]["value"])


def evaluate(take: Json, frame: int, rest: Json) -> Json:
    tracks = dict(take["tracks"])
    for pickup in take.get("pickups", []):
        if pickup["start"] <= frame < pickup["end"]:
            tracks.update(pickup["tracks"])
    return {**rest, **{k: sample(row, frame) for k, row in tracks.items()}}


def rotate(axis: Vector, degrees: float) -> Quaternion:
    return Quaternion(axis, degrees * pi / 180)


def euler(x: float, y: float, z: float) -> Quaternion:
    return Euler((x * pi / 180, y * pi / 180, z * pi / 180), "ZXY").to_quaternion()


def axes(upper: Vector, fore: Vector) -> tuple[Quaternion, Quaternion]:
    x = fore.cross(upper).normalized()

    def basis(d: Vector) -> Quaternion:
        y = -d.normalized()
        return Matrix([x, y, x.cross(y).normalized()]).transposed().to_quaternion()

    return basis(upper), basis(fore)


def viewer(v: Vector) -> Vector:
    return Vector((v.x, v.z, -v.y))


class ControlRig:
    def __init__(self, arm: Any, take: Json) -> None:
        self.arm = arm
        self.take = take
        self.offset = Vector((0, 0, 0))
        self.parents = {b.name: b.parent.name for b in arm.data.bones if b.parent}
        self.rest = {b.name: viewer(b.head_local) for b in arm.data.bones}
        self.local = {k: v - self.rest[self.parents[k]] if k in self.parents else v for k, v in self.rest.items()}
        self.axis = {b.name: b.matrix_local.to_quaternion().inverted() @ CONVERT for b in arm.data.bones}
        self.frames = {k: axes(self.local[k + "ForeArm"], self.local[k + "Hand"]) for k, _, _ in SIDES}
        self.rot = {k: Quaternion() for k in self.rest}
        self.prev: dict[str, Quaternion] = {}

    def absolute(self, name: str) -> tuple[Vector, Quaternion]:
        if name not in self.parents:
            return self.rest[name] + self.offset, self.rot[name]
        point, q = self.absolute(self.parents[name])
        return point + q @ self.local[name], q @ self.rot[name]

    def pose(self, p: Json) -> None:
        r = self.rot
        r["Hips"] = rotate(Y, p["turn"])
        for name, k in [("Spine", 0.24), ("Spine1", 0.38), ("Spine2", 0.38)]:
            r[name] = euler(p["bow"] * k, p["twist"] * k, -p["lean"] * k)
        r["Neck"] = euler(p["nod"] * 0.27, p["look"] * 0.31, p["tilt"] * 0.28)
        r["Head"] = euler(p["nod"] * 0.73, p["look"] * 0.69, p["tilt"] * 0.72)
        r["Pony"] = euler(-p["nod"] * 0.34, p["pony"] * 0.68, -p["tilt"] * 0.59)
        r["PonyEnd"] = euler(p["pony"] * 0.37, p["pony"] * 0.43, p["pony"] * 0.15)
        r["Scarf"] = euler(p["silk"] * 0.31, p["silk"] * 0.78, 0)
        r["ScarfEnd"] = euler(p["silk"] * 0.62, p["silk"] * 0.29, p["silk"] * 0.32)
        self.offset = Vector((p["shift"] / 100, 0, p["depth"] / 100))
        floor = 100.0
        for key, s, d in SIDES:
            upper, fore = self.frames[key]
            wrist = key + "Hand"
            r[key + "Shoulder"] = rotate(Z, d * p["clavicle" + s])
            r[key + "Arm"] = rotate(X, -p["lift" + s]) @ rotate(Z, d * p["open" + s]) @ rotate(Y, d * p["swivel" + s]) @ upper.inverted()
            r[key + "ForeArm"] = upper @ rotate(X, -p["bend" + s]) @ rotate(Y, d * p["roll" + s]) @ fore.inverted()
            r[wrist] = fore @ rotate(Z, -d * p["wrist" + s]) @ fore.inverted()
            g = p["grip" + s]
            for digit, ratio in (("Index", 0.87), ("Middle", 1.0), ("Ring", 1.0), ("Pinky", 1.04)):
                for i, curl in enumerate([g * ratio * 0.66 - 12, g * ratio * 0.84, g * ratio * 0.43], 1):
                    r[wrist + digit + str(i)] = fore @ rotate(Z, -d * curl) @ fore.inverted()
            r[wrist + "Thumb1"] = fore @ rotate(X, g * 0.37) @ fore.inverted()
            r[wrist + "Thumb2"] = fore @ rotate(X, g * 0.31) @ fore.inverted()
            r[wrist + "Thumb3"] = fore @ rotate(Z, -d * g * 0.24) @ fore.inverted()
            stride = p["stride" + s]
            knee = p["knee" + s]
            spread = d * (p["stance" + s] - 4)
            r[key + "UpLeg"] = euler(-stride, 0, spread)
            r[key + "Leg"] = rotate(X, knee - 4)
            r[key + "Foot"] = euler(stride - knee + 4 + p["heel" + s], 0, -spread)
            point, angle = self.absolute(key + "Foot")
            for i in (-0.027, 0.027):
                for z in (0.008, 0.19):
                    offset = Vector((d * 0.18 + i, -0.004 * self.take["look"]["height"] / 100, z)) - self.rest[key + "Foot"]
                    floor = min(floor, (point + angle @ offset).y)
        self.offset.y = p["rise"] / 100 - floor

    def ball(self, p: Json) -> Vector:
        side = self.take["prop"]
        if side in ("free", "off"):
            return Vector((0.43, 1.39 + p["float"] / 100, 0.19))
        hand = side.title() + "Hand"
        a = self.absolute(hand + "Index1")[0]
        b = self.absolute(hand + "Pinky1")[0]
        return a.lerp(b, 0.42) + Vector((0, 0.146 + p["float"] / 100, 0))

    def bake(self, frame: int) -> None:
        for name, transform in self.rot.items():
            bone = self.arm.pose.bones[name]
            bone.rotation_mode = "QUATERNION"
            local = self.axis[name]
            q = local @ transform @ local.inverted()
            if name in self.prev and q.dot(self.prev[name]) < 0:
                q.negate()
            self.prev[name] = q
            bone.rotation_quaternion = q
            bone.keyframe_insert("rotation_quaternion", frame=frame, group=name)
            if name == "Hips":
                bone.location = local @ self.offset
                bone.keyframe_insert("location", frame=frame, group=name)


def photograph(p: Json, stage: Json, position: Vector, frame: int) -> None:
    az = p["orbit"] * pi / 180
    el = p["elevation"] * pi / 180
    origin = blender((p["pan"] / 100, p["target"] / 100, 0))
    camera = stage["camera"]
    camera.location = origin + blender((sin(az) * cos(el), sin(el), cos(az) * cos(el))) * (p["distance"] / 100)
    camera.rotation_mode = "QUATERNION"
    camera.rotation_quaternion = (origin - camera.location).to_track_quat("-Z", "Y") @ rotate(Z, p["bank"])
    camera.data.lens = p["lens"]
    camera.data.keyframe_insert("lens", frame=frame)
    star = stage["star"]
    star.location = blender(position)
    star.rotation_mode = "QUATERNION"
    star.rotation_quaternion = rotate(Z, p["orb"]) @ rotate(X, 19) @ rotate(Y, p["orb"] * 0.4)
    for ob in (camera, star):
        ob.keyframe_insert("location", frame=frame)
        ob.keyframe_insert("rotation_quaternion", frame=frame)
    sun = p["sun"] * pi / 180
    key = stage["key"]
    key.location = (2.5 * sin(sun), -2.5 * cos(sun), 3.25)
    key.rotation_mode = "QUATERNION"
    key.rotation_quaternion = (Vector((0, 0, 1.14)) - key.location).to_track_quat("-Z", "Y")
    key.keyframe_insert("location", frame=frame)
    key.keyframe_insert("rotation_quaternion", frame=frame)
    key.data.energy = 1.39 * p["power"]
    key.data.keyframe_insert("energy", frame=frame)
    rim = stage["rim"]
    rim.data.energy = 1.81 * p["edge"]
    rim.data.keyframe_insert("energy", frame=frame)


def animate(take: Json, orientation: str, rest: Json, profile: Json) -> Json:
    scene = bpy.context.scene
    scene.frame_start = 1
    scene.frame_end = take["frames"]
    scene.render.fps = 24
    scene.render.resolution_percentage = 100
    scene.render.resolution_x, scene.render.resolution_y = {"wide": (960, 540), "tall": (540, 960), "square": (720, 720)}[orientation]
    prefix = profile["prefix"]
    arm = bpy.data.objects[prefix + "_Rig"]
    rig = ControlRig(arm, take)
    stage = create_stage(take)
    for i in range(take["frames"]):
        pose = evaluate(take, i, rest)
        rig.pose(pose)
        rig.bake(i + 1)
        photograph(pose, stage, rig.ball(pose), i + 1)
    for ob in (arm, stage["camera"], stage["star"]):
        action = ob.animation_data.action
        action.name = prefix + " · " + ob.name
        for layer in action.layers:
            for strip in layer.strips:
                for bag in strip.channelbags:
                    for curve in bag.fcurves:
                        for key in curve.keyframe_points:
                            key.interpolation = "LINEAR"
    probes = []
    peak = 0.0
    check = bpy.data.objects[prefix + "_" + profile["probe"]]
    region = [v.index for v in check.data.vertices if (v.co - arm.data.bones["LeftForeArm"].head_local).length < 0.074]
    if not region:
        raise ValueError("Missing elbow influences")
    for i in sorted({0, take["frames"] // 2, take["frames"] - 1}):
        scene.frame_set(i + 1)
        rig.pose(evaluate(take, i, rest))
        wrist = arm.pose.bones["LeftHand"].head
        error = (viewer(wrist) - rig.absolute("LeftHand")[0]).length
        if error > 0.0002:
            raise ValueError("Armature drift")
        skin = check.evaluated_get(bpy.context.evaluated_depsgraph_get()).data
        elbow = arm.pose.bones["LeftForeArm"].head
        peak = max(peak, max((skin.vertices[j].co - elbow).length for j in region))
        probes.append({"frame": i, "wrist": list(viewer(wrist)), "star": list(viewer(stage["star"].location)), "camera": list(viewer(stage["camera"].location))})
    scene.frame_set(1)
    bpy.context.view_layer.objects.active = arm
    for area in bpy.context.screen.areas if bpy.context.screen else []:
        if area.type == "VIEW_3D":
            area.spaces.active.region_3d.view_perspective = "CAMERA"
    return {"probes": probes, "frames": take["frames"], "elbow_vertices": len(region), "elbow_radius": round(peak, 6)}
