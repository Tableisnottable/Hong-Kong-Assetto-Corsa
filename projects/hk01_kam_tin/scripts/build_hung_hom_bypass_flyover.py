"""Export a survey-backed Hung Hom Bypass mainline viaduct candidate (TST East - Hung Hom)."""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from scipy.interpolate import PchipInterpolator
import shapely as geo

from build_argyle_flyover import Elevations, ground_elevations, review_approach_joins
from build_hong_kong_tracks import MASTER
from build_landsd_surfaces import triangle_mesh
from build_tsuen_wan_flyover import (
    reject_vertical_outliers,
    smooth_widths,
)
from shapely.geometry import LineString


def _allowed_hhb_way(record):
    if record["access_state"] == "public_candidate":
        return True
    # Hung Hom Bypass WB west end (888170979, 85460155) carries only a learner-driver ban.
    return (record["access_state"] == "review"
            and record["tags"].get("motor_vehicle:conditional") == "no @ (learner)")


def join_variable_chain(records, way_ids):
    by_id = {row["osm_id"]: row for row in records}
    coords, widths, ends = [], [], []
    dist = 0.
    for idx, wid in enumerate(way_ids):
        row = by_id[wid]
        if not _allowed_hhb_way(row):
            raise ValueError(f"Way {wid} is not a public road candidate")
        pts = np.asarray(row["xy"], dtype=float)
        if idx == 0:
            coords.extend(pts)
        else:
            if np.linalg.norm(pts[0] - coords[-1]) > .05:
                raise ValueError(f"Way {wid} does not connect to previous end")
            coords.extend(pts[1:])
        start = dist
        dist += float(LineString(pts).length)
        widths.append(float(row["width_m"]))
        ends.append((start, dist))
    return LineString(coords), widths, ends


def named_approach(records, endpoint, way_id):
    end = np.asarray(endpoint, dtype=float)
    matches = []
    for row in records:
        if row["osm_id"] != way_id or not _allowed_hhb_way(row):
            continue
        if row["tags"].get("bridge") or row["tags"].get("tunnel") or row["tags"].get("layer"):
            continue
        pts = np.asarray(row["xy"], dtype=float)
        if np.linalg.norm(pts[0] - end) <= .05:
            direction = pts[1] - pts[0]
            matches.append((row["osm_id"], direction / np.linalg.norm(direction), float(row["width_m"])))
        elif np.linalg.norm(pts[-1] - end) <= .05:
            direction = pts[-2] - pts[-1]
            matches.append((row["osm_id"], direction / np.linalg.norm(direction), float(row["width_m"])))
    if len(matches) != 1:
        raise ValueError(f"Expected public approach way {way_id} at {endpoint}, got {len(matches)}")
    return matches[0]
from collect_build_data import ROOT, digest
from kn5_test_writer import export_arrays
from package_hong_kong_map import ORIGIN, publish, surface_texture_updates
from prepare_building_review import ORIGIN as SOURCE_ORIGIN, model_primitives
from research_quality_sources import save
from verify_track import scan


EXTRACTED = ROOT / "source/full_map_visualisation/extracted"
SHEETS = ("11-NW-25A", "11-NW-25B", "11-NW-25C", "11-NW-25D", "11-SW-5A", "11-SW-5B")
GROUND = ROOT / "gis/landsd_surfaces_v04_6"
OUTPUT = ROOT / "gis/kowloon_flyovers/hung_hom_bypass_v04_6_candidate"
CARRIAGEWAYS = {
    "EASTBOUND": {
        "ways": [
            33613802, 1120037542, 1120037541, 1120037545, 1120037547,
            1120037546, 1384347581,
        ],
        "approaches": (888170980, 33613801),
    },
    "WESTBOUND": {
        "ways": [
            1384717388, 891843005, 441937726, 1120037548, 1120037540,
            1120037539, 33613814, 888170979,
        ],
        "approaches": (435674067, 85460155),
    },
}


def collect_corridor_source(corridor_bbox):
    parts, used_files = [], []
    for sh in SHEETS:
        for sub in ("INFRASTRUCTURE", "INFRASTRUCTURE(TB)"):
            infra_dir = EXTRACTED / sh / sub
            if not infra_dir.is_dir():
                continue
            for gltf in sorted(infra_dir.rglob("*.gltf")):
                model_parts = []
                for prim in model_primitives(gltf):
                    tris = (prim["vertices"] + SOURCE_ORIGIN)[prim["faces"]]
                    if not len(tris):
                        continue
                    xy_min = tris[:, :, :2].min(axis=(0, 1))
                    xy_max = tris[:, :, :2].max(axis=(0, 1))
                    if (xy_max[0] < corridor_bbox[0] or xy_min[0] > corridor_bbox[2]
                            or xy_max[1] < corridor_bbox[1] or xy_min[1] > corridor_bbox[3]):
                        continue
                    n = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
                    up = n[:, 2] > .92 * np.maximum(np.linalg.norm(n, axis=1), 1e-12)
                    if up.any():
                        game = tris[up][:, :, [0, 2, 1]]
                        game[:, :, [0, 2]] = (game[:, :, [0, 2]] - ORIGIN) * [1, -1]
                        model_parts.append(game)
                if model_parts:
                    parts.extend(model_parts)
                    used_files.append(gltf)
    if not parts:
        raise ValueError("No Hung Hom Bypass infrastructure deck triangles found")
    return Elevations(np.concatenate(parts)), used_files


def deck_mesh(name, sections, heights, stations):
    xz = (sections - ORIGIN) * [1, -1]
    xyz = np.stack((xz[:, :, 0], heights, xz[:, :, 1]), axis=2)
    transverse = np.linalg.norm(sections - sections[:, :1], axis=2)
    uv = np.stack(np.broadcast_arrays(transverse, stations[:, None]), axis=2) / 3.
    vertices = np.concatenate((xyz, np.zeros_like(xyz), uv), axis=2).reshape(-1, 8)
    cols = sections.shape[1]
    rows = np.arange(len(stations) - 1)[:, None] * cols + np.arange(cols - 1)
    faces = rows[:, :, None, None] + np.array([[0, 1, cols + 1], [0, cols + 1, cols]])
    return triangle_mesh(f"1ROAD_HUNG_HOM_BYPASS_{name}", vertices[faces.reshape(-1, 3)], "ASPHALT")


def build_deck(name, cfg, records, source, approach_roads, columns=7, step_m=2.5):
    line, seg_widths, seg_ends = join_variable_chain(records, cfg["ways"])
    approaches = [
        named_approach(records, line.coords[0], cfg["approaches"][0]),
        named_approach(records, line.coords[-1], cfg["approaches"][1]),
    ]
    nodes = np.asarray(line.coords)
    chainages = np.r_[0., np.cumsum(np.linalg.norm(np.diff(nodes, axis=0), axis=1))]
    stations = np.unique(np.r_[chainages, np.linspace(0., line.length, int(np.ceil(line.length / step_m)) + 1)])
    stations = stations[np.r_[True, np.diff(stations) > 1e-5]]
    centres = geo.get_coordinates(geo.line_interpolate_point(line, stations))
    ahead = geo.get_coordinates(geo.line_interpolate_point(line, np.minimum(line.length, stations + .25)))
    behind = geo.get_coordinates(geo.line_interpolate_point(line, np.maximum(0., stations - .25)))
    tangent = ahead - behind
    lateral = tangent[:, [1, 0]] * [-1., 1.] / np.linalg.norm(tangent, axis=1)[:, None]

    caps, cap_levels = [], []
    for endpoint, sign, (_, outward, approach_width) in zip(centres[[0, -1]], (-1., 1.), approaches):
        side = sign * outward[[1, 0]] * [-1., 1.]
        offsets = np.linspace(-approach_width / 2., approach_width / 2., columns)
        caps.append(endpoint + offsets[:, None] * side)
        inside = endpoint + (offsets * .99)[:, None] * side
        exact = approach_roads.highest(inside + .05 * outward)
        if not np.isfinite(exact).all():
            fallback = approach_roads.highest(endpoint + (offsets * .95)[:, None] * side + .05 * outward)
            exact = np.where(np.isfinite(exact), exact, fallback)
        cap_levels.append(exact)
    cap_levels = np.asarray(cap_levels)
    if not np.isfinite(cap_levels).all():
        raise ValueError(f"Hung Hom Bypass {name} approach cap lacks full support: {cap_levels}")

    widths = smooth_widths(stations, seg_widths, seg_ends, blend_m=10.)
    u_cols = np.linspace(-.5, .5, columns)[None, :]
    offsets = widths[:, None] * u_cols
    mid_col = columns // 2
    sample_xy = centres + lateral * offsets[:, mid_col:mid_col + 1]
    native = reject_vertical_outliers(stations, source.highest(sample_xy))
    native = reject_vertical_outliers(stations, native, max_jump_m=0.30, window_m=18.)
    end_blend = 42.
    native[(stations < end_blend) | (stations > line.length - end_blend)] = np.nan
    native[[0, -1]] = cap_levels[:, mid_col]
    anchors = np.isfinite(native)
    if anchors.sum() < 20:
        raise ValueError(f"Hung Hom Bypass {name} provides insufficient deck elevations ({anchors.sum()})")
    intervals = np.diff(stations[anchors])
    if intervals.max() > 48.:
        raise ValueError(f"Hung Hom Bypass {name} interpolation gap too large: {intervals.max():.1f} m")
    heights = PchipInterpolator(stations[anchors], native[anchors])(stations)
    grade = np.abs(np.diff(heights) / np.diff(stations))
    if grade.max() > .18:
        raise ValueError(f"Hung Hom Bypass {name} exceeds 18% grade at {stations[grade.argmax()]:.1f} m: {grade.max():.1%}")
    sections = centres[:, None, :] + lateral[:, None, :] * offsets[:, :, None]
    base_ends = sections[[0, -1]].copy()
    deck_y = np.broadcast_to(heights[:, None], sections.shape[:2]).copy()
    for cap, edge_y, base_end, inward_m in zip(caps, cap_levels, base_ends, (stations, line.length - stations)):
        weight = np.clip(1. - inward_m / 42., 0., 1.)
        weight = weight * weight * (3. - 2. * weight)
        sections += weight[:, None, None] * (cap - base_end)
        deck_y += weight[:, None] * (edge_y - edge_y[mid_col])

    mesh = deck_mesh(name, sections, deck_y, stations)
    deck_triangles = mesh[1][mesh[2], :3]
    footprint = geo.union_all(geo.polygons(deck_triangles[:, :, [0, 2]]))
    collision = Elevations(deck_triangles)
    joins = review_approach_joins(sections[:, [0, 3, 6]], approaches, collision, approach_roads)
    checks = sections[:, 1:6]
    actual = collision.highest(checks.reshape(-1, 2)).reshape(checks.shape[:2])
    expected = deck_y[:, 1:6]
    errors = np.abs(actual[1:-1] - expected[1:-1])
    if not np.isfinite(errors).all() or errors.max() > .02:
        raise ValueError(f"Float32 Hung Hom Bypass {name} collision error")
    lower_y = approach_roads.highest(checks.reshape(-1, 2)).reshape(checks.shape[:2])
    crossings = (stations >= 50.) & (stations <= line.length - 50.)
    sep = (expected - lower_y)[crossings]
    sep = sep[np.isfinite(sep)]
    out_widths = np.linalg.norm(sections[:, 0] - sections[:, -1], axis=1)
    if out_widths.min() < 6.0:
        raise ValueError(f"Hung Hom Bypass {name} pinched below 6.0 m: min={out_widths.min():.2f} m")
    report = {
        "carriageway": name, "ways": cfg["ways"], "length_m": round(line.length, 2),
        "candidate_width_m": np.round([out_widths.min(), out_widths.max()], 2).tolist(),
        "elevation_anchors": int(anchors.sum()),
        "longest_interpolated_gap_m": round(float(intervals.max()), 2),
        "maximum_grade": round(float(grade.max()), 4),
        "collision_probes": errors.size,
        "minimum_road_to_deck_separation_m": round(float(sep.min()), 3) if len(sep) else None,
        "approach_joins": joins,
    }
    return mesh, footprint, checks, expected, report


def build(output, ground_folder, master=MASTER):
    roads_path = master / "regions/HK_E834_N816/roads_grid.json"
    records = json.loads(roads_path.read_text(encoding="utf-8"))["roads"]
    corridor_bbox = (836480., 817700., 837280., 818200.)
    source, used_files = collect_corridor_source(corridor_bbox)
    approach_roads, _ = ground_elevations(ground_folder)

    meshes, footprints, reports, probe_data = [], [], [], {}
    for name, cfg in CARRIAGEWAYS.items():
        mesh, fp, checks, expected, report = build_deck(name, cfg, records, source, approach_roads)
        meshes.append(mesh)
        footprints.append((name, fp))
        reports.append(report)
        probe_data[f"{name.lower()}_xy_epsg2326"] = checks
        probe_data[f"{name.lower()}_road_y_m"] = expected

    overlap = footprints[0][1].intersection(footprints[1][1]).area
    if overlap > .001:
        raise ValueError(f"Hung Hom Bypass carriageway collision overlaps by {overlap:.3f} m²")

    asphalt = output / "hk_asphalt.dds"
    asphalt.write_bytes(surface_texture_updates()[asphalt.name])
    model = output / "hung_hom_bypass_flyover_road_candidate.kn5"
    export_arrays(model, meshes, [("ASPHALT", asphalt.name)], [(asphalt.name, asphalt)], [],
                  root_name="HK_HUNG_HOM_BYPASS_FLYOVER")
    checks_scan = scan(model, require_spawns=False)
    if not checks_scan["passed"]:
        raise ValueError(checks_scan["errors"])
    np.savez_compressed(output / "clearance_probes.npz", **probe_data)
    save(output / "review.json", {
        "model": model.name, "sha256": digest(model),
        "origin_epsg2326": ORIGIN.tolist(),
        "landsd_infrastructure_models": [p.name for p in used_files],
        "carriageway_overlap_m2": round(float(overlap), 6),
        "source_mesh_sha256s": {p.name: digest(p) for p in used_files},
        "roads_grid_sha256": digest(roads_path),
        "carriageways": reports,
    })
    save(output / "hk_full_manifest.json", {"track": "hung_hom_bypass_flyover_road_candidate", "files": {
        p.name: digest(p) for p in output.iterdir() if p.is_file()}})
    print(json.dumps(reports, indent=2), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ground", type=Path, default=GROUND)
    parser.add_argument("--master", type=Path, default=MASTER)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent, prefix=".hung_hom_bypass_") as temporary:
        staged = Path(temporary) / "candidate"
        staged.mkdir()
        build(staged, args.ground, master=args.master)
        publish(staged, args.output)


if __name__ == "__main__":
    main()
