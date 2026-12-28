"""Export a survey-backed Tsing Tsuen Road (Tsing Yi North Bridge) candidate."""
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
    join_variable_chain,
    named_approach,
    reject_vertical_outliers,
    smooth_widths,
)
from collect_build_data import ROOT, digest
from kn5_test_writer import export_arrays
from package_hong_kong_map import ORIGIN, publish, surface_texture_updates
from prepare_building_review import ORIGIN as SOURCE_ORIGIN, model_primitives
from research_quality_sources import save
from verify_track import scan


EXTRACTED = ROOT / "source/full_map_visualisation/extracted"
SHEETS = ("6-SE-24B", "6-SE-24D", "6-SE-25A", "6-SE-25B", "6-SE-25C", "6-SE-25D")
GROUND = ROOT / "gis/landsd_surfaces_v04_4"
OUTPUT = ROOT / "gis/tsuen_wan_flyovers/tsing_tsuen_v04_4_candidate"
CARRIAGEWAYS = {
    "EASTBOUND": {
        "ways": [
            834554053,
            157812075, 962408440, 962408439, 834554051, 962408437,
            962408435, 962408436, 390471085, 939283544, 114437294,
        ],
        "approaches": (1184210888, 834548712),
    },
    "WESTBOUND": {
        "ways": [
            834548715, 939283543, 114437390, 962408388, 387173921,
            962408387, 962408444, 962408442, 390471052, 834554052,
            157812076,
        ],
        "approaches": (390471076, 834554054),
    },
}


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
        raise ValueError("No Tsing Tsuen Rd infrastructure deck triangles found")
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
    return triangle_mesh(f"1ROAD_TSING_TSUEN_{name}", vertices[faces.reshape(-1, 3)], "ASPHALT")


def sample_deck_layers(source, sample_xy, min_sep_m=0.4):
    """Return deduplicated upward layer elevations (m) at each EPSG:2326 point."""
    gxz = (sample_xy - ORIGIN) * [1., -1.]
    out = []
    for p in gxz:
        pt = geo.Point(p)
        zs = []
        for idx in source.tree.query(pt, predicate="intersects"):
            t = source.triangles[idx]
            a = t[0, [0, 2]]
            edges = np.stack((t[1, [0, 2]] - a, t[2, [0, 2]] - a), axis=1)
            if abs(np.linalg.det(edges)) < 1e-8:
                continue
            w = np.linalg.solve(edges, p - a)
            zs.append(float(t[0, 1] + w[0] * (t[1, 1] - t[0, 1]) + w[1] * (t[2, 1] - t[0, 1])))
        zs.sort()
        uniq = []
        for z in zs:
            if not uniq or z - uniq[-1] > min_sep_m:
                uniq.append(z)
        out.append(uniq)
    return out


def track_continuous_deck(source, stations, sample_xy, max_jump_m=1.5):
    """Pick the continuous drivable deck layer seeded from the un-enclosed mid-span."""
    layers = sample_deck_layers(source, sample_xy)
    n = len(stations)
    out = np.full(n, np.nan, dtype=float)
    # Find a single-layer anchor near the middle of the bridge (open Rambler Channel span).
    mid = n // 2
    seed = None
    for offset in range(n):
        for idx in (mid + offset, mid - offset):
            if 0 <= idx < n and len(layers[idx]) == 1:
                seed = idx
                break
        if seed is not None:
            break
    if seed is None:
        raise ValueError("Tsing Tsuen Rd lacks a single-layer open-span seed")
    out[seed] = layers[seed][0]
    for direction in (1, -1):
        prev_z = out[seed]
        prev_s = stations[seed]
        idx = seed + direction
        while 0 <= idx < n:
            if layers[idx]:
                cand = min(layers[idx], key=lambda z: abs(z - prev_z))
                allowed = max(max_jump_m, abs(stations[idx] - prev_s) * 0.16)
                if abs(cand - prev_z) <= allowed:
                    out[idx] = cand
                    prev_z = cand
                    prev_s = stations[idx]
            idx += direction
    return out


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
        raise ValueError(f"Tsing Tsuen {name} approach cap lacks full support: {cap_levels}")

    widths = smooth_widths(stations, seg_widths, seg_ends, blend_m=12.)
    u_cols = np.linspace(-.5, .5, columns)[None, :]
    offsets = widths[:, None] * u_cols
    mid_col = columns // 2
    sample_xy = centres + lateral * offsets[:, mid_col:mid_col + 1]
    native = reject_vertical_outliers(stations, track_continuous_deck(source, stations, sample_xy))
    native = reject_vertical_outliers(stations, native, max_jump_m=0.22, window_m=15.)
    end_blend = 24.
    native[(stations < end_blend) | (stations > line.length - end_blend)] = np.nan
    native[[0, -1]] = cap_levels[:, mid_col]
    anchors = np.isfinite(native)
    if anchors.sum() < 20:
        raise ValueError(f"Tsing Tsuen {name} provides insufficient deck elevations ({anchors.sum()})")
    intervals = np.diff(stations[anchors])
    if intervals.max() > 80.:
        raise ValueError(f"Tsing Tsuen {name} interpolation gap too large: {intervals.max():.1f} m")
    heights = PchipInterpolator(stations[anchors], native[anchors])(stations)
    grade = np.abs(np.diff(heights) / np.diff(stations))
    if grade.max() > .18:
        raise ValueError(f"Tsing Tsuen {name} exceeds 18% grade at {stations[grade.argmax()]:.1f} m: {grade.max():.1%}")
    sections = centres[:, None, :] + lateral[:, None, :] * offsets[:, :, None]
    deck_y = np.broadcast_to(heights[:, None], sections.shape[:2]).copy()
    for cap, edge_y, row_idx, inward_m in zip(caps, cap_levels, (0, -1), (stations, line.length - stations)):
        weight = np.clip(1. - inward_m / 20., 0., 1.)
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
        raise ValueError(f"Float32 Tsing Tsuen {name} collision error")
    lower_y = approach_roads.highest(checks.reshape(-1, 2)).reshape(checks.shape[:2])
    crossings = (stations >= 50.) & (stations <= line.length - 50.)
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
    corridor_bbox = (828340., 824420., 829790., 824660.)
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
        raise ValueError(f"Tsing Tsuen carriageway collision overlaps by {overlap:.3f} m²")

    asphalt = output / "hk_asphalt.dds"
    asphalt.write_bytes(surface_texture_updates()[asphalt.name])
    model = output / "tsing_tsuen_flyover_road_candidate.kn5"
    export_arrays(model, meshes, [("ASPHALT", asphalt.name)], [(asphalt.name, asphalt)], [],
                  root_name="HK_TSING_TSUEN_FLYOVER")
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
    save(output / "hk_full_manifest.json", {"track": "tsing_tsuen_flyover_road_candidate", "files": {
        p.name: digest(p) for p in output.iterdir() if p.is_file()}})
    print(json.dumps(reports, indent=2), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ground", type=Path, default=GROUND)
    parser.add_argument("--master", type=Path, default=MASTER)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent, prefix=".tsing_tsuen_") as temporary:
        staged = Path(temporary) / "candidate"
        staged.mkdir()
        build(staged, args.ground, master=args.master)
        publish(staged, args.output)


if __name__ == "__main__":
    main()
