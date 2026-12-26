"""Export a survey-backed Princess Margaret Road Flyover twin-deck candidate."""
import argparse
import json
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from scipy.interpolate import PchipInterpolator
import shapely as geo
from shapely.geometry import LineString

from build_argyle_flyover import (Elevations, GROUND, MEDIAN_HALF_GAP_M, PARAPET_MARGIN_M,
                                  ground_elevations, infrastructure_tops, review_approach_joins,
                                  road_mesh)
from build_hong_kong_tracks import MASTER
from collect_build_data import ROOT, digest
from kn5_test_writer import export_arrays
from package_hong_kong_map import ORIGIN, publish, surface_texture_updates
from prepare_building_review import ORIGIN as SOURCE_ORIGIN, model_primitives
from research_quality_sources import save
from verify_track import scan


SOURCE_MODELS = ROOT / "source/full_map_visualisation/extracted/11-NW-20A/INFRASTRUCTURE"
OUTPUT = ROOT / "gis/kowloon_flyovers/pmr_road_candidate"
ARGYLE_CANDIDATE = ROOT / "gis/argyle_flyover/parapet_aligned_road_candidate"
# Ordered along actual Hong Kong left-hand one-way travel direction.
# PMR includes ~0.45 m concrete kerbs/median strips inside the outer parapets (prim 4).
PMR_PARAPET_MARGIN_M = .80
PMR_MEDIAN_HALF_GAP_M = .65
CARRIAGEWAYS = {
    "SOUTHBOUND": (66348976, 98532482, 98532459),
    "NORTHBOUND": (66348983, 98532474),
}


def load_pmr_carriageways(path):
    records = json.loads(path.read_text(encoding="utf-8"))["roads"]
    by_way = Counter(row["osm_id"] for row in records)
    by_id = {row["osm_id"]: row for row in records}
    for name, ways in CARRIAGEWAYS.items():
        if any(by_way[way] != 1 or by_id[way]["access_state"] != "public_candidate"
               or by_id[way]["tags"].get("bridge") != "yes" for way in ways):
            raise ValueError(f"{name} needs review against the current source roads")
        rows = [by_id[way] for way in ways]
        coordinates = list(rows[0]["xy"])
        for row in rows[1:]:
            if coordinates[-1] != row["xy"][0]:
                raise ValueError(f"{name} source ways have a gap or reversed order")
            coordinates.extend(row["xy"][1:])
        widths = {row["width_m"] for row in rows}
        if len(widths) != 1:
            raise ValueError(f"{name} needs variable lane widths")
        approaches = []
        for endpoint in (coordinates[0], coordinates[-1]):
            connections = [(row, row["xy"] if row["xy"][0] == endpoint else row["xy"][::-1])
                           for row in records
                           if row["access_state"] == "public_candidate" and not row["grade_review_required"]
                           and endpoint in (row["xy"][0], row["xy"][-1])]
            if len(connections) != 1:
                raise ValueError(f"{name} approach needs a junction review at {endpoint}")
            row, vertices = connections[0]
            outside = np.asarray(vertices[1]) - endpoint
            approaches.append((row["osm_id"], outside / np.linalg.norm(outside), row["width_m"]))
        yield name, LineString(coordinates), widths.pop(), approaches


def pmr_parapet_segments(path):
    """Extract vertical parapet walls from the PMR LandsD infrastructure model."""
    segments = []
    for primitive in model_primitives(path):
        image = primitive.get("image")
        if image is None or image.name != "I363752000807063A0_005.jpg":
            continue
        triangles = (primitive["vertices"] + SOURCE_ORIGIN)[primitive["faces"]]
        normals = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
        lengths = np.linalg.norm(normals, axis=1)
        vertical = (lengths > 1e-6) & (np.abs(normals[:, 2]) < .2 * lengths)
        for triangle in triangles[vertical]:
            xy = triangle[:, :2]
            lengths_2d = [np.linalg.norm(xy[(i + 1) % 3] - xy[i]) for i in range(3)]
            longest = int(np.argmax(lengths_2d))
            if lengths_2d[longest] > .05:
                segments.append(LineString([xy[longest], xy[(longest + 1) % 3]]))
    if not segments:
        raise ValueError("PMR bridge source provides no parapet wall segments")
    return segments, geo.STRtree(segments)


def pmr_parapet_bounds(stations, centres, lateral, parapets):
    segments, tree = parapets
    left_wall = np.full(len(stations), np.nan)
    right_wall = np.full(len(stations), np.nan)
    for i, (centre, side) in enumerate(zip(centres, lateral)):
        ray = LineString([centre - 22. * side, centre + 22. * side])
        hits = []
        for seg_id in tree.query(ray, predicate="intersects"):
            for point in geo.get_coordinates(segments[seg_id].intersection(ray)):
                hits.append(float(np.dot(point - centre, side)))
        if not hits:
            continue
        hits.sort()
        clusters = []
        for value in hits:
            if not clusters or value - clusters[-1][-1] > .35:
                clusters.append([value])
            else:
                clusters[-1].append(value)
        walls = [sum(cluster) / len(cluster) for cluster in clusters]
        if len(walls) == 2 and 14. <= walls[1] - walls[0] <= 19.:
            right_wall[i], left_wall[i] = walls[0], walls[1]
    if np.isfinite(left_wall).sum() < 2:
        raise ValueError("PMR parapet alignment found insufficient dual-wall cross sections")
    return right_wall, left_wall


def pmr_road_mesh(name, sections, heights, stations):
    from build_landsd_surfaces import triangle_mesh
    xz = (sections - ORIGIN) * [1, -1]
    xyz = np.stack((xz[:, :, 0], heights, xz[:, :, 1]), axis=2)
    transverse = np.linalg.norm(sections - sections[:, :1], axis=2)
    uv = np.stack(np.broadcast_arrays(transverse, stations[:, None]), axis=2) / 3.
    vertices = np.concatenate((xyz, np.zeros_like(xyz), uv), axis=2).reshape(-1, 8)
    cols = sections.shape[1]
    rows = np.arange(len(stations) - 1)[:, None] * cols + np.arange(cols - 1)
    faces = rows[:, :, None, None] + np.array([[0, 1, cols + 1], [0, cols + 1, cols]])
    return triangle_mesh("1ROAD_" + name, vertices[faces.reshape(-1, 3)], "ASPHALT")


def pmr_sections(line, opposite, width, approaches, source, ground, parapets, columns=7):
    nodes = np.asarray(line.coords)
    chainages = np.r_[0., np.cumsum(np.linalg.norm(np.diff(nodes, axis=0), axis=1))]
    stations = np.unique(np.r_[chainages, np.linspace(0., line.length, int(np.ceil(line.length)) + 1)])
    stations = stations[np.r_[True, np.diff(stations) > 1e-5]]
    centres = geo.get_coordinates(geo.line_interpolate_point(line, stations))
    ahead = geo.get_coordinates(geo.line_interpolate_point(line, np.minimum(line.length, stations + .25)))
    behind = geo.get_coordinates(geo.line_interpolate_point(line, np.maximum(0., stations - .25)))
    tangent = ahead - behind
    lateral = tangent[:, [1, 0]] * [-1., 1.] / np.linalg.norm(tangent, axis=1)[:, None]
    caps, cap_levels = [], []
    for endpoint, sign, (_, outward, approach_width) in zip(centres[[0, -1]], (-1., 1.), approaches):
        side = sign * outward[[1, 0]] * [-1., 1.]
        opp_pt = np.asarray(geo.get_coordinates(geo.shortest_line(geo.Point(endpoint), opposite))[1])
        opp_signed = float(np.dot(opp_pt - endpoint, side))
        lo_lim, hi_lim = -approach_width / 2., approach_width / 2.
        if opp_signed < 0.:
            lo_lim = max(lo_lim, opp_signed / 2. + .12)
        else:
            hi_lim = min(hi_lim, opp_signed / 2. - .12)
        offsets = np.linspace(lo_lim, hi_lim, columns)
        caps.append(endpoint + offsets[:, None] * side)
        inside = endpoint + (offsets * .99)[:, None] * side
        cap_levels.append(ground.highest(inside + .05 * outward))
    cap_levels = np.asarray(cap_levels)
    if not np.isfinite(cap_levels).all():
        raise ValueError("A PMR approach lacks full-width support on the existing road")
    wall_right, wall_left = pmr_parapet_bounds(stations, centres, lateral, parapets)
    valid = np.isfinite(wall_left)
    mid = (wall_right[valid] + wall_left[valid]) / 2.
    inner_edge = mid + PMR_MEDIAN_HALF_GAP_M
    outer_edge = wall_left[valid] - PMR_PARAPET_MARGIN_M
    first_valid, last_valid = stations[valid][0], stations[valid][-1]
    left_bound = np.interp(stations, stations[valid], inner_edge)
    right_bound = np.interp(stations, stations[valid], outer_edge)
    blend = np.ones(len(stations))
    for gap, dist in ((first_valid, first_valid - stations), (line.length - last_valid, stations - last_valid)):
        if gap > 1.:
            outside = dist > 0.
            t = np.clip(1. - dist[outside] / gap, 0., 1.)
            blend[outside] = t * t * (3. - 2. * t)
    nearest = geo.get_coordinates(geo.shortest_line(geo.points(centres), opposite)).reshape(-1, 2, 2)[:, 1]
    lateral_spacing = np.sum((nearest - centres) * lateral, axis=1)
    inside = np.minimum(width / 2., np.abs(lateral_spacing) / 2. - .1)
    default_left = np.where(lateral_spacing < 0, -inside, -width / 2.)
    default_right = np.where(lateral_spacing > 0, inside, width / 2.)
    left = default_left + (left_bound - default_left) * blend
    right = default_right + (right_bound - default_right) * blend
    # Keep inner edge clear of the opposing carriageway throughout approach cap blends.
    min_inner = -np.abs(lateral_spacing) / 2. + .1
    left = np.where(lateral_spacing < 0, np.maximum(left, min_inner), left)
    right = np.where(lateral_spacing > 0, np.minimum(right, -min_inner), right)
    mid_col = columns // 2
    offsets = left[:, None] + (right - left)[:, None] * np.linspace(0., 1., columns)[None, :]
    sample_xy = centres + lateral * offsets[:, mid_col:mid_col + 1]
    native = source.highest(sample_xy)
    # Suppress approach ramp noise so transitions smoothly meet the ground caps.
    native[(stations < 20.) | (stations > line.length - 20.)] = np.nan
    native[[0, -1]] = cap_levels[:, mid_col]
    anchors = np.isfinite(native)
    if anchors.sum() < 4:
        raise ValueError("PMR bridge source provides insufficient pavement elevations")
    intervals = np.diff(stations[anchors])
    if intervals.max() > 45.:
        raise ValueError(f"PMR bridge elevations need {intervals.max():.1f} m of interpolation")
    heights = PchipInterpolator(stations[anchors], native[anchors])(stations)
    grade = np.abs(np.diff(heights) / np.diff(stations))
    if grade.max() > .18:
        raise ValueError(f"PMR bridge exceeds 18% grade at {stations[grade.argmax()]:.1f} m: {grade.max():.1%}")
    sections = centres[:, None, :] + lateral[:, None, :] * offsets[:, :, None]
    deck_y = np.broadcast_to(heights[:, None], sections.shape[:2]).copy()
    for cap, edge_y, row_index, inward_m in zip(caps, cap_levels, (0, -1), (stations, line.length - stations)):
        weight = np.clip(1. - inward_m / 16., 0., 1.)
        weight = weight * weight * (3. - 2. * weight)
        sections += weight[:, None, None] * (cap - sections[row_index])
        deck_y += weight[:, None] * (edge_y - edge_y[mid_col])
    return stations, sections, deck_y, int(valid.sum()), int(anchors.sum()), float(intervals.max()), float(grade.max())


def build(output, ground_folder, argyle_folder=ARGYLE_CANDIDATE, master=MASTER):
    source_path, = SOURCE_MODELS.rglob("I363752000807063A0.gltf")
    roads_path = master / "regions/HK_E834_N816/roads_grid.json"
    ways = list(load_pmr_carriageways(roads_path))
    # Restrict elevation sampling to the PMR deck mesh primitive (excludes lampposts/piers).
    deck_parts = []
    for primitive in model_primitives(source_path):
        image = primitive.get("image")
        if image is None or image.name != "I363752000807063A0_003.jpg":
            continue
        tris = (primitive["vertices"] + SOURCE_ORIGIN)[primitive["faces"]]
        normals = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
        upward = normals[:, 2] > .95 * np.linalg.norm(normals, axis=1)
        game = tris[upward][:, :, [0, 2, 1]]
        game[:, :, [0, 2]] = (game[:, :, [0, 2]] - ORIGIN) * [1, -1]
        deck_parts.append(game)
    reference = Elevations(np.concatenate(deck_parts))
    parapets = pmr_parapet_segments(source_path)
    approach_roads, _ = ground_elevations(ground_folder)
    argyle_deck = None
    if argyle_folder and (argyle_folder / "review.json").is_file():
        from clear_argyle_deck import load_deck
        argyle_deck = load_deck(argyle_folder)
    meshes, reports, footprints, probe_data = [], [], [], {}
    for (name, line, width, approaches), (_, opposite, _, _) in zip(ways, reversed(ways)):
        stations, sections, deck_y, wall_n, elev_n, gap, grade = pmr_sections(
            line, opposite, width, approaches, reference, approach_roads, parapets)
        mesh = pmr_road_mesh("PMR_" + name, sections, deck_y, stations)
        meshes.append(mesh)
        deck_triangles = mesh[1][mesh[2], :3]
        footprints.append(geo.union_all(geo.polygons(deck_triangles[:, :, [0, 2]])))
        collision = Elevations(deck_triangles)
        joins = review_approach_joins(sections[:, [0, 3, 6]], approaches, collision, approach_roads)
        # Probe inner 5 transverse columns (covering two-thirds of full deck width directly on vertices).
        checks = sections[:, 1:6]
        actual = collision.highest(checks.reshape(-1, 2)).reshape(checks.shape[:2])
        expected = deck_y[:, 1:6]
        errors = np.abs(actual[1:-1] - expected[1:-1])
        if not np.isfinite(errors).all() or errors.max() > .02:
            bad = int((~np.isfinite(errors)).sum())
            mx = float(np.nanmax(errors)) if np.isfinite(errors).any() else float("nan")
            raise ValueError(f"Float32 PMR {name} has missing or inconsistent collision (nan={bad}, max={mx:.4f}m)")
        lower_y = approach_roads.highest(checks.reshape(-1, 2)).reshape(checks.shape[:2])
        crossings = (stations >= 30.) & (stations <= line.length - 30.)
        sep = (expected - lower_y)[crossings]
        sep = sep[np.isfinite(sep)]
        argyle_headroom = None
        if argyle_deck is not None:
            pts_xz = (checks.reshape(-1, 2) - ORIGIN) * [1, -1]
            ids = argyle_deck.tree.query(geo.points(pts_xz), predicate="intersects")
            if len(ids[0]):
                deltas = argyle_deck.elevations(ids[1], pts_xz[ids[0]]) - expected.ravel()[ids[0]]
                argyle_headroom = round(float(deltas.min()), 3)
        probe_data[f"{name.lower()}_xy_epsg2326"] = checks
        probe_data[f"{name.lower()}_road_y_m"] = expected
        widths = np.linalg.norm(sections[:, 0] - sections[:, -1], axis=1)
        reports.append({
            "carriageway": name, "ways": CARRIAGEWAYS[name], "length_m": round(line.length, 2),
            "candidate_width_m": np.round([widths.min(), widths.max()], 2).tolist(),
            "parapet_samples": wall_n, "elevation_anchors": elev_n,
            "longest_interpolated_gap_m": round(gap, 2), "maximum_grade": round(grade, 4),
            "collision_probes": errors.size,
            "minimum_road_to_deck_separation_m": round(float(sep.min()), 3) if len(sep) else None,
            "minimum_headroom_under_argyle_m": argyle_headroom,
            "approach_joins": joins,
        })
    overlap_geom = footprints[0].intersection(footprints[1])
    overlap = overlap_geom.area
    if overlap > .001:
        raise ValueError(f"PMR carriageway collision overlaps by {overlap:.3f} m² at {overlap_geom.bounds}")
    asphalt = output / "hk_asphalt.dds"
    asphalt.write_bytes(surface_texture_updates()[asphalt.name])
    model = output / "pmr_flyover_road_candidate.kn5"
    export_arrays(model, meshes, [("ASPHALT", asphalt.name)], [(asphalt.name, asphalt)], [],
                  root_name="HK_PMR_FLYOVER")
    checks = scan(model, require_spawns=False)
    if not checks["passed"]:
        raise ValueError(checks["errors"])
    np.savez_compressed(output / "clearance_probes.npz", **probe_data)
    save(output / "review.json", {
        "model": model.name, "sha256": digest(model),
        "origin_epsg2326": ORIGIN.tolist(), "landsd_infrastructure_model": source_path.name,
        "carriageway_overlap_m2": overlap,
        "source_mesh_sha256": digest(source_path), "roads_grid_sha256": digest(roads_path),
        "carriageways": reports,
    })
    save(output / "hk_full_manifest.json", {"track": "pmr_flyover_road_candidate", "files": {
        p.name: digest(p) for p in output.iterdir() if p.is_file()}})
    print(json.dumps(reports, indent=2), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ground", type=Path, default=GROUND)
    parser.add_argument("--argyle", type=Path, default=ARGYLE_CANDIDATE)
    parser.add_argument("--master", type=Path, default=MASTER)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent, prefix=".pmr_") as temporary:
        staged = Path(temporary) / "candidate"
        staged.mkdir()
        build(staged, args.ground, args.argyle, master=args.master)
        publish(staged, args.output)


if __name__ == "__main__":
    main()
