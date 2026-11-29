"""Add the source-fitted road and terrain to a copy of the building review scene."""
import json
from pathlib import Path
import sys

import bpy
from mathutils import Vector
from mathutils.bvhtree import BVHTree
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from build_building_review import curve_object, material, mesh_object
from collect_build_data import digest


def main():
    source = ROOT / "gis/pilot_road/pilot_road.npz"
    manifest = json.loads(source.with_name("manifest.json").read_text(encoding="utf-8"))
    if manifest["mesh_sha256"] != digest(source):
        raise ValueError("Road mesh does not match its source manifest")
    base = ROOT / "blender/HK01_KamTin_BUILDING_REVIEW.blend"
    bpy.ops.wm.open_mainfile(filepath=str(base))
    bpy.context.preferences.filepaths.save_version = 0
    scene = bpy.context.scene
    for name in ("REFERENCE_TERRAIN", "ROAD_REFERENCE", "REVIEW_OUTLINES"):
        reference = bpy.data.collections[name]
        reference.hide_render = reference.hide_viewport = True

    collection = bpy.data.collections.new("PILOT_ROAD_AND_TERRAIN")
    scene.collection.children.link(collection)
    reviews = bpy.data.collections.new("INTERPOLATED_EDGES")
    scene.collection.children.link(reviews)
    asphalt = material("PILOT_ASPHALT_REVIEW", (.078, .087, .094, 1))
    photo = material("PILOT_ORTHOPHOTO", (.7, .7, .7, 1),
                     ROOT / "gis/high_quality_full_loop/full_loop_orthophoto.jpg")
    amber = material("EDGE_REVIEW_AMBER", (.9, .37, .04, 1))
    with np.load(source) as arrays:
        road = mesh_object("PILOT_ASPHALT", arrays["road_xyz"], arrays["road_faces"], collection, asphalt)
        ground = mesh_object("PILOT_TERRAIN", arrays["terrain_xyz"], arrays["terrain_faces"],
                             collection, photo, uv=arrays["terrain_uv"])
        road["source_mesh_sha256"] = manifest["mesh_sha256"]
        road["surface_role"] = "Continuous through-road geometry prepared for collision review"
        ground["surface_role"] = "LiDAR context trimmed to the pilot road outline"
        sections = arrays["sections_xyz"]
        interpolated = arrays["interpolated"]
    for side, column in ((0, 0), (1, -1)):
        missing = interpolated[:, side]
        indices = np.flatnonzero(missing[:-1] != missing[1:]) + 1
        for start, stop in indices.reshape(-1, 2):
            points = sections[start-1:stop+1, column] + [0, 0, .06]
            curve_object(f"EDGE_REVIEW_{side}_{start}", points, .035, reviews, amber)

    scene["stage"] = "Kam Tin checkpoint 1–2 road and terrain authoring review"
    readme = bpy.data.texts["READ_ME_FIRST.txt"]
    readme.clear()
    readme.write("Kam Tin checkpoint 1–2 road review. One unit is one metre.\n"
                 "Asphalt follows iB1000 road margins and a smoothed LiDAR road profile.\n"
                 "Amber lines mark interpolated widths where side roads open out.\n"
                 "Open ROAD_REFERENCE or REVIEW_OUTLINES to inspect earlier references.\n"
                 "Lands Department / CEDD / HKSAR Government and OpenStreetMap contributors.\n")
    camera = scene.camera
    camera.data.type = "PERSP"
    camera.data.lens = 28
    scene.render.resolution_x, scene.render.resolution_y = 1120, 630
    scene.cycles.samples = 8
    preview = ROOT / "previews/pilot_road"
    preview.mkdir(parents=True, exist_ok=True)
    for name, index, direction in (("driver_forward", 54, 1), ("driver_reverse", 337, -1)):
        lane = 1 if direction == 1 else 3
        camera.location = Vector(sections[index, lane] + [0, 0, 1.2])
        target = Vector(sections[index + direction * 40, lane] + [0, 0, 1.1])
        camera.rotation_euler = (target - camera.location).to_track_quat("-Z", "Y").to_euler()
        scene.render.filepath = str(preview / f"{name}.png")
        bpy.ops.render.render(write_still=True)

    for area_screen in bpy.data.screens:
        for area in area_screen.areas:
            if area.type == "VIEW_3D":
                area.spaces.active.region_3d.view_location = sections[len(sections) // 2, 2]
                area.spaces.active.region_3d.view_distance = 325
    destination = ROOT / "blender/HK01_KamTin_PILOT_ROAD.blend"
    bpy.ops.wm.save_as_mainfile(filepath=str(destination), compress=True)

    # Check support using the stored scene's float-precision geometry.
    bpy.ops.wm.open_mainfile(filepath=str(destination))
    mesh = bpy.data.objects["PILOT_ASPHALT"].data
    surface = BVHTree.FromPolygons([vertex.co for vertex in mesh.vertices],
                                   [polygon.vertices for polygon in mesh.polygons], all_triangles=True)
    for row in sections[1:-1]:
        for target in row[1:-1]:
            hit, normal, _, _ = surface.ray_cast(Vector(target + [0, 0, 2]), Vector((0, 0, -1)), 4)
            if hit is None or normal.z < .99 or abs(hit.z - target[2]) > .002:
                raise RuntimeError("Saved road mesh failed a lane support check")
    print(f"Verified {(len(sections) - 2) * 3} lane and centre hits in the saved pilot scene")


if __name__ == "__main__":
    main()
