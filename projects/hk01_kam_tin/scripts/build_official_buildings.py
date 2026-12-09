"""Prepare cached LandsD building geometry for the combined Hong Kong track."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image
import shapely as geo
from shapely.geometry import MultiPoint, box, shape

from build_hong_kong_tracks import MASTER, Terrain, as_mesh, building_meshes, surfaces
from collect_build_data import ROOT, digest
from kn5_test_writer import export_arrays
from package_hong_kong_map import ORIGIN, publish, regional_inputs
from prepare_building_review import ORIGIN as IMPORT_ORIGIN, local_resource, model_primitives
from research_quality_sources import save
from verify_track import scan

OUTPUT = ROOT / "gis/official_buildings"
DEFAULT_SOURCES = (ROOT / "source/chung_ngai_detail/extracted",
                   ROOT / "source/map_build_full_loop/extracted")
TEXTURED_REVIEW = ROOT / "gis/building_review/prepared.json"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def source_buildings(folders, regions):
    """Import complete native models and retain hashes of their dependencies."""
    paths = sorted({p.resolve() for folder in folders
                    for p in folder.glob("nontextured_models_*/BUILDING/*/*.gltf")})
    if not paths:
        raise ValueError("No extracted LandsD non-textured BUILDING models found")
    seen = {}
    grouped = defaultdict(list)
    skipped = []
    bounds = [box(*row["bounds"]) for row in regions]
    for index, path in enumerate(paths):
        document = read(path)
        dependencies = [local_resource(path.parent, b["uri"]) for b in document["buffers"]]
        hashes = {p.name: digest(p) for p in (path, *dependencies)}
        if path.stem in seen:
            if seen[path.stem] != hashes:
                raise ValueError(f"Conflicting copies of official model {path.stem}")
            continue
        seen[path.stem] = hashes
        parts = list(model_primitives(path))
        vertices = np.concatenate([part["vertices"] + IMPORT_ORIGIN for part in parts])
        if not np.isfinite(vertices).all():
            raise ValueError(f"Non-finite official building {path.stem}")
        footprint = MultiPoint(vertices[:, :2]).convex_hull
        centre = footprint.centroid
        owners = [i for i, extent in enumerate(bounds)
                  if extent.bounds[0] <= centre.x < extent.bounds[2]
                  and extent.bounds[1] <= centre.y < extent.bounds[3]]
        reason = None
        if len(owners) != 1:
            reason = "outside_installed_regions"
        elif not bounds[owners[0]].covers(footprint):
            reason = "region_boundary_needs_review"
        elif footprint.area < 1 or np.ptp(vertices[:, 2]) < .5:
            reason = "flat_or_tiny_source_geometry"
        elif any(part["image"] is not None for part in parts):
            reason = "textured_model_requires_material_import"
        else:
            colors = np.concatenate([
                part["colors"][:, :3] * np.asarray(part["color"][:3])
                if part["colors"] is not None
                else np.tile(part["color"][:3], (len(part["vertices"]), 1))
                for part in parts])
            # The cached non-textured models use one grey. Preserve it through
            # a diffuse texture, since static KN5 vertices carry no colours.
            if not np.allclose(colors, .8, atol=1e-5):
                reason = "source_color_requires_material_import"
        if reason:
            skipped.append({"id": path.stem, "reason": reason})
            continue
        triangles = np.concatenate([
            (part["vertices"] + IMPORT_ORIGIN)[part["faces"]] for part in parts])
        grouped[regions[owners[0]]["id"]].append({
            "id": path.stem, "footprint": footprint, "triangles": triangles,
            "source": path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else str(path),
            "source_hashes": hashes,
            "native_base_m": float(vertices[:, 2].min()),
            "native_top_m": float(vertices[:, 2].max()),
        })
        if (index + 1) % 500 == 0:
            print(f"Imported {index+1}/{len(paths)} official models", flush=True)
    return grouped, skipped, len(paths)


def select_replacements(candidates, records, road):
    """Replace complete OSM buildings only when the source overlap is clear."""
    polygons = np.asarray([shape(row["geometry"]) for row in records], dtype=object)
    tree = geo.STRtree(polygons)
    accepted, skipped, replaced = [], [], set()
    for candidate in candidates:
        footprint = candidate["footprint"]
        if footprint.intersection(road).area > max(2., footprint.area * .05):
            skipped.append({"id": candidate["id"], "reason": "road_alignment_needs_review"})
            continue
        matches = []
        ambiguous = False
        for index in tree.query(footprint, predicate="intersects"):
            polygon = polygons[index]
            overlap = footprint.intersection(polygon).area
            if overlap <= max(.2, min(polygon.area, footprint.area) * .02):
                continue
            if overlap / polygon.area < .6:
                ambiguous = True
                break
            matches.append(int(index))
        if ambiguous:
            skipped.append({"id": candidate["id"], "reason": "partial_osm_building_overlap"})
            continue
        accepted.append(candidate)
        replaced.update(matches)
    return accepted, skipped, replaced


def textured_attributes(part):
    """Convert review coordinates and UVs to static KN5 triangle vertices."""
    local = part["vertices"][part["faces"]] + IMPORT_ORIGIN - np.r_[ORIGIN, 0.]
    xyz = local[:, :, [0, 2, 1]] * [1, 1, -1]
    normals = np.cross(xyz[:, 1] - xyz[:, 0], xyz[:, 2] - xyz[:, 0])
    lengths = np.linalg.norm(normals, axis=1)
    keep = lengths > 1e-8
    uv = part["uv"][part["faces"][keep]].copy()
    uv[:, :, 1] = 1. - uv[:, :, 1]
    return np.concatenate((xyz[keep], np.repeat((normals[keep] / lengths[keep, None])[:, None], 3, axis=1),
                           uv), axis=2).reshape(-1, 8).astype("<f4")


def build(folders, regions, output):
    output.mkdir()
    grouped, skipped, source_count = source_buildings(folders, regions)
    terrain = Terrain(MASTER / "hk_terrain_5m.npz")
    # Source colours are linear RGB. PNG diffuse textures store sRGB.
    grey = round((1.055 * .8 ** (1 / 2.4) - .055) * 255)
    textures = {"BUILDINGS": output / "official_fallback.png",
                "GOV_BUILDINGS": output / "official_native_grey.png"}
    for material, color in (("BUILDINGS", (173, 166, 146)),
                            ("GOV_BUILDINGS", (grey, grey, grey))):
        Image.new("RGB", (4, 4), color).save(textures[material])
    results, provenance = [], []
    textured_candidates = []
    textured_rejections = Counter()
    if TEXTURED_REVIEW.is_file():
        for record in read(TEXTURED_REVIEW)["models"]:
            if (record["variant"] != "textured_reference" or record["flags"]
                    or record["footprint_hull_iou"] < .60):
                continue
            path = ROOT / record["source_file"]
            if not path.is_file():
                textured_rejections["source_not_cached"] += 1
                continue
            gltf_hash = digest(path)
            if gltf_hash != record["source_gltf_sha256"]:
                textured_rejections["source_changed_since_review"] += 1
                continue
            parts = list(model_primitives(path))
            if not parts or any(part["image"] is None or not part["image"].is_file()
                                or part["uv"] is None or not np.isfinite(part["uv"]).all()
                                or not np.isfinite(part["vertices"]).all() for part in parts):
                textured_rejections["missing_or_invalid_material_data"] += 1
                continue
            vertices = np.concatenate([part["vertices"] + IMPORT_ORIGIN for part in parts])
            buffers = [local_resource(path.parent, b["uri"]) for b in read(path)["buffers"]]
            textured_candidates.append({"id": record["model_id"], "georef_no": record["georef_no"],
                                        "path": path, "parts": parts,
                                        "footprint": MultiPoint(vertices[:, :2]).convex_hull,
                                        "source_hashes": {path.name: gltf_hash} | {p.name: digest(p) for p in buffers},
                                        "native_base_m": float(vertices[:, 2].min()),
                                        "native_top_m": float(vertices[:, 2].max()),
                                        "footprint_hull_iou": record["footprint_hull_iou"],
                                        "building_object_id": record["building_object_id"]})
    for row in regions:
        candidates = grouped.get(row["id"], [])
        if not candidates:
            continue
        region_id = row["id"].replace("hk_full_", "HK_").upper()
        files = MASTER / "regions" / region_id
        records = read(files / "building_footprints_grid.json")["buildings"]
        road, _, _ = surfaces(read(files / "roads_grid.json")["roads"], box(*row["bounds"]))
        accepted, rejected, replaced = select_replacements(candidates, records, road)
        skipped.extend(rejected)
        if not accepted:
            continue
        textured = []
        accepted_georefs = {candidate["id"][1:11] for candidate in accepted if candidate["id"].startswith("B")}
        textured_georefs = set()
        extent = box(*row["bounds"])
        for candidate in textured_candidates:
            georef = candidate["georef_no"]
            if georef not in accepted_georefs or georef in textured_georefs:
                continue
            footprint = candidate["footprint"]
            if not extent.covers(footprint) or footprint.intersection(road).area > max(2., footprint.area * .05):
                textured_rejections["road_or_region_alignment_needs_review"] += 1
                continue
            textured.append(candidate)
            textured_georefs.add(georef)
        accepted = [candidate for candidate in accepted if candidate["id"][1:11] not in textured_georefs]
        fallback = [record for i, record in enumerate(records) if i not in replaced]
        batches, count = building_meshes(fallback, row["origin"], road, terrain, box(*row["bounds"]))
        meshes = [as_mesh(f"FALLBACK_{row['id']}_{i}_{j}", np.concatenate(pieces), ORIGIN,
                          "BUILDINGS", facing_up=False)
                  for (i, j), pieces in sorted(batches.items())]
        native = defaultdict(list)
        for candidate in accepted:
            key = tuple(np.floor((np.asarray(candidate["footprint"].centroid.coords[0]) - ORIGIN) / 200).astype(int))
            native[key].append(candidate["triangles"])
            provenance.append({key: value for key, value in candidate.items()
                               if key not in {"footprint", "triangles"}} | {"region": row["id"]})
        official_triangles = 0
        for (i, j), pieces in sorted(native.items()):
            mesh = as_mesh(f"GOV_BUILDINGS_{row['id']}_{i}_{j}", np.concatenate(pieces), ORIGIN,
                           "GOV_BUILDINGS", facing_up=False)
            meshes.append((*mesh[:4], True, True, 8000.))
            official_triangles += len(mesh[2])
        textured_groups = defaultdict(list)
        for candidate in textured:
            texture_hashes = set()
            for part in candidate["parts"]:
                image = part["image"]
                key = digest(image)
                texture_hashes.add(key)
                texture_path = textures.get("FACADE_" + key[:16])
                if texture_path is None:
                    texture_path = output / ("facade_" + key[:16] + ".jpg")
                    with Image.open(image) as source:
                        prepared_texture = source.convert("RGB")
                        prepared_texture.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
                        prepared_texture.save(texture_path, quality=92, optimize=True)
                    textures["FACADE_" + key[:16]] = texture_path
                textured_groups[key].append(textured_attributes(part))
            provenance.append({"id": candidate["id"], "georef_no": candidate["georef_no"],
                               "building_object_id": candidate["building_object_id"],
                               "source": candidate["path"].relative_to(ROOT).as_posix(),
                               "source_hashes": candidate["source_hashes"], "region": row["id"],
                               "native_base_m": candidate["native_base_m"],
                               "native_top_m": candidate["native_top_m"],
                               "footprint_hull_iou": candidate["footprint_hull_iou"],
                               "texture_sha256": sorted(texture_hashes),
                               "material_role": "official textured facade and roof"})
        for key, triangles in textured_groups.items():
            attribute = np.concatenate(triangles)
            faces = np.arange(len(attribute), dtype=np.int32).reshape(-1, 3)
            material_name = "FACADE_" + key[:16]
            meshes.append(("GOV_FACADE_" + row["id"] + "_" + key[:16], attribute,
                           faces, material_name, True, True, 8000.))
            official_triangles += len(faces)
        path = output / f"official_{row['id']}.kn5"
        settings = {name: {"ambient": .4, "diffuse": .85, "specular": .02}
                    for name in textures if name.startswith("FACADE_")}
        export_arrays(path, meshes, [(name, p.name) for name, p in textures.items()],
                      [(p.name, p) for p in textures.values()], [], material_settings=settings,
                      root_name=f"OFFICIAL_{row['id']}")
        checks = scan(path, require_spawns=False)
        if not checks["passed"] or checks["physical_mesh_hashes"] or checks["logical_nodes"].keys() != {f"OFFICIAL_{row['id']}"}:
            raise ValueError(f"Invalid scenery replacement {path.name}: {checks['errors']}")
        results.append({"region": row["id"], "file": path.name,
                        "sha256": checks["kn5_sha256"], "source_kn5_sha256": digest(row["model"]),
                        "official_buildings": len(accepted) + len(textured),
                        "textured_buildings": len(textured), "osm_footprints_replaced": len(replaced),
                        "remaining_fallback_buildings": count, "official_triangles": official_triangles,
                        "triangles": checks["triangles"], "mesh_nodes": checks["mesh_nodes"],
                        "bytes": checks["file_bytes"]})
        print(f"Verified {row['id']}: {len(accepted) + len(textured)} official buildings "
              f"({len(textured)} textured), {len(replaced)} OSM replacements", flush=True)
    if not results:
        raise ValueError("No official buildings passed source/alignment checks")
    prepared = {"origin_epsg2326": ORIGIN.tolist(), "source_models": source_count,
                "official_buildings": sum(r["official_buildings"] for r in results),
                "textured_buildings": sum(r["textured_buildings"] for r in results),
                "osm_footprints_replaced": sum(r["osm_footprints_replaced"] for r in results),
                "official_triangles": sum(r["official_triangles"] for r in results),
                "models": results, "buildings": provenance, "skipped": skipped,
                "skip_reasons": dict(Counter(row["reason"] for row in skipped)),
                "textured_variant_rejections": dict(textured_rejections),
                "material": "Native source-grey diffuse and reviewed facade and roof atlases",
                "source": "Lands Department 3D Visualisation Map BUILDING models",
                "runtime_test": "pending player test"}
    save(output / "prepared.json", prepared)
    save(output / "hk_full_manifest.json", {"track": "official_buildings", "files": {
        p.relative_to(output).as_posix(): digest(p) for p in sorted(output.rglob("*")) if p.is_file()}})
    return {key: value for key, value in prepared.items() if key not in {"models", "buildings", "skipped"}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-root", action="append", type=Path,
                        help="Extracted source folder containing nontextured_models_* folders. Repeat for more sources.")
    parser.add_argument("--source-root", type=Path, default=ROOT / "release_full_hk/content/tracks")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    regions = regional_inputs(args.source_root.resolve())
    folders = [folder.resolve() for folder in (args.model_root or DEFAULT_SOURCES)]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent, prefix=".official_buildings_") as temporary:
        staged = Path(temporary) / "buildings"
        summary = build(folders, regions, staged)
        publish(staged, args.output)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
