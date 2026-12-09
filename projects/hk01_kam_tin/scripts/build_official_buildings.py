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
        path = output / f"official_{row['id']}.kn5"
        export_arrays(path, meshes, [(name, p.name) for name, p in textures.items()],
                      [(p.name, p) for p in textures.values()], [], root_name=f"OFFICIAL_{row['id']}")
        checks = scan(path, require_spawns=False)
        if not checks["passed"] or checks["physical_mesh_hashes"] or checks["logical_nodes"].keys() != {f"OFFICIAL_{row['id']}"}:
            raise ValueError(f"Invalid scenery replacement {path.name}: {checks['errors']}")
        results.append({"region": row["id"], "file": path.name,
                        "sha256": checks["kn5_sha256"], "source_kn5_sha256": digest(row["model"]),
                        "official_buildings": len(accepted), "osm_footprints_replaced": len(replaced),
                        "remaining_fallback_buildings": count, "official_triangles": official_triangles,
                        "triangles": checks["triangles"], "mesh_nodes": checks["mesh_nodes"],
                        "bytes": checks["file_bytes"]})
        print(f"Verified {row['id']}: {len(accepted)} official buildings, {len(replaced)} OSM replacements", flush=True)
    if not results:
        raise ValueError("No official buildings passed source/alignment checks")
    prepared = {"origin_epsg2326": ORIGIN.tolist(), "source_models": source_count,
                "official_buildings": len(provenance), "osm_footprints_replaced": sum(r["osm_footprints_replaced"] for r in results),
                "official_triangles": sum(r["official_triangles"] for r in results),
                "models": results, "buildings": provenance, "skipped": skipped,
                "skip_reasons": dict(Counter(row["reason"] for row in skipped)),
                "material": "Native uniform linear 0.8 grey converted to an sRGB diffuse texture",
                "source": "Lands Department non-textured 3D Visualisation Map BUILDING models",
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
