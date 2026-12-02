"""Compare the regional terrain with a detailed Chung Ngai Street context scene."""
import json
from pathlib import Path
import sys

import bpy
from mathutils import Vector
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from build_building_review import material, mesh_object

SOURCE = ROOT / "gis/chung_ngai_detail"
PREVIEWS = ROOT / "previews/chung_ngai_detail"


def terrain_object(name, east, north, heights, bounds, origin, collection, photo):
    xx, yy = np.meshgrid(east, north)
    xyz = np.column_stack((xx.ravel() - origin[0], yy.ravel() - origin[1], heights.ravel()))
    if not np.isfinite(xyz).all():
        raise ValueError(f"Incomplete terrain: {name}")
    width = len(east)
    row, col = np.indices((len(north) - 1, width - 1))
    a = (row * width + col).ravel()
    b, c, d = a + 1, a + width, a + width + 1
    faces = np.vstack((np.column_stack((a, c, b)), np.column_stack((b, c, d))))
    west, south, east_edge, north_edge = bounds
    uv = np.column_stack(((xx.ravel() - west) / (east_edge - west),
                          (yy.ravel() - south) / (north_edge - south)))
    mesh_object(name, xyz, faces, collection, photo, uv=uv)


def main():
    source_report = ROOT / "reports/chung_ngai_detail_sources.json"
    if not source_report.is_file():
        source_report = ROOT / "reports/chung_ngai_context_sources.json"
    report = json.loads(source_report.read_text(encoding="utf-8"))
    has_lidar = report["terrain"] is not None
    bounds, origin = report["bounds_epsg2326"], report["origin_epsg2326"]
    west, south, east, north = bounds
    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete(use_global=False)
    scene = bpy.context.scene
    scene.unit_settings.system = "METRIC"
    scene["stage"] = "Chung Ngai Street terrain and official building candidate comparison"

    def collection(name):
        group = bpy.data.collections.new(name)
        scene.collection.children.link(group)
        return group

    coarse = collection("Regional 20 m terrain")
    terrain_label = "LiDAR sampled at 1 m" if has_lidar else "Native LandsD 5 m terrain"
    detail = collection(terrain_label)
    buildings = collection("LandsD building candidates")
    photo = material("Orthophoto layout reference", (.65, .65, .65, 1), SOURCE / "chung_ngai_orthophoto.jpg")
    facade = material("Building geometry review", (.59, .54, .48, 1))
    if has_lidar:
        with np.load(SOURCE / "chung_ngai_dtm_05m.npz") as raster:
            z = raster["z"][::2, ::2]
            terrain_object(terrain_label, west + .25 + np.arange(z.shape[1]),
                           north - .25 - np.arange(z.shape[0]), z, bounds, origin, detail, photo)
    with np.load(ROOT / "gis/hong_kong_master/hk_terrain_5m.npz") as raster:
        x0, y0, step = float(raster["x_first_center"]), float(raster["y_first_center"]), float(raster["cell_m"])
        variants = [(20, "Regional terrain", coarse)]
        if not has_lidar:
            variants.append((5, terrain_label, detail))
        grid = raster["z"]
        for spacing, name, group in variants:
            xs = np.arange(west, east + 1, spacing)
            ys = np.arange(north // spacing * spacing, south - 1, -spacing)
            z = grid[np.rint((y0 - ys) / step).astype(int)[:, None],
                     np.rint((xs - x0) / step).astype(int)]
            terrain_object(name, xs, ys, z, bounds, origin, group, photo)

    for entry in json.loads((SOURCE / "building_candidates.json").read_text(encoding="utf-8")):
        with np.load(SOURCE / entry["mesh"]) as data:
            obj = mesh_object(entry["id"], data["vertices"], data["faces"], buildings, facade)
        obj["official_source"] = entry["source"]
        obj["georeference"] = entry["georeference"]

    world = bpy.data.worlds.new("Daylight")
    world.use_nodes = True
    world.node_tree.nodes["Background"].inputs["Color"].default_value = (.61, .71, .82, 1)
    world.node_tree.nodes["Background"].inputs["Strength"].default_value = .65
    scene.world = world
    light = bpy.data.lights.new("Sun", "SUN")
    light.energy = 2.3
    sun = bpy.data.objects.new("Sun", light)
    scene.collection.objects.link(sun)
    sun.rotation_euler = (.48, -.52, -.36)
    camera = bpy.data.objects.new("Terrain comparison camera", bpy.data.cameras.new("Review camera"))
    scene.collection.objects.link(camera)
    camera.location = (340, -375, 365)
    camera.rotation_euler = (Vector((0, -10, 35)) - camera.location).to_track_quat("-Z", "Y").to_euler()
    camera.data.type = "ORTHO"
    camera.data.ortho_scale = 760
    scene.camera = camera
    scene.render.engine = "CYCLES"
    scene.cycles.samples = 12
    scene.cycles.use_denoising = True
    scene.render.resolution_x, scene.render.resolution_y = 1200, 840
    PREVIEWS.mkdir(parents=True, exist_ok=True)
    for name, show_detail in (("01_regional_terrain", False), ("02_detail_and_buildings", True)):
        coarse.hide_render = show_detail
        detail.hide_render = buildings.hide_render = not show_detail
        scene.render.filepath = str(PREVIEWS / f"{name}.png")
        bpy.ops.render.render(write_still=True)
    coarse.hide_viewport = True
    detail.hide_viewport = buildings.hide_viewport = False
    readme = bpy.data.texts.new("SOURCE_AND_SCOPE.txt")
    readme.write("Chung Ngai Street, Hong Kong. One unit = one metre, EPSG:2326.\n"
                 f"{terrain_label}, Lands Department orthophoto and clean building geometry.\n"
                 "Aerial photo and building models are references for authoring materials and roadside details.\n"
                 "Building facades, road collision, local retaining walls and vegetation await authoring.\n")
    # Keep the saved scene usable with a factory or a customised Blender profile.
    scene.render.engine = "BLENDER_EEVEE"
    for screen in bpy.data.screens:
        for area in screen.areas:
            if area.type == "VIEW_3D":
                area.spaces.active.region_3d.view_perspective = "CAMERA"
    bpy.context.preferences.filepaths.save_version = 0
    bpy.ops.wm.save_as_mainfile(filepath=str(ROOT / "blender/HK_Kowloon_Chung_Ngai_REVIEW.blend"), compress=True)


if __name__ == "__main__":
    main()
