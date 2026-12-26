"""Export an Argyle Street Flyover road candidate for terrain and join review."""
import argparse
import json
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from scipy.interpolate import PchipInterpolator
import shapely as geo
from shapely.geometry import LineString, Point, Polygon, box, shape

from build_hong_kong_tracks import MASTER
from build_landsd_surfaces import triangle_mesh
from collect_build_data import ROOT, Collector, digest
from kn5_test_writer import export_arrays
from package_hong_kong_map import ORIGIN, Kn5, publish, surface_texture_updates
from prepare_building_review import ORIGIN as SOURCE_ORIGIN, model_primitives
from prepare_collected_data import clip_ib1000, unpack
from research_quality_sources import save
from verify_track import scan, support


SOURCE_MODELS = ROOT / "source/full_map_visualisation/extracted/11-NW-20A/INFRASTRUCTURE"
SPOT_HEIGHTS = ROOT / "gis/argyle_flyover/iB1000_SpotHeight_argyle_flyover_grid.json"
TRANSPORT_LINES = SPOT_HEIGHTS.with_name("iB1000_CartoTransLine_argyle_flyover_grid.json")
GROUND = ROOT / "gis/landsd_surfaces"
OUTPUT = ROOT / "gis/argyle_flyover/road_candidate"
SURVEY_BOUNDS = (836110., 820130., 836680., 820460.)
CARRIAGEWAYS = {
    "WESTBOUND": (99696743, 132105697, 132105698),
    "EASTBOUND": (99696737, 132105696, 132105695),
}
EAST_OUTER_MARGIN_IDS = {"1910275532", "1100906024", "1100906408", "1100906412", "1100918721"}


def fetch_survey(output):
    raw = ROOT / "source/argyle_flyover"
    index = ROOT / "source/hong_kong_master/index/ib1000_features.json"
    tiles = json.loads(index.read_text(encoding="utf-8"))["features"]
    extent = box(*SURVEY_BOUNDS)
    collector = Collector(raw, total_mib=256, file_mib=128, whole_file_range=True)
    archives, folders = [], []
    for tile in tiles:
        if not Polygon(tile["geometry"]["rings"][0]).intersection(extent).area:
            continue
        attrs = tile["attributes"]
        name = f"ib1000_{attrs['SHEETNO']}.zip"
        path = raw / "archives" / name
        record = collector.fetch((name, "ib1000", attrs["GML"], path, []))
        if record["status"] != "PASS":
            raise ValueError(f"iB1000 source sheet unavailable: {name}")
        archives.append(record)
        folders.append(unpack(Path(record["local_path"]), raw / "extracted" / path.stem, record["sha256"]))
    if not folders:
        raise ValueError("The iB1000 index does not cover Argyle Street Flyover")
    output.mkdir(parents=True, exist_ok=True)
    clip_ib1000(raw, folders, SURVEY_BOUNDS, output, "argyle_flyover")
    save(raw / "local_manifest.json", {"bounds_epsg2326": SURVEY_BOUNDS, "files": archives})


def load_carriageways(path):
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
                raise ValueError(f"{name} source ways have a gap")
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


class Elevations:
    def __init__(self, triangles):
        self.triangles = triangles
        self.tree = geo.STRtree(geo.polygons(triangles[:, :, [0, 2]]))

    def highest(self, xy):
        heights = []
        for x, z in (xy - ORIGIN) * [1, -1]:
            ids = self.tree.query(Point(x, z).buffer(.001))
            hit = support([x, 1000., z], self.triangles[ids])
            heights.append(np.nan if hit is None else hit["surface_y_m"])
        return np.asarray(heights)


PARAPET_MARGIN_M = .08
MEDIAN_HALF_GAP_M = .05


def parapet_segments(path):
    """Extract vertical inner parapet wall segments from the LandsD bridge model."""
    segments = []
    for primitive in model_primitives(path):
        image = primitive.get("image")
        if image is None or image.name != "I361262015407063A0_004.png":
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
        raise ValueError("Bridge source provides no parapet wall segments")
    return segments, geo.STRtree(segments)


def parapet_bounds(stations, centres, lateral, parapets):
    """Return left/right inner parapet offsets along stations where both walls exist."""
    segments, tree = parapets
    left_wall = np.full(len(stations), np.nan)
    right_wall = np.full(len(stations), np.nan)
    for i, (centre, side) in enumerate(zip(centres, lateral)):
        ray = LineString([centre - 15. * side, centre + 15. * side])
        hits = []
        for seg_id in tree.query(ray, predicate="intersects"):
            inter = segments[seg_id].intersection(ray)
            for point in geo.get_coordinates(inter):
                hits.append(float(np.dot(point - centre, side)))
        if not hits:
            continue
        hits.sort()
        clusters = []
        for value in hits:
            if not clusters or value - clusters[-1][-1] > .3:
                clusters.append([value])
            else:
                clusters[-1].append(value)
        walls = [sum(cluster) / len(cluster) for cluster in clusters]
        if len(walls) == 2 and 9.5 <= walls[1] - walls[0] <= 12.:
            right_wall[i], left_wall[i] = walls[0], walls[1]
    valid = np.isfinite(left_wall)
    if valid.sum() < 2:
        raise ValueError("Parapet alignment found insufficient dual-wall cross sections")
    return right_wall, left_wall


def infrastructure_tops(path):
    tops = []
    for primitive in model_primitives(path):
        triangles = (primitive["vertices"] + SOURCE_ORIGIN)[primitive["faces"]]
        normals = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
        upward = normals[:, 2] > .95 * np.linalg.norm(normals, axis=1)
        game = triangles[upward][:, :, [0, 2, 1]]
        game[:, :, [0, 2]] = (game[:, :, [0, 2]] - ORIGIN) * [1, -1]
        tops.append(game)
    return Elevations(np.concatenate(tops))


def ground_elevations(folder):
    prepared = json.loads((folder / "prepared.json").read_text(encoding="utf-8"))
    ground = {"1ROAD": [], "1GRASS": []}
    for row in prepared["models"]:
        path = folder / row["model"]
        if digest(path) != row["sha256"]:
            raise ValueError(f"Ground model hash changed: {path.name}")
        for _, node in Kn5(path).root.walk():
            kind = node.name.split("_", 1)[0]
            if node.kind == 2 and node.active and kind in ground:
                faces = np.frombuffer(node.payload, "<u2", count=node.index_count,
                                      offset=node.vertex_offset + node.vertex_count * node.vertex_stride + 4)
                ground[kind].append(node.vertices[faces.reshape(-1, 3), :3])
    return Elevations(np.concatenate(ground["1ROAD"])), Elevations(np.concatenate(ground["1GRASS"]))


def east_outer_margin(path):
    features = json.loads(path.read_text(encoding="utf-8"))["features"]
    margins = {feature["properties"]["CARTOTRANSPORTATIONLINEID"]: shape(feature["geometry"])
               for feature in features
               if feature["properties"].get("CARTOTRANSPORTATIONLINEID") in EAST_OUTER_MARGIN_IDS}
    if margins.keys() != EAST_OUTER_MARGIN_IDS:
        raise ValueError("Missing an iB1000 eastbound flyover or approach margin")
    return geo.union_all(list(margins.values()))


def survey_offsets(stations, centres, lateral, margin):
    rays = geo.linestrings(np.stack((centres - .65 * lateral, centres + 5. * lateral), axis=1))
    hits, rows = geo.get_coordinates(geo.intersection(rays, margin), return_index=True)
    if not len(rows) or (np.diff(rows) == 0).any():
        raise ValueError("Ambiguous eastbound margin intersection")
    if np.diff(np.r_[stations[0], stations[rows], stations[-1]]).max() > 20.:
        raise ValueError("The eastbound survey margin has an unsupported gap")
    offsets = np.sum((hits - centres[rows]) * lateral[rows], axis=1)
    return np.interp(stations, stations[rows], offsets), len(rows)


def cross_sections(line, opposite, width, approaches, source, ground, margin=None, parapets=None):
    nodes = np.asarray(line.coords)
    chainages = np.r_[0., np.cumsum(np.linalg.norm(np.diff(nodes, axis=0), axis=1))]
    stations = np.unique(np.r_[chainages, np.linspace(0., line.length, int(np.ceil(line.length)) + 1)])
    # Suppress floating-point duplicates at the endpoint of the source way.
    stations = stations[np.r_[True, np.diff(stations) > 1e-5]]
    centres = geo.get_coordinates(geo.line_interpolate_point(line, stations))
    ahead = geo.get_coordinates(geo.line_interpolate_point(line, np.minimum(line.length, stations + .25)))
    behind = geo.get_coordinates(geo.line_interpolate_point(line, np.maximum(0., stations - .25)))
    tangent = ahead - behind
    lateral = tangent[:, [1, 0]] * [-1., 1.] / np.linalg.norm(tangent, axis=1)[:, None]
    # Use the continuation's direction and width to reproduce its cap.
    caps, cap_levels = [], []
    for endpoint, sign, (_, outward, approach_width) in zip(centres[[0, -1]], (-1., 1.), approaches):
        side = sign * outward[[1, 0]] * [-1., 1.]
        offsets = np.array([-approach_width / 2., 0., approach_width / 2.])
        caps.append(endpoint + offsets[:, None] * side)
        inside = endpoint + (offsets * .99)[:, None] * side
        cap_levels.append(ground.highest(inside + .05 * outward))
    cap_levels = np.asarray(cap_levels)
    if not np.isfinite(cap_levels).all():
        raise ValueError("An approach lacks full-width support on the existing road")
    nearest = geo.get_coordinates(geo.shortest_line(geo.points(centres), opposite)).reshape(-1, 2, 2)[:, 1]
    lateral_spacing = np.sum((nearest - centres) * lateral, axis=1)
    # Limit the inside edge to the midpoint between the mapped centrelines.
    inside = np.minimum(width / 2., np.abs(lateral_spacing) / 2. - .1)
    if inside.min() < 1.5:
        raise ValueError("Carriageway separation needs an authored junction")
    left = np.where(lateral_spacing < 0, -inside, -width / 2.)
    right = np.where(lateral_spacing > 0, inside, width / 2.)
    survey_count = 0
    if parapets is not None:
        wall_right, wall_left = parapet_bounds(stations, centres, lateral, parapets)
        valid = np.isfinite(wall_left)
        # In Hong Kong left-hand traffic each carriageway sits on the +lateral
        # (left) half between the surveyed inner parapet faces.
        mid = (wall_right[valid] + wall_left[valid]) / 2.
        inner_edge = mid + MEDIAN_HALF_GAP_M
        outer_edge = wall_left[valid] - PARAPET_MARGIN_M
        first_valid, last_valid = stations[valid][0], stations[valid][-1]
        survey_count = int(valid.sum())
        left_bound = np.interp(stations, stations[valid], inner_edge)
        right_bound = np.interp(stations, stations[valid], outer_edge)
        # Hold the surveyed deck corridor across the parapet span and blend smoothly
        # only where the parapet ends toward each at-grade approach cap.
        blend = np.ones(len(stations))
        for start_gap, dist in ((first_valid, first_valid - stations), (line.length - last_valid, stations - last_valid)):
            if start_gap > 1.:
                outside = dist > 0.
                t = np.clip(1. - dist[outside] / start_gap, 0., 1.)
                blend[outside] = t * t * (3. - 2. * t)
        left = left + (left_bound - left) * blend
        right = right + (right_bound - right) * blend
    elif margin is not None:
        outer, survey_count = survey_offsets(stations, centres, lateral, margin)
        right = np.minimum(right, outer)
    offsets = np.column_stack((left, (left + right) / 2., right))
    sample_xy = centres + lateral * offsets[:, 1:2]
    native = source.highest(sample_xy)
    measured = np.isfinite(native)
    if measured.sum() < 2:
        raise ValueError("Bridge source provides insufficient pavement elevations")
    # Give the end transitions room to meet the current ground elevations.
    native[(stations < 16.) | (stations > line.length - 16.)] = np.nan
    native[[0, -1]] = cap_levels[:, 1]
    anchors = np.isfinite(native)
    intervals = np.diff(stations[anchors])
    if intervals.max() > 40.:
        raise ValueError("Bridge elevations need more than 40 m of interpolation")
    heights = PchipInterpolator(stations[anchors], native[anchors])(stations)
    grade = np.abs(np.diff(heights) / np.diff(stations))
    if grade.max() > .18:
        raise ValueError(f"Bridge profile exceeds 18% grade at {stations[grade.argmax()]:.1f} m: "
                         f"{grade.max():.1%}")
    sections = centres[:, None, :] + lateral[:, None, :] * offsets[:, :, None]
    deck_y = np.broadcast_to(heights[:, None], sections.shape[:2]).copy()
    for cap, edge_y, row_index, inward_m in zip(caps, cap_levels, (0, -1), (stations, line.length - stations)):
        weight = np.clip(1. - inward_m / 12., 0., 1.)
        weight = weight * weight * (3. - 2. * weight)
        sections += weight[:, None, None] * (cap - sections[row_index])
        deck_y += weight[:, None] * (edge_y - edge_y[1])
    return stations, sections, deck_y, measured, float(intervals.max()), float(grade.max()), survey_count


def road_mesh(name, sections, heights, stations):
    xz = (sections - ORIGIN) * [1, -1]
    xyz = np.stack((xz[:, :, 0], heights, xz[:, :, 1]), axis=2)
    transverse = np.linalg.norm(sections - sections[:, :1], axis=2)
    uv = np.stack(np.broadcast_arrays(transverse, stations[:, None]), axis=2) / 3.
    vertices = np.concatenate((xyz, np.zeros_like(xyz), uv), axis=2).reshape(-1, 8)
    rows = np.arange(len(stations) - 1)[:, None] * 3 + np.array([0, 1])
    faces = rows[:, :, None, None] + np.array([[0, 1, 4], [0, 4, 3]])
    return triangle_mesh("1ROAD_ARGYLE_" + name, vertices[faces.reshape(-1, 3)], "ASPHALT")


def review_approach_joins(sections, approaches, deck, ground):
    joins = []
    for end, (way, outward, width) in zip((0, -1), approaches):
        edge = sections[end, 1] + (sections[end, [0, 2]] - sections[end, 1]) * .85
        across = edge[0] + (edge[1] - edge[0]) * np.linspace(0., 1., 7)[:, None]
        bridge_y = deck.highest(across - .05 * outward)
        approach_y = ground.highest(across + .05 * outward)
        gaps = np.abs(bridge_y - approach_y)
        if not np.isfinite(gaps).all() or gaps.max() > .03:
            raise ValueError(f"Flyover join to OSM way {way} lacks continuous support: {gaps.round(3).tolist()}")
        joins.append({"approach_osm_way": way, "width_m": width, "probes": len(across),
                      "maximum_height_difference_m": round(float(gaps.max()), 4)})
    return joins


def build(output, spot_path, ground_folder, transport_lines=TRANSPORT_LINES, master=MASTER):
    source_path, = SOURCE_MODELS.rglob("I361262015407063A0.gltf")
    roads_path = master / "regions/HK_E834_N816/roads_grid.json"
    ways = list(load_carriageways(roads_path))
    reference = infrastructure_tops(source_path)
    parapets = parapet_segments(source_path)
    approach_roads, terrain = ground_elevations(ground_folder)
    spots = json.loads(spot_path.read_text(encoding="utf-8"))["features"]
    east_margin = east_outer_margin(transport_lines)
    meshes, reports, footprints, probe_data = [], [], [], {}
    for (name, line, width, approaches), (_, opposite, _, _) in zip(ways, reversed(ways)):
        stations, sections, deck_y, measured, gap, grade, margin_probes = cross_sections(
            line, opposite, width, approaches, reference, approach_roads,
            east_margin if name == "EASTBOUND" else None, parapets=parapets)
        mesh = road_mesh(name, sections, deck_y, stations)
        meshes.append(mesh)
        deck_triangles = mesh[1][mesh[2], :3]
        footprints.append(geo.union_all(geo.polygons(deck_triangles[:, :, [0, 2]])))
        collision = Elevations(deck_triangles)
        joins = review_approach_joins(sections, approaches, collision, approach_roads)
        checks = sections[:, 1:2] + (sections - sections[:, 1:2]) * .75
        actual = collision.highest(checks.reshape(-1, 2)).reshape(checks.shape[:2])
        # The first and last rows are seams. Check wheel positions inside each deck.
        expected = deck_y[:, 1:2] + (deck_y - deck_y[:, 1:2]) * .75
        errors = np.abs(actual[1:-1] - expected[1:-1])
        if not np.isfinite(errors).all() or errors.max() > .02:
            raise ValueError(f"Float32 {name} pavement has missing or inconsistent collision")
        ground_y = terrain.highest(checks.reshape(-1, 2)).reshape(checks.shape[:2])
        road_y = approach_roads.highest(checks.reshape(-1, 2)).reshape(checks.shape[:2])
        existing = np.fmax(ground_y, road_y)
        intrusion = existing - expected
        # These probes are beyond the junctions where the deck meets the at-grade pavement.
        crossings = (stations >= 30.) & (stations <= line.length - 30.)
        clearance = (expected - road_y)[crossings]
        clearance = clearance[np.isfinite(clearance)]
        probe_data[f"{name.lower()}_xy_epsg2326"] = checks
        probe_data[f"{name.lower()}_road_y_m"] = expected
        probe_data[f"{name.lower()}_existing_ground_y_m"] = ground_y
        probe_data[f"{name.lower()}_existing_road_y_m"] = road_y
        measurements = []
        for feature in spots:
            props = feature["properties"]
            point = Point(feature["geometry"]["coordinates"])
            if (props.get("FEATURETYPE") != "SHE" or props.get("DISPLAYSTATUS") != "0"
                    or point.distance(line) > 2.5
                    or min(ways, key=lambda way: point.distance(way[1]))[0] != name):
                continue
            chainage = line.project(point)
            measurements.append({"source_id": feature["id"], "station_m": round(chainage, 2),
                                 "reference_y_m": float(props["HEIGHTVALUE"]),
                                 "road_y_m": round(float(np.interp(chainage, stations, deck_y[:, 1])), 3)})
        widths = np.linalg.norm(sections[:, 0] - sections[:, -1], axis=1)
        reports.append({"carriageway": name, "ways": CARRIAGEWAYS[name], "length_m": round(line.length, 2),
                        "mapped_width_m": width, "candidate_width_m": np.round([widths.min(), widths.max()], 2).tolist(),
                        "native_centreline_samples": int(measured.sum()),
                        "survey_margin_samples": margin_probes,
                        "longest_interpolated_gap_m": round(gap, 2), "maximum_grade": round(grade, 4),
                        "collision_probes": errors.size,
                        "ground_or_road_intrusion_probes": int((intrusion[1:-1] > .05).sum()),
                        "existing_road_intrusion_probes": int(((road_y - expected)[1:-1] > .05).sum()),
                        "road_crossing_probe_count": len(clearance),
                        "minimum_road_to_deck_separation_m": round(float(clearance.min()), 3) if len(clearance) else None,
                        "maximum_ground_or_road_intrusion_m": round(float(np.nanmax(intrusion)), 3),
                        "elevated_survey_points": measurements, "approach_joins": joins})

    overlap = footprints[0].intersection(footprints[1]).area
    if overlap > .001:
        raise ValueError(f"Carriageway collision overlaps by {overlap:.3f} square metres")
    asphalt = output / "hk_asphalt.dds"
    asphalt.write_bytes(surface_texture_updates()[asphalt.name])
    model = output / "argyle_flyover_road_candidate.kn5"
    export_arrays(model, meshes, [("ASPHALT", asphalt.name)], [(asphalt.name, asphalt)], [],
                  root_name="HK_ARGYLE_FLYOVER")
    checks = scan(model, require_spawns=False)
    if not checks["passed"]:
        raise ValueError(checks["errors"])
    np.savez_compressed(output / "clearance_probes.npz", **probe_data)
    save(output / "review.json", {"model": model.name, "sha256": digest(model),
         "status": "Terrain cuts, approach joins and game driving require validation",
         "origin_epsg2326": ORIGIN.tolist(), "landsd_infrastructure_model": source_path.name,
         "carriageway_overlap_m2": overlap,
         "source_mesh_sha256": digest(source_path), "roads_grid_sha256": digest(roads_path),
         "spot_heights_sha256": digest(spot_path), "transport_linework_sha256": digest(transport_lines),
         "carriageways": reports})
    save(output / "hk_full_manifest.json", {"track": "argyle_flyover_road_candidate", "files": {
        path.name: digest(path) for path in output.iterdir() if path.is_file()}})
    print(json.dumps(reports, indent=2), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch-survey", action="store_true", help="Fetch and clip the LandsD iB1000 sheets")
    parser.add_argument("--spot-heights", type=Path, default=SPOT_HEIGHTS)
    parser.add_argument("--transport-lines", type=Path, default=TRANSPORT_LINES)
    parser.add_argument("--ground", type=Path, default=GROUND)
    parser.add_argument("--master", type=Path, default=MASTER)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    if args.fetch_survey:
        fetch_survey(SPOT_HEIGHTS.parent)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent, prefix=".argyle_") as temporary:
        staged = Path(temporary) / "candidate"
        staged.mkdir()
        build(staged, args.spot_heights, args.ground, args.transport_lines, master=args.master)
        publish(staged, args.output)


if __name__ == "__main__":
    main()
