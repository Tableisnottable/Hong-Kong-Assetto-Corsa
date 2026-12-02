"""Acquire and align the official source layers for a Chung Ngai Street detail sample."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re

import numpy as np
from shapely.geometry import Polygon, box

from collect_build_data import Collector, EXTRAS, ROOT, TILE_FIELDS
from prepare_building_review import ORIGIN as KAM_TIN_ORIGIN, model_primitives
from prepare_collected_data import axis_order_check, clip_buildings, clip_ib1000, terrain_crop, unpack
from prepare_full_loop_data import mosaic_orthophotos
from research_quality_sources import DATASETS, inspect_dataset, public, save

BOUNDS = [836440, 818960, 836960, 819390]
ORIGIN = [836700, 819200]
RAW = ROOT / "source/chung_ngai_detail"
OUTPUT = ROOT / "gis/chung_ngai_detail"
MASTER_INDEX = ROOT / "source/hong_kong_master/index"
LAYERS = ("lidar_dtm_2020", "ib1000", "tdop", "nontextured_models")


def selected_tiles(layer):
    path = MASTER_INDEX / f"{layer}_features.json"
    tiles = json.loads(path.read_text(encoding="utf-8"))["features"]
    extent = box(*BOUNDS)
    rows = [tile for tile in tiles if Polygon(tile["geometry"]["rings"][0]).intersection(extent).area > 0]
    if not 1 <= len(rows) <= 6:
        raise ValueError(f"Unexpected {layer} coverage: {len(rows)} sheets")
    return rows


def prepare_building_candidates(folders, footprints):
    features = json.loads((ROOT / footprints["file"]).read_text(encoding="utf-8"))["features"]
    refs = {str(feature["properties"]["GeoRefNo"]) for feature in features}
    offset = KAM_TIN_ORIGIN - [*ORIGIN, 0.]
    rows = []
    seen = set()
    for folder in folders:
        for path in sorted(folder.glob("BUILDING/*/*.gltf")):
            match = re.match(r"B(\d{10})", path.stem)
            if not match or match[1] not in refs or path.stem in seen:
                continue
            seen.add(path.stem)
            parts = list(model_primitives(path))
            vertices = [part["vertices"] + offset for part in parts]
            if not vertices:
                continue
            combined = np.concatenate(vertices)
            if not np.isfinite(combined).all():
                raise ValueError(f"Invalid source building coordinates: {path.stem}")
            faces = np.concatenate([part["faces"] + start for part, start in
                                    zip(parts, np.cumsum([0] + [len(v) for v in vertices[:-1]]))])
            mesh = OUTPUT / f"building_{path.stem}.npz"
            np.savez_compressed(mesh, vertices=combined, faces=faces)
            rows.append({"id": path.stem, "mesh": mesh.name, "georeference": match[1],
                         "source": path.relative_to(ROOT).as_posix(), "triangles": len(faces)})
    save(OUTPUT / "building_candidates.json", rows)
    return {"candidate_models": len(rows), "matched_georeferences": len({row["georeference"] for row in rows}),
            "triangles": sum(row["triangles"] for row in rows)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--without-lidar", action="store_true",
                        help="Prepare imagery, iB1000 and buildings while LiDAR downloads are pending.")
    args = parser.parse_args()
    index = RAW / "index"
    index.mkdir(parents=True, exist_ok=True)
    layers = LAYERS[1:] if args.without_lidar else LAYERS
    tasks = []
    for layer in layers:
        rows = selected_tiles(layer)
        save(index / f"{layer}_features.json", {"features": rows})
        sheet_key, url_key = TILE_FIELDS[layer]
        for tile in rows:
            attrs = tile["attributes"]
            name = f"{layer}_{attrs[sheet_key]}.zip"
            tasks.append((name, layer, attrs[url_key], RAW / "archives" / name, []))
    dictionary = "ib1000_GML_resources.zip"
    tasks.append((dictionary, "dictionary", EXTRAS[dictionary], RAW / "references" / dictionary,
                  [ROOT / "source/map_build_full_loop/references" / dictionary]))
    tasks.sort(key=lambda task: task[1] != "tdop")
    collector = Collector(RAW, total_mib=1536, file_mib=1024, whole_file_range=True)
    with ThreadPoolExecutor(max_workers=8) as pool:
        records = list(pool.map(collector.fetch, tasks))
    manifest = {"bounds_epsg2326": BOUNDS, "origin_epsg2326": ORIGIN, "files": records}
    save(RAW / ("context_manifest.json" if args.without_lidar else "local_manifest.json"), manifest)
    failed = [entry["name"] for entry in records if entry["status"] != "PASS"]
    if failed:
        raise RuntimeError(f"Source archives need a retry: {', '.join(failed)}")

    footprint_cache = index / "buildings_features.json"
    if not footprint_cache.exists():
        inspect_dataset(("buildings", DATASETS["buildings"]), BOUNDS, index)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    extracted = {layer: [] for layer in (*layers, "dictionary")}
    for entry in records:
        path = Path(entry["local_path"])
        extracted[entry["role"]].append(unpack(path, RAW / "extracted" / path.stem, entry["sha256"]))
    ib1000 = extracted["ib1000"]
    photo = [{"role": "tdop", "folder": path.relative_to(ROOT).as_posix()} for path in extracted["tdop"]]
    report = {
        "scope": "Chung Ngai Street detailed authoring inputs",
        "bounds_epsg2326": BOUNDS,
        "origin_epsg2326": ORIGIN,
        "terrain": None if args.without_lidar else terrain_crop(
            extracted["lidar_dtm_2020"], BOUNDS, OUTPUT, "chung_ngai", ORIGIN),
        "orthophoto": mosaic_orthophotos(RAW, photo, BOUNDS, OUTPUT, "chung_ngai"),
        "axis_check": axis_order_check(RAW, ib1000, BOUNDS),
        "ib1000": clip_ib1000(RAW, ib1000, BOUNDS, OUTPUT, "chung_ngai"),
        "buildings": clip_buildings(RAW, BOUNDS, OUTPUT, "chung_ngai"),
        "files": [{key: value for key, value in entry.items() if key != "local_path"} for entry in records],
    }
    report["clean_building_candidates"] = prepare_building_candidates(extracted["nontextured_models"], report["buildings"])
    name = "chung_ngai_context_sources.json" if args.without_lidar else "chung_ngai_detail_sources.json"
    save(ROOT / "reports" / name, public(report))
    print(json.dumps({key: report[key] for key in ("terrain", "orthophoto", "buildings")}, indent=2))


if __name__ == "__main__":
    main()
