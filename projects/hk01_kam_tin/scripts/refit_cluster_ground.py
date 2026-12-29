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
        "sheets": ("11-NW-20B", "11-NW-20D", "11-NW-25B", "11-NE-16A", "11-NE-16C"),
        "roads_rel": "regions/HK_E834_N816/roads_grid.json",
        # Refit Chatham Rd North / Ma Tau Wai Rd / San Shan Rd corridors beneath
        # the full elevated EKC span across Kowloon City / To Kwa Wan / Ma Tau Kok.
        "areas": (
            (LineString([(837190., 819165.), (837250., 819300.), (837355., 819535.), (837465., 819800.), (837555., 819995.)]).buffer(20.), 45.),
        ),
    },
    "fat_kwong": {
        "sheets": ("11-NW-25B", "11-NE-21A"),
        "roads_rel": "regions/HK_E834_N816/roads_grid.json",
        # Refit Hung Hom ground roads (incl. Man Yue St) beneath Fat Kwong St Flyover
        # across 11-NW-25B and 11-NE-21A where 5 m DTM rises ~10 m above native ground.
        "areas": (
            (LineString([(837270., 818886.), (837355., 818877.), (837495., 818876.)]).buffer(18.), 42.),
        ),
    },
    "tsing_tsuen_yi": {
        "sheets": ("6-SE-25A", "6-SE-25B", "6-SE-25C", "6-SE-25D"),
        "roads_rel": "regions/HK_E828_N822/roads_grid.json",
        # Refit Tsing Yi shoreline ground roads beneath Tsing Tsuen Rd / Tsing Yi
        # North Bridge where the 5 m DTM embeds the elevated deck 18-22 m above
        # native terrain (5.0-7.0 m).
        "areas": (
            (LineString([(828940., 824460.), (829180., 824508.)]).buffer(22.), 55.),
        ),
    },
    "hung_hom_bypass": {
        "sheets": ("11-NW-25C", "11-NW-25D", "11-SW-5A", "11-SW-5B"),
        "roads_rel": "regions/HK_E834_N816/roads_grid.json",
        # Refit Hung Luen Rd / Hung Lok Rd / Salisbury Rd AND east Hung Hom South Rd
        # ramp (33613801/435674067..1207904364/1207652526) where 5 m DTM smears to 15-21.5 m vs 3.7-8.3 m native.
        "areas": (
            (LineString([
                (836615., 817790.), (836725., 817828.), (836895., 817875.),
                (837055., 817968.), (837180., 818055.), (837245., 818145.),
                (837300., 818220.),
            ]).buffer(24.), 42.),
        ),
    },
    "salisbury_tst": {
        "sheets": ("11-NW-25C", "11-NW-25D", "11-SW-5A", "11-SW-5B"),
        "roads_rel": "regions/HK_E834_N816/roads_grid.json",
        # Refit lower Salisbury Rd beneath viaduct 85460136 AND north approach 1384191893/817600056
        # where 5 m DTM spikes to 8.4-11.3 m vs 4.2-5.0 m native; 48 m blend keeps west shoulder < 25 deg.
        "areas": (
            (LineString([(836670., 817890.), (836675., 818010.), (836686., 818140.), (836695., 818220.)]).buffer(16.), 48.),
        ),
    },
    "kwai_chung_cw": {
        "sheets": ("7-SW-17C",),
        "roads_rel": "regions/HK_E828_N822/roads_grid.json",
        # Refit Kwai Chung Rd south approach beneath Cheung Wing Rd Flyover where
        # 5 m DTM smears up to +6.5 m above native terrain (10.5-14.9 m vs 7.6-8.9 m).
        "areas": (
            (LineString([
                (831786., 825270.), (831802., 825325.), (831818., 825375.),
            ]).buffer(16.), 45.),
        ),
    },
    "kwai_chung_north": {
        "sheets": ("7-SW-21D", "7-SW-22C", "7-SW-22A"),
        "roads_rel": "regions/HK_E828_N822/roads_grid.json",
        # Refit lower Kwai Chung Rd beneath Kwai Hing-Kwai Fong twin-deck viaduct + north
        # approach where 5 m DTM smears +5-8 m above native terrain (11.7-14.7 m vs 6.4-6.7 m).
        "areas": (
            (LineString([
                (831373., 824075.), (831416., 824160.), (831445., 824245.),
                (831498., 824410.), (831555., 824570.), (831602., 824715.),
            ]).buffer(16.), 40.),
            (LineString([
                (831602., 824715.), (831653., 824855.), (831663., 824880.),
            ]).buffer(20.), 58.),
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
