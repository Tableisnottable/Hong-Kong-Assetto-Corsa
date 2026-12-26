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
# Official LandsD infrastructure atlases can reach 32768x16384 (536.9 MP).
Image.MAX_IMAGE_PIXELS = 600_000_000
import shapely as geo
from shapely.geometry import shape

from build_hong_kong_tracks import MASTER, Terrain, surfaces as road_surfaces
from build_landsd_surfaces import connected_tile_clusters
from collect_build_data import ROOT, digest
from package_hong_kong_map import ORIGIN, publish, scenery_road_reference, verify_manifest
from prepare_building_review import ORIGIN as IMPORT_ORIGIN, local_resource, model_primitives
from prepare_route_scenery import dds_mips
from research_quality_sources import save
from verify_track import scan
from authored_vegetation import canopy_peaks
from shapely.geometry import Polygon


CATEGORIES = {"VEGETATION(TB)": (.30, 700.), "GENERIC": (.18, 1000.),
              "INFRASTRUCTURE": (.60, 2000.), "INFRASTRUCTURE(TB)": (.40, 2000.),
              "WATERBODY": (1., 2000.)}
OUTPUT = ROOT / "gis/landsd_scenery"
ROADSIDE_TREE_BAND_M = 35.


def prepare_authored_trees(output, prepared, master=MASTER):
    """Replace scanned crowns using their canopy maxima and mapped clearance."""
    terrain = Terrain(master / "hk_terrain_5m.npz")
    bounds = shape(prepared["road_reference"]["replacement_mask_game_xz"])
    coverage = geo.transform(bounds, lambda xy: xy * [1, -1] + ORIGIN)
    roads, buildings = [], []
    for region in prepared["road_reference"]["roads_grid_sha256"]:
        folder = master / "regions" / region.replace("hk_full_", "HK_").upper()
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


def cluster_road_reference(surfaces, tiles, master=MASTER):
    prepared = json.loads((surfaces / "prepared.json").read_text(encoding="utf-8"))
    source_cov = geo.union_all([Polygon(tile["bounds_epsg2326"]) for tile in tiles], grid_size=.002)
    mask = geo.transform(source_cov, lambda xy: (xy - ORIGIN) * [1, -1])
    region_index = {
        row["id"].lower().replace("hk_", "hk_full_"): row["bounds_epsg2326"]
        for row in json.loads((master / "regions.json").read_text(encoding="utf-8"))["regions"]
    }
    regions = [region for region in sorted(prepared["affected_regions"])
               if region in region_index and geo.box(*region_index[region]).intersects(source_cov)]
    if not regions:
        raise ValueError(f"No affected regions intersect cluster sheets {[t['sheet'] for t in tiles]}")
    return {"origin_epsg2326": prepared["origin_epsg2326"],
            "replacement_mask_game_xz": geo.geometry.mapping(mask),
            "roads_grid_sha256": {region: digest(master / "regions" /
                region.replace("hk_full_", "HK_").upper() / "roads_grid.json")
                for region in regions},
            "clearance_terrain_sha256": digest(master / "hk_terrain_5m.npz")}


def prepare(source, surfaces, output, *, selected_tiles=None, reference=None,
            texture_limit=2048, veg_texture_limit=None, master=MASTER):
    veg_texture_limit = texture_limit if veg_texture_limit is None else veg_texture_limit
    output.mkdir(parents=True, exist_ok=True)
    (output / "meshes").mkdir(exist_ok=True)
    (output / "textures").mkdir(exist_ok=True)
    (output / "checkpoints").mkdir(exist_ok=True)
    verify_manifest(surfaces)
    reference = reference or scenery_road_reference(surfaces, master=master)
    dependency_hash = hashlib.sha256(json.dumps(reference, sort_keys=True).encode()).hexdigest()
    coverage = geo.transform(shape(reference["replacement_mask_game_xz"]), lambda xy: xy * [1, -1] + ORIGIN)
    road_shapes = []
    for region in reference["roads_grid_sha256"]:
        path = master / "regions" / region.replace("hk_full_", "HK_").upper() / "roads_grid.json"
        records = json.loads(path.read_text(encoding="utf-8"))["roads"]
        road_shapes.append(road_surfaces(records, coverage)[0])
    road = geo.transform(geo.union_all(road_shapes), lambda xy: (xy - ORIGIN) * [1, -1]).buffer(.35)
    geo.prepare(road)
    terrain = Terrain(master / "hk_terrain_5m.npz")
    sources = json.loads((source / "prepared_sources.json").read_text(encoding="utf-8"))
    tiles = selected_tiles if selected_tiles is not None else sources["tiles"]
    meshes, materials, source_records, rejected = [], {}, [], []
    statistics, removed = Counter(), Counter()
    texture_cache = {}
    for tile in tiles:
        folder = ROOT / tile["folder"]
        paths = sorted(path for category in CATEGORIES for path in (folder / category).glob("*/*.gltf"))
        for path in paths:
            category = path.parent.parent.name
            cat_limit = veg_texture_limit if category == "VEGETATION(TB)" else texture_limit
            checkpoint = output / "checkpoints" / (tile["sheet"] + "_" + path.stem + ".json")
            if checkpoint.is_file():
                cached = json.loads(checkpoint.read_text(encoding="utf-8"))
                cached_limits = cached.get("texture_limits", {"default": 2048, "vegetation": 2048})
                valid = (cached["surface_dependency_sha256"] == dependency_hash
                         and cached["settings"] == {k: list(v) for k, v in CATEGORIES.items()}
                         and cached_limits == {"default": texture_limit, "vegetation": veg_texture_limit}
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
                key_seed = image_hash + repr(part["color"])
                if cat_limit != 2048:
                    key_seed += f":{cat_limit}"
                key = hashlib.sha256(key_seed.encode()).hexdigest()[:20]
                material = "LANDSD_" + key
                texture = output / "textures" / (material + ".dds")
                if key not in texture_cache:
                    if not texture.is_file():
                        with Image.open(part["image"]) as original:
                            original.draft("RGB", (cat_limit, cat_limit))
                            image = original.convert("RGB")
                            image.thumbnail((cat_limit, cat_limit), Image.Resampling.LANCZOS)
                        dimensions = tuple(max(4, 2 ** int(np.floor(np.log2(v)))) for v in image.size)
                        image = image.resize(dimensions, Image.Resampling.LANCZOS)
                        pixels = np.asarray(image, dtype=float) / 255.
                        linear = np.where(pixels <= .04045, pixels / 12.92, ((pixels + .055) / 1.055) ** 2.4)
                        linear = np.clip(linear * np.asarray(part["color"][:3]), 0., 1.)
                        srgb = np.where(linear <= .0031308, linear * 12.92, 1.055 * linear ** (1 / 2.4) - .055)
                        dds_mips(Image.fromarray(np.rint(srgb * 255).astype(np.uint8)), texture)
                    with Image.open(part["image"]) as original:
                        w, h = original.size
                    ratio = min(1., cat_limit / max(w, h))
                    dimensions = [max(4, 2 ** int(np.floor(np.log2(max(1, v * ratio))))) for v in (w, h)]
                    texture_cache[key] = True
                    materials[material] = {"name": material, "texture": texture.relative_to(output).as_posix(),
                                           "source_image_sha256": image_hash, "dimensions": dimensions}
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
            save(checkpoint, {"settings": CATEGORIES,
                 "texture_limits": {"default": texture_limit, "vegetation": veg_texture_limit},
                 "surface_dependency_sha256": dependency_hash,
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
          "texture_limits": {"default": texture_limit, "vegetation": veg_texture_limit},
          "runtime_test": "pending in-game review"})


def build_cluster_scenery(source, surfaces, output, blender, cluster_name, tiles,
                          texture_limit, veg_texture_limit, work_root, master=MASTER):
    work_dir = work_root if cluster_name == "cluster_01" else work_root / cluster_name
    reference = json.loads(json.dumps(cluster_road_reference(surfaces, tiles, master=master)))
    kn5_name = f"landsd_scenery_{cluster_name}.kn5"
    report_name = f"decimation_report_{cluster_name}.json"
    meta_path = output / f"scenery_{cluster_name}.json"
    if meta_path.is_file() and (output / kn5_name).is_file():
        cached = json.loads(meta_path.read_text(encoding="utf-8"))
        if (cached.get("road_reference") == reference
                and digest(output / kn5_name) == cached.get("kn5_sha256")
                and cached.get("texture_limits") == {"default": texture_limit, "vegetation": veg_texture_limit}):
            print(f"Reused completed scenery {cluster_name} ({kn5_name})", flush=True)
            return cached
    prepare(source, surfaces, work_dir, selected_tiles=tiles, reference=reference,
            texture_limit=texture_limit, veg_texture_limit=veg_texture_limit, master=master)
    prepared = json.loads((work_dir / "prepared.json").read_text(encoding="utf-8"))
    prepare_authored_trees(work_dir, prepared, master=master)
    subprocess.run([str(blender), "--background", "--factory-startup", "--python-exit-code", "1",
                    "--python", str(ROOT / "scripts/build_landsd_scenery.py"), "--",
                    str(work_dir), kn5_name, report_name], check=True)
    model = work_dir / kn5_name
    checks = scan(model, require_spawns=False)
    if not checks["passed"] or checks["physical_mesh_hashes"]:
        raise ValueError(f"Invalid visual scenery export {kn5_name}: {checks['errors']}")
    summary = {key: value for key, value in checks.items() if key not in {"physical_mesh_hashes", "logical_nodes"}}
    summary.update({
        "model": kn5_name, "cluster": cluster_name, "sheets": [t["sheet"] for t in tiles],
        "origin_epsg2326": ORIGIN.tolist(), "road_reference": prepared["road_reference"],
        "surface_dependency_sha256": prepared["surface_dependency_sha256"],
        "texture_limits": {"default": texture_limit, "vegetation": veg_texture_limit},
    })
    output.mkdir(parents=True, exist_ok=True)
    shutil.copy2(model, output / kn5_name)
    shutil.copy2(work_dir / report_name, output / report_name)
    save(meta_path, summary)
    print(f"Verified scenery {cluster_name}: {checks['triangles']} tris, "
          f"{checks['texture_gpu_payload_bytes'] / 1e6:.1f} MB textures", flush=True)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT / "source/full_map_visualisation")
    parser.add_argument("--surfaces", type=Path, default=ROOT / "gis/landsd_surfaces")
    parser.add_argument("--master", type=Path, default=MASTER)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--work-root", type=Path, help="Reusable checkpoint workspace")
    parser.add_argument("--cluster", action="append", help="Build specific cluster(s), e.g. cluster_01")
    parser.add_argument("--all-clusters", action="store_true",
                        help="Build separate VRAM-safe KN5 scenery models per connected tile cluster")
    parser.add_argument("--cluster01-limit", type=int, default=2048)
    parser.add_argument("--cluster01-veg-limit", type=int, default=2048)
    parser.add_argument("--blender", type=Path,
                        default=Path("C:/Program Files/Blender Foundation/Blender 5.1/blender.exe"))
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    work_root = args.work_root or (args.output.parent / "landsd_scenery_work")
    if args.all_clusters or args.cluster:
        sources = json.loads((args.source / "prepared_sources.json").read_text(encoding="utf-8"))
        clusters = connected_tile_clusters(sources["tiles"])
        wanted = set(args.cluster) if args.cluster else {f"cluster_{i:02d}" for i in range(1, len(clusters) + 1)}
        entries = []
        for idx, tiles in enumerate(clusters, 1):
            name = f"cluster_{idx:02d}"
            if name not in wanted:
                continue
            limit, veg_limit = (args.cluster01_limit, args.cluster01_veg_limit) if name == "cluster_01" else (1024, 512)
            entries.append(build_cluster_scenery(args.source, args.surfaces, args.output, args.blender,
                                                 name, tiles, limit, veg_limit, work_root, master=args.master))
        if not entries:
            raise ValueError(f"No matching clusters found for {sorted(wanted)}")
        report = {
            "origin_epsg2326": ORIGIN.tolist(),
            "models": entries,
            "triangles": sum(e["triangles"] for e in entries),
            "mesh_nodes": sum(e["mesh_nodes"] for e in entries),
            "texture_gpu_payload_bytes": sum(e["texture_gpu_payload_bytes"] for e in entries),
            "runtime_test": "pending in-game review",
        }
        save(args.output / "scenery_report.json", report)
        save(args.output / "hk_full_manifest.json", {"track": "landsd_scenery", "files": {
            p.relative_to(args.output).as_posix(): digest(p) for p in sorted(args.output.rglob("*"))
            if p.is_file() and p.name != "hk_full_manifest.json"}})
        print(json.dumps({k: v for k, v in report.items() if k != "models"}, indent=2))
        return
    staged = work_root
    prepare(args.source, args.surfaces, staged, master=args.master)
    prepare_authored_trees(staged, json.loads((staged / "prepared.json").read_text(encoding="utf-8")), master=args.master)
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
