"""Export a survey-backed Route 5 Tsuen Wan Road viaduct candidate (cluster_07)."""
import argparse
from collections import Counter
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from scipy.interpolate import PchipInterpolator
import shapely as geo
from shapely.geometry import LineString

from build_argyle_flyover import Elevations, ground_elevations, review_approach_joins
from build_hong_kong_tracks import MASTER
from build_landsd_surfaces import triangle_mesh
from collect_build_data import ROOT, digest
from kn5_test_writer import export_arrays
from package_hong_kong_map import ORIGIN, publish, surface_texture_updates
from prepare_building_review import ORIGIN as SOURCE_ORIGIN, model_primitives
from research_quality_sources import save
from verify_track import scan


EXTRACTED = ROOT / "source/full_map_visualisation/extracted"
SHEETS = ("6-SE-20A", "6-SE-20B", "6-SE-20C", "6-SE-20D", "6-SE-25B", "7-SW-21A", "7-SW-21C")
GROUND = ROOT / "gis/landsd_surfaces_v04_2"
OUTPUT = ROOT / "gis/tsuen_wan_flyovers/tsuen_wan_rd_v04_2_candidate"
CARRIAGEWAYS = {
    "EASTBOUND": {
        "ways": [
            835309932, 1071279425, 1071279426, 1071279430, 1071279429, 494745687,
            1071279436, 1071279423, 1071279424, 857204681, 1071279402, 1071279403,
            1071279404, 1071279400, 1071279399, 443306811,
            834548730, 111821492, 1071279387,
        ],
        "approaches": (835309937, 158177766),
    },
    "WESTBOUND": {
        "ways": [
            852144983, 852144984, 158177767, 443306810, 852144992,
            852144991, 1267144171, 1267144170, 852144986, 852144990, 852144987,
            1267144172, 834548729, 1071279397, 492672437, 819343568, 819343572,
            1071279431, 1071279420, 1071279422, 1071279421, 111821498,
        ],
        "approaches": (492672183, 835309931),
    },
}


def named_approach(records, endpoint, way_id):
    endpoint = list(endpoint)
    matches = [row for row in records
               if row["osm_id"] == way_id and row["access_state"] == "public_candidate"
               and not row["grade_review_required"] and endpoint in (row["xy"][0], row["xy"][-1])]
    if len(matches) != 1:
        raise ValueError(f"Expected public approach way {way_id} at {endpoint}, got {len(matches)}")
    row = matches[0]
    vertices = row["xy"] if row["xy"][0] == endpoint else row["xy"][::-1]
    outside = np.asarray(vertices[1]) - endpoint
    return row["osm_id"], outside / np.linalg.norm(outside), row["width_m"]


def join_variable_chain(records, way_ids):
    by_way = Counter(row["osm_id"] for row in records)
    by_id = {row["osm_id"]: row for row in records}
    coords, seg_widths, seg_ends = [], [], []
    dist = 0.
    for idx, wid in enumerate(way_ids):
        if by_way[wid] != 1:
            raise ValueError(f"Expected unique way {wid}")
        row = by_id[wid]
        if row["access_state"] != "public_candidate":
            raise ValueError(f"Way {wid} is not a public road candidate")
        pts = [list(p) for p in row["xy"]]
        if idx == 0:
            coords.extend(pts)
        else:
            if coords[-1] != pts[0]:
                raise ValueError(f"Discontinuous Tsuen Wan Rd chain at way {wid}: {coords[-1]} vs {pts[0]}")
            coords.extend(pts[1:])
        seg_len = LineString(pts).length
        seg_widths.append(float(row["width_m"]))
        seg_ends.append((dist, dist + seg_len))
        dist += seg_len
    return LineString(coords), seg_widths, seg_ends


def smooth_widths(stations, seg_widths, seg_ends, blend_m=10.):
    # Piecewise constant per way, smoothly blended across width transitions.
    out = np.full(len(stations), seg_widths[0], dtype=float)
    for idx, ((s0, s1), w) in enumerate(zip(seg_ends, seg_widths)):
        mask = (stations >= s0) if idx == len(seg_ends) - 1 else ((stations >= s0) & (stations <= s1))
        out[mask] = w
    if len(stations) > 2:
        kernel_half = max(1, int(round(blend_m / 2. / max(np.median(np.diff(stations)), .5))))
        k = 2 * kernel_half + 1
        pad = np.pad(out, kernel_half, mode="edge")
        out = np.convolve(pad, np.ones(k) / k, mode="valid")
    return out


def collect_corridor_source(corridor_bbox):
    parts, used_files = [], []
    for sh in SHEETS:
        infra_dir = EXTRACTED / sh / "INFRASTRUCTURE"
        if not infra_dir.is_dir():
            raise FileNotFoundError(f"Missing extracted sheet {sh}: {infra_dir}")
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
        raise ValueError("No Tsuen Wan Rd infrastructure deck triangles found")
    return Elevations(np.concatenate(parts)), used_files


def reject_vertical_outliers(stations, values, max_jump_m=2.5, window_m=45.):
    """Drop isolated gantry/sign roof spikes that jump sharply off the smooth road deck."""
    clean = values.copy()
    valid_idx = np.flatnonzero(np.isfinite(clean))
    if len(valid_idx) < 5:
        return clean
    s_v = stations[valid_idx]
    z_v = clean[valid_idx]
    for i, idx in enumerate(valid_idx):
        near = np.abs(s_v - s_v[i]) <= window_m
        near[i] = False
        if near.sum() >= 3:
            med = float(np.median(z_v[near]))
            if abs(z_v[i] - med) > max_jump_m:
                clean[idx] = np.nan
    return clean


def deck_mesh(name, sections, heights, stations):
    xz = (sections - ORIGIN) * [1, -1]
    xyz = np.stack((xz[:, :, 0], heights, xz[:, :, 1]), axis=2)
    transverse = np.linalg.norm(sections - sections[:, :1], axis=2)
    uv = np.stack(np.broadcast_arrays(transverse, stations[:, None]), axis=2) / 3.
    vertices = np.concatenate((xyz, np.zeros_like(xyz), uv), axis=2).reshape(-1, 8)
    cols = sections.shape[1]
    rows = np.arange(len(stations) - 1)[:, None] * cols + np.arange(cols - 1)
    faces = rows[:, :, None, None] + np.array([[0, 1, cols + 1], [0, cols + 1, cols]])
    return triangle_mesh(f"1ROAD_TSUEN_WAN_{name}", vertices[faces.reshape(-1, 3)], "ASPHALT")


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
        raise ValueError(f"Tsuen Wan Rd {name} approach cap lacks full support: {cap_levels}")

    widths = smooth_widths(stations, seg_widths, seg_ends, blend_m=12.)
    u_cols = np.linspace(-.5, .5, columns)[None, :]
    offsets = widths[:, None] * u_cols
    mid_col = columns // 2
    sample_xy = centres + lateral * offsets[:, mid_col:mid_col + 1]
    native = reject_vertical_outliers(stations, source.highest(sample_xy))
    end_blend = 28.
    native[(stations < end_blend) | (stations > line.length - end_blend)] = np.nan
    native[[0, -1]] = cap_levels[:, mid_col]
    anchors = np.isfinite(native)
    if anchors.sum() < 20:
        raise ValueError(f"Tsuen Wan Rd {name} provides insufficient deck elevations ({anchors.sum()})")
    intervals = np.diff(stations[anchors])
    if intervals.max() > 80.:
        raise ValueError(f"Tsuen Wan Rd {name} interpolation gap too large: {intervals.max():.1f} m")
    heights = PchipInterpolator(stations[anchors], native[anchors])(stations)
    grade = np.abs(np.diff(heights) / np.diff(stations))
    if grade.max() > .18:
        raise ValueError(f"Tsuen Wan Rd {name} exceeds 18% grade at {stations[grade.argmax()]:.1f} m: {grade.max():.1%}")
    sections = centres[:, None, :] + lateral[:, None, :] * offsets[:, :, None]
    deck_y = np.broadcast_to(heights[:, None], sections.shape[:2]).copy()
    for cap, edge_y, row_idx, inward_m in zip(caps, cap_levels, (0, -1), (stations, line.length - stations)):
        weight = np.clip(1. - inward_m / 22., 0., 1.)
        weight = weight * weight * (3. - 2. * weight)
        sections += weight[:, None, None] * (cap - sections[row_idx])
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
        raise ValueError(f"Float32 Tsuen Wan Rd {name} collision error")
    lower_y = approach_roads.highest(checks.reshape(-1, 2)).reshape(checks.shape[:2])
    crossings = (stations >= 60.) & (stations <= line.length - 60.)
    sep = (expected - lower_y)[crossings]
    sep = sep[np.isfinite(sep)]
    out_widths = np.linalg.norm(sections[:, 0] - sections[:, -1], axis=1)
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
    roads_path = master / "regions/HK_E828_N822/roads_grid.json"
    records = json.loads(roads_path.read_text(encoding="utf-8"))["roads"]
    corridor_bbox = (828700., 824500., 830650., 826160.)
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
        raise ValueError(f"Tsuen Wan Rd carriageway collision overlaps by {overlap:.3f} m²")

    asphalt = output / "hk_asphalt.dds"
    asphalt.write_bytes(surface_texture_updates()[asphalt.name])
    model = output / "tsuen_wan_rd_flyover_road_candidate.kn5"
    export_arrays(model, meshes, [("ASPHALT", asphalt.name)], [(asphalt.name, asphalt)], [],
                  root_name="HK_TSUEN_WAN_RD_FLYOVER")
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
    save(output / "hk_full_manifest.json", {"track": "tsuen_wan_rd_flyover_road_candidate", "files": {
        p.name: digest(p) for p in output.iterdir() if p.is_file()}})
    print(json.dumps(reports, indent=2), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ground", type=Path, default=GROUND)
    parser.add_argument("--master", type=Path, default=MASTER)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent, prefix=".tsuen_wan_") as temporary:
        staged = Path(temporary) / "candidate"
        staged.mkdir()
        build(staged, args.ground, master=args.master)
        publish(staged, args.output)


if __name__ == "__main__":
    main()
