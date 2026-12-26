"""Export a survey-backed East Kowloon Corridor flyover candidate (11-NW-20D)."""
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


SOURCE_MODELS = ROOT / "source/full_map_visualisation/extracted/11-NW-20D/INFRASTRUCTURE"
SOURCE_GLTF = "I371061903207063A0.gltf"
GROUND = ROOT / "gis/landsd_surfaces_v04"
OUTPUT = ROOT / "gis/kowloon_flyovers/ekc_v04_candidate"
CARRIAGEWAYS = {
    "SOUTHBOUND": {"ways": [851545148, 45241819, 225231463], "approaches": (799541481, 37664018)},
    "NORTHBOUND": {"ways": [45241820, 225231464], "approaches": (249216252, 41954560)},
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


def join_chain(records, way_ids):
    by_way = Counter(row["osm_id"] for row in records)
    by_id = {row["osm_id"]: row for row in records}
    coords = []
    width = None
    for idx, wid in enumerate(way_ids):
        if by_way[wid] != 1:
            raise ValueError(f"Expected unique way {wid}")
        row = by_id[wid]
        if row["access_state"] != "public_candidate" or row["tags"].get("bridge") != "yes":
            raise ValueError(f"Way {wid} is not a public bridge candidate")
        pts = [list(p) for p in row["xy"]]
        if idx == 0:
            coords.extend(pts)
            width = row["width_m"]
        else:
            if coords[-1] != pts[0]:
                raise ValueError(f"Discontinuous EKC chain at way {wid}: {coords[-1]} vs {pts[0]}")
            coords.extend(pts[1:])
            if abs(row["width_m"] - width) > .1:
                raise ValueError(f"Inconsistent EKC width on way {wid}: {row['width_m']} vs {width}")
    return LineString(coords), width


DECK_IMAGES = frozenset((
    "I371061903207063A0_002.jpg",
    "I371061903207063A0_003.jpg",
    "I371061903207063A0_004.jpg",
    "I371061903207063A0_005.jpg",
))


def deck_elevations_source(path):
    parts = []
    for primitive in model_primitives(path):
        image = primitive.get("image")
        if image is None or image.name not in DECK_IMAGES:
            continue
        tris = (primitive["vertices"] + SOURCE_ORIGIN)[primitive["faces"]]
        normals = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
        upward = normals[:, 2] > .90 * np.maximum(np.linalg.norm(normals, axis=1), 1e-12)
        if not upward.any():
            continue
        game = tris[upward][:, :, [0, 2, 1]]
        game[:, :, [0, 2]] = (game[:, :, [0, 2]] - ORIGIN) * [1, -1]
        parts.append(game)
    return Elevations(np.concatenate(parts))


def deck_mesh(name, sections, heights, stations):
    xz = (sections - ORIGIN) * [1, -1]
    xyz = np.stack((xz[:, :, 0], heights, xz[:, :, 1]), axis=2)
    transverse = np.linalg.norm(sections - sections[:, :1], axis=2)
    uv = np.stack(np.broadcast_arrays(transverse, stations[:, None]), axis=2) / 3.
    vertices = np.concatenate((xyz, np.zeros_like(xyz), uv), axis=2).reshape(-1, 8)
    cols = sections.shape[1]
    rows = np.arange(len(stations) - 1)[:, None] * cols + np.arange(cols - 1)
    faces = rows[:, :, None, None] + np.array([[0, 1, cols + 1], [0, cols + 1, cols]])
    return triangle_mesh(f"1ROAD_EKC_{name}", vertices[faces.reshape(-1, 3)], "ASPHALT")


def build_deck(name, cfg, records, source, approach_roads, columns=7, step_m=2.):
    line, width = join_chain(records, cfg["ways"])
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
        raise ValueError(f"EKC {name} approach cap lacks full support: {cap_levels}")

    offsets = np.linspace(-width / 2., width / 2., columns)[None, :]
    mid_col = columns // 2
    sample_xy = centres + lateral * offsets[:, mid_col:mid_col + 1]
    native = source.highest(sample_xy)
    end_blend = 24.
    native[(stations < end_blend) | (stations > line.length - end_blend)] = np.nan
    native[[0, -1]] = cap_levels[:, mid_col]
    anchors = np.isfinite(native)
    if anchors.sum() < 10:
        raise ValueError(f"EKC {name} provides insufficient deck elevations ({anchors.sum()})")
    intervals = np.diff(stations[anchors])
    if intervals.max() > 60.:
        raise ValueError(f"EKC {name} interpolation gap too large: {intervals.max():.1f} m")
    heights = PchipInterpolator(stations[anchors], native[anchors])(stations)
    grade = np.abs(np.diff(heights) / np.diff(stations))
    if grade.max() > .18:
        raise ValueError(f"EKC {name} exceeds 18% grade at {stations[grade.argmax()]:.1f} m: {grade.max():.1%}")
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
        raise ValueError(f"Float32 EKC {name} collision error")
    lower_y = approach_roads.highest(checks.reshape(-1, 2)).reshape(checks.shape[:2])
    crossings = (stations >= 50.) & (stations <= line.length - 50.)
    sep = (expected - lower_y)[crossings]
    sep = sep[np.isfinite(sep)]
    widths = np.linalg.norm(sections[:, 0] - sections[:, -1], axis=1)
    report = {
        "carriageway": name, "ways": cfg["ways"], "length_m": round(line.length, 2),
        "candidate_width_m": np.round([widths.min(), widths.max()], 2).tolist(),
        "elevation_anchors": int(anchors.sum()),
        "longest_interpolated_gap_m": round(float(intervals.max()), 2),
        "maximum_grade": round(float(grade.max()), 4),
        "collision_probes": errors.size,
        "minimum_road_to_deck_separation_m": round(float(sep.min()), 3) if len(sep) else None,
        "approach_joins": joins,
    }
    return mesh, footprint, checks, expected, report


def build(output, ground_folder, master=MASTER):
    source_path, = SOURCE_MODELS.rglob(SOURCE_GLTF)
    roads_path = master / "regions/HK_E834_N816/roads_grid.json"
    records = json.loads(roads_path.read_text(encoding="utf-8"))["roads"]
    source = deck_elevations_source(source_path)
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
        raise ValueError(f"EKC carriageway collision overlaps by {overlap:.3f} m²")

    asphalt = output / "hk_asphalt.dds"
    asphalt.write_bytes(surface_texture_updates()[asphalt.name])
    model = output / "ekc_flyover_road_candidate.kn5"
    export_arrays(model, meshes, [("ASPHALT", asphalt.name)], [(asphalt.name, asphalt)], [],
                  root_name="HK_EKC_FLYOVER")
    checks_scan = scan(model, require_spawns=False)
    if not checks_scan["passed"]:
        raise ValueError(checks_scan["errors"])
    np.savez_compressed(output / "clearance_probes.npz", **probe_data)
    save(output / "review.json", {
        "model": model.name, "sha256": digest(model),
        "origin_epsg2326": ORIGIN.tolist(), "landsd_infrastructure_model": source_path.name,
        "carriageway_overlap_m2": round(float(overlap), 6),
        "source_mesh_sha256": digest(source_path), "roads_grid_sha256": digest(roads_path),
        "carriageways": reports,
    })
    save(output / "hk_full_manifest.json", {"track": "ekc_flyover_road_candidate", "files": {
        p.name: digest(p) for p in output.iterdir() if p.is_file()}})
    print(json.dumps(reports, indent=2), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ground", type=Path, default=GROUND)
    parser.add_argument("--master", type=Path, default=MASTER)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent, prefix=".ekc_") as temporary:
        staged = Path(temporary) / "candidate"
        staged.mkdir()
        build(staged, args.ground, master=args.master)
        publish(staged, args.output)


if __name__ == "__main__":
    main()
