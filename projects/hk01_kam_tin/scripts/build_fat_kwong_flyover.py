"""Export a survey-backed Fat Kwong Street Flyover candidate (11-NW-25B, Hung Hom)."""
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


SOURCE_MODELS = ROOT / "source/full_map_visualisation/extracted/11-NW-25B/INFRASTRUCTURE"
SOURCE_GLTF = "I371171887007063A0.gltf"
GROUND = ROOT / "gis/landsd_surfaces_v04"
OUTPUT = ROOT / "gis/kowloon_flyovers/fat_kwong_v04_candidate"
CARRIAGEWAYS = {
    "WESTBOUND": [1518755736],
    "EASTBOUND": [1518755737],
}


def single_approach(records, endpoint):
    endpoint = list(endpoint)
    connections = [(row, row["xy"] if row["xy"][0] == endpoint else row["xy"][::-1])
                   for row in records
                   if row["access_state"] == "public_candidate" and not row["grade_review_required"]
                   and endpoint in (row["xy"][0], row["xy"][-1])]
    if len(connections) != 1:
        raise ValueError(f"Approach needs review at {endpoint}: {[c[0]['osm_id'] for c in connections]}")
    row, vertices = connections[0]
    outside = np.asarray(vertices[1]) - endpoint
    return row["osm_id"], outside / np.linalg.norm(outside), row["width_m"]


def deck_elevations_source(path):
    parts = []
    for primitive in model_primitives(path):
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
    return triangle_mesh(f"1ROAD_FAT_KWONG_{name}", vertices[faces.reshape(-1, 3)], "ASPHALT")


def build_deck(name, way_id, records, source, approach_roads, columns=7, step_m=2.):
    by_way = Counter(row["osm_id"] for row in records)
    if by_way[way_id] != 1:
        raise ValueError(f"Expected unique way {way_id}")
    row = next(r for r in records if r["osm_id"] == way_id)
    if row["access_state"] != "public_candidate" or row["tags"].get("bridge") not in ("yes", "viaduct"):
        raise ValueError(f"Way {way_id} is not a public bridge candidate")
    line = LineString(row["xy"])
    width = row["width_m"]
    approaches = [single_approach(records, line.coords[0]), single_approach(records, line.coords[-1])]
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
        raise ValueError(f"Fat Kwong {name} approach cap lacks full support: {cap_levels}")

    offsets = np.linspace(-width / 2., width / 2., columns)[None, :]
    mid_col = columns // 2
    sample_xy = centres + lateral * offsets[:, mid_col:mid_col + 1]
    native = source.highest(sample_xy)
    end_blend = 24.
    native[(stations < end_blend) | (stations > line.length - end_blend)] = np.nan
    native[[0, -1]] = cap_levels[:, mid_col]
    anchors = np.isfinite(native)
    if anchors.sum() < 6:
        raise ValueError(f"Fat Kwong {name} provides insufficient deck elevations ({anchors.sum()})")
    intervals = np.diff(stations[anchors])
    if intervals.max() > 45.:
        raise ValueError(f"Fat Kwong {name} interpolation gap too large: {intervals.max():.1f} m")
    heights = PchipInterpolator(stations[anchors], native[anchors])(stations)
    grade = np.abs(np.diff(heights) / np.diff(stations))
    if grade.max() > .18:
        raise ValueError(f"Fat Kwong {name} exceeds 18% grade at {stations[grade.argmax()]:.1f} m: {grade.max():.1%}")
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
        raise ValueError(f"Float32 Fat Kwong {name} collision error")
    lower_y = approach_roads.highest(checks.reshape(-1, 2)).reshape(checks.shape[:2])
    crossings = (stations >= 40.) & (stations <= line.length - 40.)
    sep = (expected - lower_y)[crossings]
    sep = sep[np.isfinite(sep)]
    widths = np.linalg.norm(sections[:, 0] - sections[:, -1], axis=1)
    report = {
        "carriageway": name, "ways": [way_id], "length_m": round(line.length, 2),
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
    for name, ways in CARRIAGEWAYS.items():
        mesh, fp, checks, expected, report = build_deck(name, ways[0], records, source, approach_roads)
        meshes.append(mesh)
        footprints.append((name, fp))
        reports.append(report)
        probe_data[f"{name.lower()}_xy_epsg2326"] = checks
        probe_data[f"{name.lower()}_road_y_m"] = expected

    overlap = footprints[0][1].intersection(footprints[1][1]).area
    if overlap > .001:
        raise ValueError(f"Fat Kwong carriageway collision overlaps by {overlap:.3f} m²")

    asphalt = output / "hk_asphalt.dds"
    asphalt.write_bytes(surface_texture_updates()[asphalt.name])
    model = output / "fat_kwong_flyover_road_candidate.kn5"
    export_arrays(model, meshes, [("ASPHALT", asphalt.name)], [(asphalt.name, asphalt)], [],
                  root_name="HK_FAT_KWONG_FLYOVER")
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
    save(output / "hk_full_manifest.json", {"track": "fat_kwong_flyover_road_candidate", "files": {
        p.name: digest(p) for p in output.iterdir() if p.is_file()}})
    print(json.dumps(reports, indent=2), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ground", type=Path, default=GROUND)
    parser.add_argument("--master", type=Path, default=MASTER)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent, prefix=".fat_kwong_") as temporary:
        staged = Path(temporary) / "candidate"
        staged.mkdir()
        build(staged, args.ground, master=args.master)
        publish(staged, args.output)


if __name__ == "__main__":
    main()
