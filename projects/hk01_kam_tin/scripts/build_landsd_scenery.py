"""Export the prepared LandsD scenery with Blender's UV-preserving decimator."""
from collections import Counter
import json
from pathlib import Path
import sys

import bpy
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from kn5_test_writer import export


def main():
    folder = Path(sys.argv[sys.argv.index("--") + 1])
    prepared = json.loads((folder / "prepared.json").read_text(encoding="utf-8"))
    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete(use_global=False)
    materials = {}
    for row in prepared["materials"]:
        material = bpy.data.materials.new(row["name"])
        materials[row["name"]] = material
    objects, records = [], []
    counts = Counter()
    for row in prepared["meshes"]:
        with np.load(folder / row["file"]) as data:
            vertices, faces, uv = data["vertices"], data["faces"], data["uv"]
        mesh = bpy.data.meshes.new(row["name"])
        mesh.vertices.add(len(vertices))
        mesh.vertices.foreach_set("co", vertices.ravel())
        mesh.loops.add(faces.size)
        mesh.loops.foreach_set("vertex_index", faces.ravel())
        mesh.polygons.add(len(faces))
        mesh.polygons.foreach_set("loop_start", np.arange(0, faces.size, 3))
        mesh.polygons.foreach_set("loop_total", np.full(len(faces), 3))
        mesh.update()
        mesh.uv_layers.new(name="UVMap").uv.foreach_set("vector", uv[faces.ravel()].ravel())
        mesh.materials.append(materials[row["material"]])
        obj = bpy.data.objects.new(row["name"], mesh)
        bpy.context.scene.collection.objects.link(obj)
        obj["lodout"] = row["lodout_m"]
        obj["cast_shadows"] = row["category"] != "WATERBODY"
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
        if row["ratio"] < 1. and len(faces) > 300:
            weld = obj.modifiers.new("Weld_source_positions", "WELD")
            weld.merge_threshold = .001
            bpy.ops.object.modifier_apply(modifier=weld.name)
            decimate = obj.modifiers.new("Scenery_budget", "DECIMATE")
            decimate.ratio = row["ratio"]
            decimate.use_collapse_triangulate = True
            bpy.ops.object.modifier_apply(modifier=decimate.name)
        obj.select_set(False)
        obj.data.polygons.foreach_set("use_smooth", np.full(len(obj.data.polygons), row["category"] == "VEGETATION(TB)"))
        obj.data.calc_loop_triangles()
        count = len(obj.data.loop_triangles)
        counts[row["category"]] += count
        objects.append(obj)
        records.append({"name": row["name"], "triangles": count, "source_triangles": row["source_triangles"]})
        if len(records) % 50 == 0:
            print(f"Built {len(records)}/{len(prepared['meshes'])} scenery batches", flush=True)
    texture_rows = [(row["name"], Path(row["texture"]).name) for row in prepared["materials"]]
    textures = [(Path(row["texture"]).name, folder / row["texture"]) for row in prepared["materials"]]
    settings = {name: {"ambient": .35, "diffuse": .65, "specular": .01} for name in materials}
    result = export(folder / "landsd_kowloon_scenery.kn5", objects, texture_rows, textures, [], settings)
    (folder / "decimation_report.json").write_text(json.dumps({"categories": dict(counts), "meshes": records,
                                                              "triangles": result["triangles"]}, indent=2), encoding="utf-8")
    print(json.dumps({"triangles": result["triangles"], "categories": dict(counts)}, indent=2))


if __name__ == "__main__":
    main()
