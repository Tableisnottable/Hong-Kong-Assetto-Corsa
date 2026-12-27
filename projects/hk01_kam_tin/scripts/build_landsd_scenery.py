"""Export the prepared LandsD scenery with Blender's UV-preserving decimator."""
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys

import bpy
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from kn5_test_writer import export_arrays, mesh_arrays
from authored_vegetation import tree_variant


def mesh_object(name, vertices, faces, uv, material, lodout, smooth=False):
    mesh = bpy.data.meshes.new(name)
    mesh.vertices.add(len(vertices))
    mesh.vertices.foreach_set("co", vertices.ravel())
    mesh.loops.add(faces.size)
    mesh.loops.foreach_set("vertex_index", faces.ravel())
    mesh.polygons.add(len(faces))
    mesh.polygons.foreach_set("loop_start", np.arange(0, faces.size, 3))
    mesh.polygons.foreach_set("loop_total", np.full(len(faces), 3))
    mesh.update()
    mesh.uv_layers.new(name="UVMap").uv.foreach_set("vector", uv[faces.ravel()].ravel())
    mesh.materials.append(material)
    mesh.polygons.foreach_set("use_smooth", np.full(len(faces), smooth))
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.scene.collection.objects.link(obj)
    obj["lodout"] = lodout
    return obj


def weld_positions(vertices, faces, uv, threshold=.001):
    """Merge coincident vertex positions while preserving per-corner UVs."""
    _, first_idx, inv = np.unique(
        np.round(vertices / threshold).astype(np.int64),
        axis=0, return_index=True, return_inverse=True)
    welded_faces = inv[faces]
    keep = ((welded_faces[:, 0] != welded_faces[:, 1])
            & (welded_faces[:, 1] != welded_faces[:, 2])
            & (welded_faces[:, 0] != welded_faces[:, 2]))
    return vertices[first_idx], welded_faces[keep], uv[faces[keep].ravel()]


def main():
    import time
    args = sys.argv[sys.argv.index("--") + 1:]
    folder = Path(args[0])
    kn5_name = args[1] if len(args) > 1 else "landsd_kowloon_scenery.kn5"
    report_name = args[2] if len(args) > 2 else "decimation_report.json"
    prepared = json.loads((folder / "prepared.json").read_text(encoding="utf-8"))
    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete(use_global=False)
    materials = {}
    for row in prepared["materials"]:
        material = bpy.data.materials.new(row["name"])
        materials[row["name"]] = material
    meshes_out, records = [], []
    counts = Counter()
    trees = json.loads((folder / "authored_trees.json").read_text(encoding="utf-8"))
    with np.load(folder / "roadside_vegetation_faces.npz") as data:
        removed = dict(data)
    for row in prepared["meshes"]:
        with np.load(folder / row["file"]) as data:
            vertices, faces, uv = data["vertices"], data["faces"], data["uv"]
        if row["name"] in removed:
            faces = np.delete(faces, removed[row["name"]], axis=0)
            used, indices = np.unique(faces, return_inverse=True)
            vertices, faces, uv = vertices[used], indices.reshape(-1, 3), uv[used]
        if not len(faces):
            continue
        t0 = time.time()
        do_decimate = row["ratio"] < 1. and len(faces) > 300
        if do_decimate:
            vertices, faces, corner_uv = weld_positions(vertices, faces, uv, .001)
            if not len(faces):
                continue
            mesh = bpy.data.meshes.new(row["name"])
            mesh.vertices.add(len(vertices))
            mesh.vertices.foreach_set("co", vertices.ravel())
            mesh.loops.add(faces.size)
            mesh.loops.foreach_set("vertex_index", faces.ravel())
            mesh.polygons.add(len(faces))
            mesh.polygons.foreach_set("loop_start", np.arange(0, faces.size, 3))
            mesh.polygons.foreach_set("loop_total", np.full(len(faces), 3))
            mesh.update()
            mesh.uv_layers.new(name="UVMap").uv.foreach_set("vector", corner_uv.ravel())
            mesh.materials.append(materials[row["material"]])
            mesh.polygons.foreach_set("use_smooth", np.full(len(faces), False))
            obj = bpy.data.objects.new(row["name"], mesh)
            bpy.context.scene.collection.objects.link(obj)
            bpy.context.view_layer.objects.active = obj
            obj.select_set(True)
            if len(faces) > 3:
                decimate = obj.modifiers.new("Scenery_budget", "DECIMATE")
                decimate.ratio = row["ratio"]
                decimate.use_collapse_triangulate = True
                bpy.ops.object.modifier_apply(modifier=decimate.name)
            obj.data.polygons.foreach_set("use_smooth", np.full(len(obj.data.polygons), row["category"] == "VEGETATION(TB)"))
            attr, tris = mesh_arrays(obj)
            # Remove the temporary object immediately so Blender's depsgraph stays O(1)
            # instead of rebuilding all prior batches on every modifier_apply().
            data_ref = obj.data
            bpy.data.objects.remove(obj, do_unlink=True)
            bpy.data.meshes.remove(data_ref)
        else:
            obj = mesh_object(row["name"], vertices, faces, uv, materials[row["material"]], row["lodout_m"],
                              smooth=row["category"] == "VEGETATION(TB)")
            attr, tris = mesh_arrays(obj)
            data_ref = obj.data
            bpy.data.objects.remove(obj, do_unlink=True)
            bpy.data.meshes.remove(data_ref)
        dt = time.time() - t0
        if dt > 2.:
            print(f"Slow batch {row['name']}: faces={len(faces)} took {dt:.1f}s", flush=True)
        count = len(tris)
        counts[row["category"]] += count
        meshes_out.append((row["name"], attr, tris, row["material"],
                           row["category"] != "WATERBODY", True, float(row["lodout_m"])))
        records.append({"name": row["name"], "triangles": count, "source_triangles": row["source_triangles"]})
        if len(records) % 50 == 0:
            print(f"Built {len(records)}/{len(prepared['meshes'])} scenery batches", flush=True)
    variants = [tree_variant(5500+i) for i in range(8)]
    batches = defaultdict(lambda: [[], [], [], 0])
    for index, row in enumerate(trees["locations"]):
        rng = np.random.default_rng(8400+index)
        angle = rng.uniform(0., np.pi*2.)
        height = row["height_m"]
        rotation = np.array([[np.cos(angle), -np.sin(angle), 0.],
                             [np.sin(angle), np.cos(angle), 0.], [0., 0., 1.]])
        scale = np.diag([height*rng.uniform(.85, 1.1), height*rng.uniform(.85, 1.1), height])
        origin = np.r_[row["xy"], row["ground_z_m"]-.03]
        cell = tuple(np.floor(origin[:2]/100.).astype(int))
        for kind, (vertices, faces, uv) in zip(("FOLIAGE", "BARK"), variants[index % 8]):
            batch = batches[(*cell, kind)]
            batch[0].append(vertices @ (rotation @ scale).T + origin)
            batch[1].append(faces+batch[3])
            batch[2].append(uv)
            batch[3] += len(vertices)
    for kind, texture in (("FOLIAGE", "hk_foliage_sprays.png"), ("BARK", "hk_bark_photo.png")):
        name = "HK_AUTHORED_"+kind
        materials[name] = bpy.data.materials.new(name)
        prepared["materials"].append({"name": name, "texture": "textures/"+texture})
    for (x, y, kind), batch in sorted(batches.items()):
        mat_name = "HK_AUTHORED_"+kind
        obj = mesh_object(f"HK_TREES_{kind}_{x}_{y}", np.vstack(batch[0]), np.vstack(batch[1]),
                          np.vstack(batch[2]), materials[mat_name], 700., kind == "BARK")
        attr, tris = mesh_arrays(obj)
        data_ref = obj.data
        bpy.data.objects.remove(obj, do_unlink=True)
        bpy.data.meshes.remove(data_ref)
        meshes_out.append((f"HK_TREES_{kind}_{x}_{y}", attr, tris, mat_name, True, True, 700.))
        counts["AUTHORED_"+kind] += sum(len(f) for f in batch[1])
    used_materials = {row[3] for row in meshes_out}
    texture_rows = [(row["name"], Path(row["texture"]).name) for row in prepared["materials"]
                    if row["name"] in used_materials]
    textures = [(Path(row["texture"]).name, folder / row["texture"]) for row in prepared["materials"]
                if row["name"] in used_materials]
    settings = {name: {"ambient": .35, "diffuse": .65, "specular": .01} for name in materials}
    settings["HK_AUTHORED_FOLIAGE"].update(shader="ksPerPixelAT", alpha_ref=.45, ambient=.45, diffuse=.55)
    result = export_arrays(folder / kn5_name, meshes_out, texture_rows, textures, [], settings)
    (folder / report_name).write_text(json.dumps({"categories": dict(counts), "meshes": records,
                                                  "authored_trees": len(trees["locations"]),
                                                  "roadside_band_m": trees["roadside_band_m"],
                                                  "source_vegetation_faces_replaced": trees["source_faces_replaced"],
                                                  "triangles": result["triangles"]}, indent=2), encoding="utf-8")
    print(json.dumps({"triangles": result["triangles"], "categories": dict(counts)}, indent=2))


if __name__ == "__main__":
    main()
