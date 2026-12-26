"""Refit lower ground and crossing roads beneath surveyed non-Kowloon flyovers."""
import argparse
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import shapely as geo
from shapely.geometry import LineString, Polygon, shape

from build_argyle_flyover import Elevations, ground_elevations
from build_hong_kong_tracks import MASTER, surfaces
from build_landsd_surfaces import RoadHeightfield
from collect_build_data import ROOT, digest
from package_hong_kong_map import Kn5, ORIGIN, publish, verify_manifest
from refit_argyle_ground import refit_node, source_terrain
from research_quality_sources import save
from verify_track import scan


PRESETS = {
    "wing_tai": {
        "sheets": ("11-SE-19B",),
        "roads_rel": "regions/HK_E840_N810/roads_grid.json",
        # Refit only the central elevated span over 243675325 / 1567278052;
        # leave approach ramps (73379953, 1567278058) outside the core.
        "areas": (
            (LineString([(843106., 814155.), (843080., 814195.), (843058., 814228.)]).buffer(16.), 20.),
        ),
    },
    "ekc_chatham": {
        "sheets": ("11-NW-20D", "11-NW-25B"),
        "roads_rel": "regions/HK_E834_N816/roads_grid.json",
        # Refit Chatham Rd North / ground corridors beneath the elevated EKC span
        # (225231463 / 45241820), staying strictly inside 11-NW-20D + 11-NW-25B
        # with a 45 m blend so the 10 m DSM-to-native step stays below 20 degrees.
        "areas": (
            (LineString([(837250., 819300.), (837355., 819535.), (837430., 819725.)]).buffer(20.), 45.),
        ),
    },
    "fat_kwong": {
        "sheets": ("11-NW-25B",),
        "roads_rel": "regions/HK_E834_N816/roads_grid.json",
        # Refit Hung Hom ground roads beneath Fat Kwong St Flyover
        # (1518755736 / 1518755737) with a 42 m blend so the ~10 m DSM step
        # stays below 20 degrees inside 11-NW-25B.
        "areas": (
            (LineString([(837280., 818886.), (837355., 818877.), (837435., 818871.)]).buffer(18.), 42.),
        ),
    },
}


def fit_regional_road_grid(roads_path, native, sheet_extent, footprint):
    coverage = footprint.buffer(36.).intersection(sheet_extent.buffer(-5.))
    rows = json.loads(roads_path.read_text(encoding="utf-8"))["roads"]
    roads, lines, _ = surfaces(rows, coverage)
    clipped = [(row, part, width) for row, line, width in lines
               for part in geo.get_parts(line.intersection(coverage))
               if part.geom_type == "LineString" and part.length > .01]
    return RoadHeightfield(clipped, None, coverage, roads,
                           sample_elevation=native.highest, anchor_to_terrain=False), roads


def build(source, output, preset_names, master=MASTER):
    manifest = verify_manifest(source)
    prepared = json.loads((source / "prepared.json").read_text(encoding="utf-8"))
    if prepared["origin_epsg2326"] != ORIGIN.tolist():
        raise ValueError("Detailed surfaces use a different map origin")
    tile_index = json.loads((ROOT / "source/full_map_visualisation/prepared_sources.json").read_text(encoding="utf-8"))["tiles"]
    by_sheet = {row["sheet"]: row for row in tile_index}
    for name in manifest["files"]:
        if name not in {"prepared.json", "road_collision.npz", "cluster_ground_review.json"}:
            shutil.copy2(source / name, output / name)

    total_changed = 0
    all_base_hashes = {}
    all_source_hashes = {}
    for pname in preset_names:
        cfg = PRESETS[pname]
        sheets = cfg["sheets"]
        areas = cfg["areas"]
        source_paths = [next((ROOT / by_sheet[s]["folder"]).glob("TERRAIN*/*/*.gltf")) for s in sheets]
        footprint = geo.union_all([core.buffer(blend) for core, blend in areas])
        extent = geo.union_all([Polygon(by_sheet[s]["bounds_epsg2326"]) for s in sheets], grid_size=.002)
        if not extent.contains(footprint):
            raise ValueError(f"Preset {pname} crosses source sheet boundary")
        game_mask = geo.transform(footprint, lambda xy: (xy - ORIGIN) * [1, -1])
        if not shape(prepared["replacement_mask_game_xz"]).contains(game_mask):
            raise ValueError(f"Preset {pname} crosses detailed surface boundary")
        native = Elevations(np.concatenate([source_terrain(p).triangles for p in source_paths]))
        profile, pavement = fit_regional_road_grid(master / cfg["roads_rel"], native, extent, footprint)
        for path in source_paths:
            all_source_hashes[path.name] = digest(path)
        for row in prepared["models"]:
            if row["sheet"] not in sheets and row["sheet"] != "transition_collar":
                continue
            model_path = output / row["model"]
            model = Kn5(model_path)
            count = sum(refit_node(node, native, profile, pavement, areas) for _, node in model.root.walk()
                        if node.kind == 2 and node.name.startswith(("1ROAD_", "1GRASS_")))
            if not count:
                continue
            all_base_hashes[model_path.name] = row["sha256"]
            total_changed += count
            model.write(model_path)
            checks = scan(model_path, require_spawns=False)
            if not checks["passed"]:
                raise ValueError(checks["errors"])
            row["sha256"] = checks["kn5_sha256"]
            row["bytes"] = checks["file_bytes"]

    if not total_changed:
        raise ValueError("Cluster ground refit touched zero vertices")
    save(output / "prepared.json", prepared)
    roads, _ = ground_elevations(output)
    np.savez_compressed(output / "road_collision.npz", triangles=roads.triangles.astype(float))
    result = {"presets": list(preset_names), "corrected_vertices": total_changed,
              "source_terrain_sha256": all_source_hashes, "base_surface_sha256": all_base_hashes}
    save(output / "cluster_ground_review.json", result)
    save(output / "hk_full_manifest.json", {"track": "landsd_surfaces", "files": {
        p.name: digest(p) for p in output.iterdir() if p.is_file()}})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--preset", action="append", choices=sorted(PRESETS), required=True)
    parser.add_argument("--master", type=Path, default=MASTER)
    args = parser.parse_args()
    if args.source.resolve() == args.output.resolve():
        parser.error("Choose a separate output folder")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent, prefix=".cluster_ground_") as temporary:
        staged = Path(temporary)
        result = build(args.source, staged, args.preset, master=args.master)
        publish(staged, args.output)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
