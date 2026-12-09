"""Render driver-height previews from the exported local KN5 models in Blender."""
import io
from pathlib import Path
import struct
import sys

import bpy
from mathutils import Vector
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parents[1] / "tools"))
from kn5_tools import Kn5, read_string, read_u32


def main():
    output = ROOT / "previews/landsd_baseline"
    texture_folder = output / "textures"
    texture_folder.mkdir(parents=True, exist_ok=True)
    base = ROOT / "release_hong_kong_map/content/tracks/hk_full_hong_kong/hk_full_e834_n816.kn5"
    primary = Kn5(base)
    pit = next(node for _, node in primary.root.walk() if node.name == "AC_PIT_0")
    position = pit.matrix[3, :3]
    forward = Vector((float(pit.matrix[2, 0]), -float(pit.matrix[2, 2]), 0.))
    shift = np.array([position[0], -position[2], 0.])
    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete(use_global=False)
    paths = [base, ROOT / "gis/official_textured_buildings/official_hk_full_e834_n816.kn5",
             *sorted((ROOT / "gis/landsd_surfaces").glob("*.kn5")),
             ROOT / "gis/landsd_scenery/landsd_kowloon_scenery.kn5"]
    object_count = 0
    for path in paths:
        model = primary if path == base else Kn5(path)
        images = {}
        stream = io.BytesIO(model.prefix)
        stream.seek(10)
        for _ in range(read_u32(stream)):
            read_u32(stream)
            name = read_string(stream)
            payload = stream.read(read_u32(stream))
            destination = texture_folder / (path.stem + "_" + name)
            destination.write_bytes(payload)
            images[name] = bpy.data.images.load(str(destination), check_existing=True)
        materials = []
        for item in model.materials:
            material = bpy.data.materials.new(path.stem + "_" + item["name"])
            material.use_nodes = True
            bsdf = material.node_tree.nodes.get("Principled BSDF")
            bsdf.inputs["Roughness"].default_value = .9
            bsdf.inputs["Specular IOR Level"].default_value = .15
            diffuse = next(mapping["texture"] for mapping in item["maps"] if mapping["name"] == "txDiffuse")
            texture = material.node_tree.nodes.new("ShaderNodeTexImage")
            texture.image = images[diffuse]
            material.node_tree.links.new(texture.outputs["Color"], bsdf.inputs["Base Color"])
            if item["shader"] == "ksPerPixelAT":
                cutoff = material.node_tree.nodes.new("ShaderNodeMath")
                cutoff.operation = "GREATER_THAN"
                cutoff.inputs[1].default_value = item["props"]["ksAlphaRef"][0]
                material.node_tree.links.new(texture.outputs["Alpha"], cutoff.inputs[0])
                material.node_tree.links.new(cutoff.outputs[0], bsdf.inputs["Alpha"])
                material.surface_render_method = "DITHERED"
            materials.append(material)
        for _, node in model.root.walk():
            if node.kind != 2 or not node.payload[1]:
                continue
            attributes = node.vertices
            vertices = attributes[:, [0, 2, 1]] * [1, -1, 1] - shift
            minimum, maximum = vertices.min(axis=0), vertices.max(axis=0)
            if np.linalg.norm(np.maximum(0., np.maximum(minimum[:2], -maximum[:2]))) > 850.:
                continue
            index_offset = node.vertex_offset + node.vertex_count * node.vertex_stride + 4
            faces = np.frombuffer(node.payload, dtype="<u2", count=node.index_count,
                                  offset=index_offset).reshape(-1, 3).astype(np.int32)
            mesh = bpy.data.meshes.new(node.name)
            mesh.vertices.add(len(vertices))
            mesh.vertices.foreach_set("co", vertices.ravel())
            mesh.loops.add(faces.size)
            mesh.loops.foreach_set("vertex_index", faces.ravel())
            mesh.polygons.add(len(faces))
            mesh.polygons.foreach_set("loop_start", np.arange(0, faces.size, 3))
            mesh.polygons.foreach_set("loop_total", np.full(len(faces), 3))
            mesh.update()
            uv = attributes[:, 6:8][faces.ravel()] * [1, -1] + [0, 1]
            mesh.uv_layers.new(name="UVMap").uv.foreach_set("vector", uv.ravel())
            mesh.materials.append(materials[node.material_id])
            obj = bpy.data.objects.new(node.name, mesh)
            bpy.context.scene.collection.objects.link(obj)
            object_count += 1
        print(f"Loaded {path.name}, {object_count} visible objects", flush=True)
        del model
    scene = bpy.context.scene
    scene.render.engine = "CYCLES"
    scene.cycles.samples = 16
    scene.cycles.use_denoising = True
    scene.render.resolution_x = 1280
    scene.render.resolution_y = 720
    scene.render.resolution_percentage = 100
    scene.world.use_nodes = True
    scene.world.node_tree.nodes["Background"].inputs[0].default_value = (.65, .75, .9, 1.)
    scene.world.node_tree.nodes["Background"].inputs[1].default_value = .65
    sun = bpy.data.lights.new("Daylight", "SUN")
    sun.energy = 2.
    sun.angle = .08
    light = bpy.data.objects.new("Daylight", sun)
    scene.collection.objects.link(light)
    light.rotation_euler = (.65, -.4, -.8)
    camera_data = bpy.data.cameras.new("Road review")
    camera_data.lens = 27.
    camera = bpy.data.objects.new("Road review", camera_data)
    scene.collection.objects.link(camera)
    scene.camera = camera
    start = Vector((0., 0., float(position[1]) + 1.25))
    for label, location, target in (
        ("01_driver_height", start, start + forward * 50.),
        ("02_source_area", Vector((100., -180., 210.)), Vector((20., -100., 35.))),
    ):
        camera.location = location
        camera.rotation_euler = (target - location).to_track_quat("-Z", "Y").to_euler()
        scene.render.filepath = str(output / (label + ".png"))
        bpy.ops.render.render(write_still=True)


if __name__ == "__main__":
    main()
