"""Prepare native textured roadside scenery and export spatially culled KN5 batches."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import subprocess
import shutil

import numpy as np
from PIL import Image
import shapely as geo
from shapely.geometry import shape

from build_hong_kong_tracks import MASTER, Terrain, surfaces as road_surfaces
from collect_build_data import ROOT, digest
from package_hong_kong_map import ORIGIN, publish, scenery_road_reference, verify_manifest
from prepare_building_review import ORIGIN as IMPORT_ORIGIN, local_resource, model_primitives
from prepare_route_scenery import dds_mips
from research_quality_sources import save
from verify_track import scan
from authored_vegetation import canopy_peaks


CATEGORIES = {"VEGETATION(TB)": (.30, 700.), "GENERIC": (.18, 1000.),
              "INFRASTRUCTURE": (.60, 2000.), "INFRASTRUCTURE(TB)": (.40, 2000.),
              "WATERBODY": (1., 2000.)}
OUTPUT = ROOT / "gis/landsd_scenery"
ROADSIDE_TREE_BAND_M = 35.


def prepare_authored_trees(output, prepared):
    """Replace scanned crowns using their canopy maxima and mapped clearance."""
    terrain = Terrain(MASTER / "hk_terrain_5m.npz")
    bounds = shape(prepared["road_reference"]["replacement_mask_game_xz"])
    coverage = geo.transform(bounds, lambda xy: xy * [1, -1] + ORIGIN)
    roads, buildings = [], []
    for region in prepared["road_reference"]["roads_grid_sha256"]:
        folder = MASTER / "regions" / region.replace("hk_full_", "HK_").upper()
        records = json.loads((folder / "roads_grid.json").read_text(encoding="utf-8"))["roads"]
        roads.append(road_surfaces(records, coverage)[0])
        footprints = json.loads((folder / "building_footprints_grid.json").read_text(encoding="utf-8"))["buildings"]
        buildings.extend(polygon for row in footprints if coverage.intersects(polygon := shape(row["geometry"])))
    road = geo.transform(geo.union_all(roads), lambda xy: xy - ORIGIN)
    band = road.buffer(ROADSIDE_TREE_BAND_M)
    geo.prepare(band)
    forbidden = road.buffer(1.).union(geo.transform(geo.union_all(buildings), lambda xy: xy - ORIGIN))
    points, removed = [], {}
    for row in prepared["meshes"]:
        if row["category"] != "VEGETATION(TB)":
            continue
        with np.load(output / row["file"]) as data:
            vertices, faces = data["vertices"], data["faces"]
        centres = vertices[faces].mean(axis=1)
        indices = np.flatnonzero(geo.intersects_xy(band, centres[:, 0], centres[:, 1]))
        if len(indices):
            removed[row["name"]] = indices
            points.append(vertices[np.unique(faces[indices])])
    np.savez_compressed(output / "roadside_vegetation_faces.npz", **removed)
    locations = canopy_peaks(np.concatenate(points), lambda xy: terrain.height(xy + ORIGIN), forbidden) if points else []
    locations = [row for row in locations if geo.intersects_xy(band, *row["xy"])]
    textures = ROOT / "driving_test/finish_pass/textures"
    for name in ("hk_foliage_sprays.png", "hk_bark_photo.png"):
        shutil.copy2(textures / name, output / "textures" / name)
    save(output / "authored_trees.json", {"placement": "One-metre native canopy maxima, five-metre spacing, mapped road/roof exclusion",
          "locations": locations, "roadside_band_m": ROADSIDE_TREE_BAND_M, "source_vegetation_batches": len(points),
          "source_faces_replaced": sum(map(len, removed.values())),
          "texture_sources": {name: digest(textures / name) for name in ("hk_foliage_sprays.png", "hk_bark_photo.png")}})
    print(f"Prepared {len(locations)} source-canopy tree placements", flush=True)


def prepare(source, surfaces, output):
    output.mkdir(exist_ok=True)
    (output / "meshes").mkdir(exist_ok=True)
    (output / "textures").mkdir(exist_ok=True)
    (output / "checkpoints").mkdir(exist_ok=True)
    verify_manifest(surfaces)
    reference = scenery_road_reference(surfaces)
    dependency_hash = hashlib.sha256(json.dumps(reference, sort_keys=True).encode()).hexdigest()
    coverage = geo.transform(shape(reference["replacement_mask_game_xz"]), lambda xy: xy * [1, -1] + ORIGIN)
    road_shapes = []
    for region in reference["roads_grid_sha256"]:
        path = MASTER / "regions" / region.replace("hk_full_", "HK_").upper() / "roads_grid.json"
        records = json.loads(path.read_text(encoding="utf-8"))["roads"]
        road_shapes.append(road_surfaces(records, coverage)[0])
    road = geo.transform(geo.union_all(road_shapes), lambda xy: (xy - ORIGIN) * [1, -1]).buffer(.35)
    geo.prepare(road)
    terrain = Terrain(MASTER / "hk_terrain_5m.npz")
    sources = json.loads((source / "prepared_sources.json").read_text(encoding="utf-8"))
    meshes, materials, source_records, rejected = [], {}, [], []
    statistics, removed = Counter(), Counter()
    texture_cache = {}
    for tile in sources["tiles"]:
        folder = ROOT / tile["folder"]
        paths = sorted(path for category in CATEGORIES for path in (folder / category).glob("*/*.gltf"))
        for path in paths:
            category = path.parent.parent.name
            checkpoint = output / "checkpoints" / (tile["sheet"] + "_" + path.stem + ".json")
            if checkpoint.is_file():
                cached = json.loads(checkpoint.read_text(encoding="utf-8"))
                valid = (cached["surface_dependency_sha256"] == dependency_hash
                         and cached["settings"] == {k: list(v) for k, v in CATEGORIES.items()}
                         and all(digest(local_resource(path.parent, uri)) == sha
                                 for uri, sha in cached["source"]["source_hashes"].items()))
                if valid:
                    meshes.extend(cached["meshes"])
                    materials.update({row["name"]: row for row in cached["materials"]})
                    statistics.update(cached["source_triangles"])
                    removed.update(cached["road_clearance_triangles_removed"])
                    source_records.append(cached["source"])
                    rejected.extend(cached["rejected_primitives"])
                    print(f"Reused checked {tile['sheet']} {category} {path.stem}", flush=True)
                    continue
            mesh_start, rejected_start = len(meshes), len(rejected)
            statistics_before, removed_before = statistics.copy(), removed.copy()
            document = json.loads(path.read_text(encoding="utf-8"))
            source_hashes = {path.name: digest(path)}
            source_hashes.update({b["uri"]: digest(local_resource(path.parent, b["uri"]))
                                  for b in document["buffers"]})
            for primitive_index, part in enumerate(model_primitives(path)):
                if (part["image"] is None or not part["image"].is_file() or part["uv"] is None
                        or not np.isfinite(part["vertices"]).all() or not np.isfinite(part["uv"]).all()
                        or (part["colors"] is not None and not np.allclose(part["colors"], 1.))):
                    rejected.append({"model": path.stem, "primitive": primitive_index,
                                     "reason": "missing_or_unsupported_source_material"})
                    continue
                vertices = part["vertices"] + IMPORT_ORIGIN
                faces = part["faces"]
                statistics[category] += len(faces)
                triangles = vertices[faces]
                projected = (triangles[:, :, :2] - ORIGIN) * [1, -1]
                blocked = geo.intersects(road, geo.polygons(projected))
                centres = triangles[:, :, :2].mean(axis=1)
                ground = terrain.height(centres)
                # Keep overhead structures, with clearance measured from the regional terrain.
                blocked &= triangles[:, :, 2].min(axis=1) < ground + 4.5
                removed[category] += int(blocked.sum())
                faces = faces[~blocked]
                if not len(faces):
                    continue
                image_hash = digest(part["image"])
                source_hashes[part["image"].name] = image_hash
                key = hashlib.sha256((image_hash + repr(part["color"])).encode()).hexdigest()[:20]
                material = "LANDSD_" + key
                texture = output / "textures" / (material + ".dds")
                if key not in texture_cache:
                    with Image.open(part["image"]) as original:
                        image = original.convert("RGB")
                        image.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
                    dimensions = tuple(max(4, 2 ** int(np.floor(np.log2(v)))) for v in image.size)
                    image = image.resize(dimensions, Image.Resampling.LANCZOS)
                    pixels = np.asarray(image, dtype=float) / 255.
                    linear = np.where(pixels <= .04045, pixels / 12.92, ((pixels + .055) / 1.055) ** 2.4)
                    linear = np.clip(linear * np.asarray(part["color"][:3]), 0., 1.)
                    srgb = np.where(linear <= .0031308, linear * 12.92, 1.055 * linear ** (1 / 2.4) - .055)
                    dds_mips(Image.fromarray(np.rint(srgb * 255).astype(np.uint8)), texture)
                    texture_cache[key] = True
                    materials[material] = {"name": material, "texture": texture.relative_to(output).as_posix(),
                                           "source_image_sha256": image_hash, "dimensions": list(dimensions)}
                centres = vertices[faces, :2].mean(axis=1)
                buckets, groups = np.unique(np.floor((centres - ORIGIN) / 100).astype(int), axis=0,
                                             return_inverse=True)
                ratio, lodout = CATEGORIES[category]
                for group, cell in enumerate(buckets):
                    selected = faces[groups == group]
                    used, indices = np.unique(selected, return_inverse=True)
                    local = vertices[used] - np.r_[ORIGIN, 0.]
                    name = f"LANDSD_{tile['sheet']}_{category}_{path.stem}_{primitive_index}_{cell[0]}_{cell[1]}"
                    name = name.replace("(", "_").replace(")", "")
                    destination = output / "meshes" / (name + ".npz")
                    np.savez_compressed(destination, vertices=local.astype("<f4"),
                                        faces=indices.reshape(-1, 3).astype(np.int32), uv=part["uv"][used])
                    meshes.append({"name": name, "file": destination.relative_to(output).as_posix(),
                                   "material": material, "category": category, "ratio": ratio,
                                   "lodout_m": lodout, "source_triangles": len(selected)})
            source_records.append({"model": path.stem, "sheet": tile["sheet"], "category": category,
                                   "archive_sha256": tile["archive_sha256"], "source_hashes": source_hashes})
            material_names = {row["material"] for row in meshes[mesh_start:]}
            save(checkpoint, {"settings": CATEGORIES, "surface_dependency_sha256": dependency_hash,
                 "source": source_records[-1], "meshes": meshes[mesh_start:],
                 "materials": [materials[name] for name in sorted(material_names)],
                 "source_triangles": dict(statistics - statistics_before),
                 "road_clearance_triangles_removed": dict(removed - removed_before),
                 "rejected_primitives": rejected[rejected_start:]})
            print(f"Prepared {tile['sheet']} {category} {path.stem}", flush=True)
    save(output / "prepared.json", {"origin_epsg2326": ORIGIN.tolist(), "meshes": meshes,
          "materials": list(materials.values()), "sources": source_records,
          "source_triangles": dict(statistics), "road_clearance_triangles_removed": dict(removed),
          "rejected_primitives": rejected, "surface_dependency_sha256": dependency_hash, "road_reference": reference,
          "runtime_test": "pending in-game review"})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT / "source/full_map_visualisation")
    parser.add_argument("--surfaces", type=Path, default=ROOT / "gis/landsd_surfaces")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--blender", type=Path,
                        default=Path("C:/Program Files/Blender Foundation/Blender 5.1/blender.exe"))
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    staged = args.output.parent / "landsd_scenery_work"
    prepare(args.source, args.surfaces, staged)
    prepare_authored_trees(staged, json.loads((staged / "prepared.json").read_text(encoding="utf-8")))
    subprocess.run([str(args.blender), "--background", "--factory-startup", "--python-exit-code", "1",
                        "--python", str(ROOT / "scripts/build_landsd_scenery.py"), "--", str(staged)], check=True)
    model = staged / "landsd_kowloon_scenery.kn5"
    checks = scan(model, require_spawns=False)
    if not checks["passed"] or checks["physical_mesh_hashes"]:
        raise ValueError(f"Invalid visual scenery export: {checks['errors']}")
    summary = {key: value for key, value in checks.items() if key not in {"physical_mesh_hashes", "logical_nodes"}}
    summary["model"] = model.name
    summary["origin_epsg2326"] = ORIGIN.tolist()
    prepared = json.loads((staged / "prepared.json").read_text(encoding="utf-8"))
    summary["road_reference"] = prepared["road_reference"]
    summary["surface_dependency_sha256"] = prepared["surface_dependency_sha256"]
    save(staged / "scenery_report.json", summary)
    save(staged / "hk_full_manifest.json", {"track": "landsd_scenery", "files": {
        p.relative_to(staged).as_posix(): digest(p) for p in sorted(staged.rglob("*"))
        if p.is_file() and p.name != "hk_full_manifest.json"}})
    publish(staged, args.output)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
