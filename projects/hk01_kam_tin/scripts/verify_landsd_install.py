"""Check installed hashes, detailed-road lane support, sheet seams and road grades."""
import argparse
import configparser
import json
from pathlib import Path

import numpy as np
import shapely as geo
from shapely.geometry import Point, box, shape

from build_hong_kong_tracks import MASTER, Terrain, surfaces
from collect_build_data import ROOT, digest
from package_hong_kong_map import ORIGIN, TRACK, verify_manifest
from research_quality_sources import save
from verify_track import support


def check_boundary_seams(triangles, mask, roads, terrain):
    """Probe every metre of road width where detailed collision meets old terrain."""
    tree = geo.STRtree(geo.polygons(triangles[:, :, [0, 2]]))
    boundary = geo.transform(mask.boundary, lambda xy: xy * [1, -1] + ORIGIN)
    samples, failures, differences, xy_snaps = 0, [], [], []
    for part in geo.get_parts(roads.intersection(boundary)):
        if part.geom_type != "LineString" or part.length < .01:
            continue
        # Sample within the paved width. Exact polygon corners move by a
        # millimetre during float32 export and do not represent tyre positions.
        inset = min(.05, part.length / 4.)
        stations = np.linspace(inset, part.length - inset, max(2, int(np.ceil(part.length)) + 1))
        xy = geo.get_coordinates(geo.line_interpolate_point(part, stations))
        expected = terrain.height(xy)
        for point, baseline in zip(xy, expected):
            xz = (point - ORIGIN) * [1, -1]
            ids = tree.query(Point(xz).buffer(.002), predicate="intersects")
            hit = support(np.array([xz[0], baseline, xz[1]]), triangles[ids])
            if hit is None and len(ids):
                distances = geo.distance(tree.geometries[ids], Point(xz))
                nearest = int(np.argmin(distances))
                if distances[nearest] <= .002:
                    snapped = geo.get_coordinates(geo.shortest_line(Point(xz), tree.geometries[ids[nearest]]))[-1]
                    hit = support(np.array([snapped[0], baseline, snapped[1]]), triangles[ids])
                    xy_snaps.append(float(distances[nearest]))
            samples += 1
            if hit is None or not np.isfinite(baseline):
                failures.append({"xy_epsg2326": point.tolist(), "reason": "missing_seam_support"})
                continue
            difference = abs(hit["surface_y_m"] - baseline)
            differences.append(difference)
            if difference > .03:
                failures.append({"xy_epsg2326": point.tolist(), "height_difference_m": difference})
    return {"probes": samples, "failed_probes": len(failures), "failures": failures[:100],
            "maximum_height_difference_m": max(differences, default=None),
            "maximum_float32_xy_snap_m": max(xy_snaps, default=0.),
            "tolerance_m": .03, "passed": bool(samples) and not failures}


def verify(ac_root, surface_folder):
    installed = ac_root / "content/tracks" / TRACK
    manifest = verify_manifest(installed)
    prepared = json.loads((surface_folder / "prepared.json").read_text(encoding="utf-8"))
    mask = shape(prepared["replacement_mask_game_xz"])
    coverage = geo.transform(mask, lambda xy: xy * [1, -1] + ORIGIN)
    with np.load(surface_folder / "road_collision.npz") as data:
        triangles = data["triangles"]
    surface_hashes_match = all(digest(installed / row["model"]) == row["sha256"] for row in prepared["models"])
    tree = geo.STRtree(geo.polygons(triangles[:, :, [0, 2]]))
    failures, samples, road_shapes = [], 0, []
    min_clearance, max_clearance = float("inf"), float("-inf")
    inner = coverage.buffer(-2.)
    for region in prepared["affected_regions"]:
        region_id = region.replace("hk_full_", "HK_").upper()
        folder = MASTER / "regions" / region_id
        records = json.loads((folder / "roads_grid.json").read_text(encoding="utf-8"))["roads"]
        roads, lines, _ = surfaces(records, coverage)
        road_shapes.append(roads)
        for row, line, width in lines:
            for part in geo.get_parts(line.intersection(inner)):
                if part.geom_type != "LineString" or part.length < 1.:
                    continue
                stations = np.linspace(.25, part.length - .25, max(2, int(np.ceil(part.length / 5.))))
                for station in stations:
                    centre = np.asarray(part.interpolate(station).coords[0])
                    direction = (np.asarray(part.interpolate(min(part.length, station + .2)).coords[0])
                                 - np.asarray(part.interpolate(max(0., station - .2)).coords[0]))
                    length = np.linalg.norm(direction)
                    if length < .01:
                        continue
                    lateral = np.array([-direction[1], direction[0]]) / length * min(1.5, width * .2)
                    for xy in (centre - lateral, centre, centre + lateral):
                        if not roads.covers(Point(xy)):
                            continue
                        xz = (xy - ORIGIN) * [1, -1]
                        ids = tree.query(Point(xz), predicate="intersects")
                        hit = support(np.array([xz[0], 0., xz[1]]), triangles[ids])
                        samples += 1
                        if hit is None:
                            failures.append({"road": row.get("tags", {}).get("name", row.get("id")),
                                             "xy_epsg2326": xy.tolist()})
                        else:
                            min_clearance = min(min_clearance, hit["surface_y_m"])
                            max_clearance = max(max_clearance, hit["surface_y_m"])
    cross = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
    slopes = np.degrees(np.arccos(np.clip(cross[:, 1] / np.linalg.norm(cross, axis=1), -1., 1.)))
    centres = triangles[:, :, [0, 2]].mean(axis=1)
    interior = geo.distance(geo.points(centres), mask.boundary) >= 35.
    seams = check_boundary_seams(triangles, mask, geo.union_all(road_shapes),
                                 Terrain(MASTER / "hk_terrain_5m.npz"))
    steep = int((slopes > 25.).sum())
    models_ini = installed / "models.ini"
    ini = configparser.ConfigParser()
    ini.read(models_ini, encoding="utf-8")
    names = [ini.get(section, "FILE") for section in ini.sections()]
    models_valid = (len(names) == len(set(names)) and all((installed / name).is_file() for name in names)
                    and all(" =" not in line and "= " not in line
                            for line in models_ini.read_text(encoding="utf-8").splitlines() if "=" in line))
    scenery_report = json.loads((installed / "landsd_scenery_report.json").read_text(encoding="utf-8"))
    build_report = json.loads((installed / "build_report.json").read_text(encoding="utf-8"))
    scenery_categories = scenery_report.get("categories", {})
    build_scenery = build_report.get("landsd_scenery", {})
    report = {"track": TRACK, "installed_files_verified": len(manifest["files"]),
              "model_list_references_verified": len(names), "model_list_valid": models_valid,
              "installed_surface_models_match_prepared": surface_hashes_match,
              "detailed_road_lane_probes": samples, "unsupported_lane_probes": len(failures),
              "unsupported_samples": failures[:100], "detailed_road_triangles": len(triangles),
              "interior_max_road_slope_degrees": float(slopes[interior].max()),
              "transition_road_triangles_above_25_degrees": int(((slopes > 25.) & ~interior).sum()),
              "road_triangles_above_25_degrees": steep,
              "outer_boundary_seams": seams,
              "supported_road_height_range_m": [min_clearance, max_clearance],
              "surface_preparation_sha256": digest(surface_folder / "prepared.json"),
              "installed_roadside_scenery_sha256": digest(installed / "landsd_kowloon_scenery.kn5"),
              "installed_roadside_scenery_triangles": scenery_report["triangles"],
              "installed_roadside_scenery_categories": scenery_categories,
              "installed_roadside_scenery_mesh_nodes": build_scenery.get("mesh_nodes"),
              "installed_roadside_scenery_texture_gpu_payload_bytes": build_scenery.get("texture_gpu_payload_bytes"),
              "installed_authored_roadside_trees": scenery_report.get("authored_trees", 0),
              "installed_authored_tree_roadside_band_m": scenery_report.get("roadside_band_m"),
              "installed_source_canopy_faces_replaced": scenery_report.get("source_vegetation_faces_replaced", 0),
              "installed_build_scenery_triangles": build_report["landsd_scenery"]["triangles"],
              "file_integrity_passed": models_valid and surface_hashes_match,
              "road_geometry_passed": not failures and bool(samples) and not steep and seams["passed"],
              "passed": not failures and models_valid and surface_hashes_match and bool(samples)
                        and not steep and seams["passed"],
              "runtime_driving_and_fps": "pending separate in-game test"}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ac-root", type=Path, required=True)
    parser.add_argument("--surfaces", type=Path, default=ROOT / "gis/landsd_surfaces")
    parser.add_argument("--report", type=Path, default=ROOT / "reports/landsd_baseline_verification.json")
    args = parser.parse_args()
    report = verify(args.ac_root, args.surfaces)
    if args.report.is_file():
        previous = json.loads(args.report.read_text(encoding="utf-8"))
        for key in ("build", "automated_regression_tests_passed", "launch", "previews"):
            if key in previous:
                report[key] = previous[key]
    installed_build = json.loads((args.ac_root / "content/tracks" / TRACK / "build_report.json").read_text(encoding="utf-8"))
    report["build"] = {key: installed_build[key] for key in
                        ("version", "region_count", "road_line_km_rounded_from_region_metadata",
                         "triangles", "model_bytes", "official_buildings", "landsd_surfaces",
                         "landsd_scenery") if key in installed_build}
    save(args.report, report)
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
