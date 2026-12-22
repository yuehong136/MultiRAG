"""Native, editable sets and practical lights. Metres, Z-up in Blender."""

from math import cos, pi, sin
from random import Random
from typing import Any

import bpy
from geometry import pbr, rgb
from mathutils import Vector


def solid(group: Any, name: str, mat: Any, coords: list[Any], faces: list[Any], parent: Any = None) -> Any:
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(coords, [], faces)
    mesh.materials.append(mat)
    obj = bpy.data.objects.new(name, mesh)
    group.objects.link(obj)
    obj.parent = parent
    return obj


def sphere(group: Any, name: str, mat: Any, center: tuple[float, float, float], radius: float, parent: Any = None) -> Any:
    import bmesh

    mesh = bpy.data.meshes.new(name)
    bm = bmesh.new()
    bmesh.ops.create_icosphere(bm, subdivisions=3, radius=radius)
    bm.to_mesh(mesh)
    bm.free()
    mesh.materials.append(mat)
    mesh.polygons.foreach_set("use_smooth", [True] * len(mesh.polygons))
    ob = bpy.data.objects.new(name, mesh)
    group.objects.link(ob)
    ob.location = center
    ob.parent = parent
    return ob


def halo(group: Any, material: Any, x: float, y: float, z: float, r: float, width: float, rx: float = 0, ry: float = 0, parent: Any = None) -> Any:
    n, steps = (128, 8) if r > 0.3 else (64, 8)
    vertices = []
    faces = []
    for i in range(n):
        for j in range(steps):
            a = i * 2 * pi / n
            b = j * 2 * pi / steps
            radius = r + width * cos(b)
            vertices.append((radius * cos(a), radius * sin(a), width * sin(b)))
            bottom = i * steps
            next_row = (i + 1) % n * steps
            k = (j + 1) % steps
            faces.append((bottom + j, next_row + j, next_row + k, bottom + k))
    obj = solid(group, "Orbit", material, vertices, faces, parent)
    obj.location = (x, y, z)
    obj.rotation_euler = (rx, ry, 0)
    obj.data.polygons.foreach_set("use_smooth", [True] * len(faces))
    return obj


def fixture(group: Any, name: str, point: tuple[float, float, float], strength: float, color: str, size: float, parent: Any = None) -> Any:
    data = bpy.data.lights.new(name, type="POINT" if parent else "AREA")
    data.energy = strength
    data.color = rgb(color)
    if not parent:
        data.shape = "DISK"
        data.size = size
    else:
        data.shadow_soft_size = size
    ob = bpy.data.objects.new(name, data)
    group.objects.link(ob)
    ob.parent = parent
    ob.location = point
    if not parent:
        ob.rotation_euler = (Vector((0, 0, 1.23)) - ob.location).to_track_quat("-Z", "Y").to_euler()
    return ob


def landscape(group: Any, night: bool, bronze: Any) -> None:
    rng = Random(46)
    gold = pbr("Lantern", rgb("ffd68f"), 0, 0.6, 4.0)
    moon = pbr("Sky disc", rgb("ffbb78" if night else "ffe2b1"), 0, 0.64, 2.6)
    sphere(group, "Moon", moon, (5.4, 12, 4.1), 1.29)
    if night:
        shadow = pbr("Umbra", rgb("17132c"), 0, 0.97)
        sphere(group, "Eclipse", shadow, (5.08, 10.84, 3.84), 1.12)
    for i in range(2):
        halo(group, moon, 5.4, 12.0, 4.1, 1.53 + 0.08 * i, 0.008, pi / 2)
    # Three successive layers of painted basalt hills, modelled all around the stage.
    for index in range(3):
        tint = (("866165", "594250", "392d43") if night else ("617e8c", "385c72", "19394c"))[index]
        mat = pbr("Ridges", rgb(tint), 0, 0.95, 0.52)
        count = 384
        vertices = []
        faces = []
        for j in range(count):
            a = 2 * pi * j / count
            radius = 9.4 - 2 * index + 0.3 * cos(4 * a + index)
            h = 2.26 - 0.52 * index + 0.52 * cos(8 * a + index) + 0.15 * cos(21 * a) + 0.23 * rng.random()
            if h < 0.43:
                h = 0.43
            for r, z in [(radius, h), (radius - 0.67, 0.31 * h), (radius - 1.15, -2.2)]:
                vertices.append((r * sin(a), r * cos(a), z))
            for k in range(2):
                u = 3 * j + k
                v = (3 * (j + 1)) % (count * 3) + k
                faces.append((u, v, v + 1, u + 1))
        solid(group, "Horizon", mat, vertices, faces)
    # Needle stars and distant lanterns share one mesh.
    vertices = []
    faces = []
    for i in range(330):
        a = 2 * pi * rng.random()
        r = 15 if i < 250 else 4.36
        h = 2.6 + rng.random() * 10 if i < 250 else 0.15 + 0.70 * rng.random()
        size = (0.009 + 0.016 * rng.random()) * (1 if i < 250 else 0.5)
        x, y = sin(a) * r, cos(a) * r
        offset = len(vertices)
        vertices.extend([(x + size, y, h), (x - size, y, h), (x, y + size, h), (x, y, h + 1.7 * size)])
        faces.extend(tuple(offset + j for j in row) for row in [(0, 1, 2), (0, 3, 1), (0, 2, 3), (1, 3, 2)])
    solid(group, "Witness lights", gold, vertices, faces)
    for i in range(40):
        a = 2 * pi * i / 40
        x, y = sin(a) * 2.91, cos(a) * 2.91
        top = 0.57 if i % 5 == 0 else 0.43
        r = 0.027 if i % 5 == 0 else 0.011
        solid(
            group,
            "Baluster",
            bronze,
            [(x + r * cos(j * pi / 4), y + r * sin(j * pi / 4), h) for h in (0, top) for j in range(8)],
            [(k, (k + 1) % 8, (k + 1) % 8 + 8, k + 8) for k in range(8)] + [tuple(range(8, 16))],
        )
        if i % 5 == 0:
            sphere(group, "Beacon", gold, (x, y, 0.62), 0.029)
            halo(group, bronze, x, y, 0.62, 0.058, 0.006, pi / 2, a)
    for z in (0.12, 0.39, 0.42):
        halo(group, bronze, 0, 0, z, 2.91, 0.018 if z != 0.39 else 0.006)


def create_stage(take: dict[str, Any]) -> dict[str, Any]:
    sc = bpy.context.scene

    def group(name: str) -> Any:
        collection = bpy.data.collections.new(name)
        sc.collection.children.link(collection)
        return collection

    instrument = group("02 · Armillary")
    set_group = group("03 · Set")
    lamps = group("04 · Light and optics")
    night = take["set"] == "eclipse"
    neutral = take["set"] == "cyclorama"
    bronze = pbr("Brass", rgb("ce995d"), 0.71, 0.32)
    bright = pbr("Engraving", rgb("f7c979"), 0.66, 0.31, 0.46)
    star = bpy.data.objects.new("Armillary", None)
    instrument.objects.link(star)
    star.empty_display_size = 0.095
    core = pbr("Quartz", rgb("5cf8d4"), 0.25, 0.22, 2.4)
    sphere(instrument, "Prism", core, (0, 0, 0), 0.037, star)
    halo(instrument, bright, 0, 0, 0, 0.082, 0.004, 1.44, 0.0, star)
    halo(instrument, bronze, 0, 0, 0, 0.069, 0.006, 0.14, 0.65, star)
    halo(instrument, bright, 0, 0, 0, 0.057, 0.003, 1.14, 1.45, star)
    halo(instrument, bronze, 0, 0, 0, 0.088, 0.0018, 0.1, -0.21, star)
    for i in (-1, 1):
        sphere(instrument, "Pin", bright, (0, 0, 0.087 * i), 0.0095, star)
    fixture(instrument, "Starlight", (0, 0, 0), 0.85, "70ffe4", 0.07, star)
    if take["prop"] == "off":
        for child in instrument.objects:
            child.hide_render = True
            child.hide_set(True)
    sc.world = bpy.data.worlds.new("Skylight")
    sc.world.use_nodes = True
    bg = sc.world.node_tree.nodes.get("Background")
    bg.inputs[0].default_value = (*rgb("a4aec2" if neutral else "665477" if night else "467497"), 1.0)
    bg.inputs[1].default_value = 0.68 if neutral else 0.44
    floor = pbr("Stone floor", rgb("98999f" if neutral else "291d33" if night else "152737"), 0.25, 0.37)
    r = 75 if neutral else 3.15
    solid(set_group, "Stage", floor, [(r * cos(i * 2 * pi / 128), r * sin(i * 2 * pi / 128), 0) for i in range(128)], [tuple(range(128))])
    if not neutral:
        landscape(set_group, night, bronze)
        for radius in [0.633, 0.69, 1.34, 1.38, 2.88]:
            halo(set_group, bronze, 0, 0, 0.001, radius, 0.004)
        marks = []
        for i in range(112):
            a = i * 2 * pi / 112
            marks.extend(((r * cos(b), r * sin(b), 0.002) for b, r in [(a, 0.7), (a + 0.005, 0.7), (a + 0.005, 0.739 + (i % 7 == 0) * 0.066), (a, 0.739 + (i % 7 == 0) * 0.066)]))
        solid(set_group, "Graduations", bronze, marks, [tuple(range(k, k + 4)) for k in range(0, len(marks), 4)])
    key = fixture(lamps, "Key", (1, -2, 3.2), 125, "fff1df", 2.34)
    rim = fixture(lamps, "Rim", (-1.45, 1.42, 2.50), 150, "ff925b" if night else "ffc380", 1.35)
    fixture(lamps, "Bounce", (-1.36, -1.75, 1.81), 41, "acdaff", 1.76)
    fixture(lamps, "Cool edge", (1.35, 1.1, 2.18), 95, "89c5ff", 1.22)
    camera = bpy.data.objects.new("Shot", bpy.data.cameras.new("Optics"))
    camera.data.sensor_fit = "HORIZONTAL"
    camera.data.sensor_width = 36
    camera.data.clip_start = 0.01
    lamps.objects.link(camera)
    sc.camera = camera
    return {"camera": camera, "star": star, "key": key, "rim": rim}
