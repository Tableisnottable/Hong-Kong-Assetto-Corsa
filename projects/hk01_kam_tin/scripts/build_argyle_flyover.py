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
        yield name, LineString(coordinates), widths.pop()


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


def cross_sections(line, opposite, width, source, ground, margin=None):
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
    native = source.highest(centres)
    measured = np.isfinite(native)
    if measured.sum() < 2:
        raise ValueError("Bridge source provides insufficient pavement elevations")
    # Match the existing road at both approaches, sampling just beyond the cap.
    endpoints = centres[[0, -1]] + (tangent[[0, -1]] / np.linalg.norm(tangent[[0, -1]], axis=1)[:, None]
                                   * np.array([[-.25], [.25]]))
    approach = ground.highest(endpoints)
    if not np.isfinite(approach).all():
        raise ValueError("An approach has no existing surface support")
    # Give the end transitions room to meet the current ground elevations.
    native[(stations < 16.) | (stations > line.length - 16.)] = np.nan
    native[[0, -1]] = approach
    anchors = np.isfinite(native)
    intervals = np.diff(stations[anchors])
    if intervals.max() > 40.:
        raise ValueError("Bridge elevations need more than 40 m of interpolation")
    heights = PchipInterpolator(stations[anchors], native[anchors])(stations)
    grade = np.abs(np.diff(heights) / np.diff(stations))
    if grade.max() > .18:
        raise ValueError(f"Bridge profile exceeds 18% grade at {stations[grade.argmax()]:.1f} m: "
                         f"{grade.max():.1%}")
    nearest = geo.get_coordinates(geo.shortest_line(geo.points(centres), opposite)).reshape(-1, 2, 2)[:, 1]
    lateral_spacing = np.sum((nearest - centres) * lateral, axis=1)
    # Limit the inside edge to the midpoint between the mapped centrelines.
    inside = np.minimum(width / 2., np.abs(lateral_spacing) / 2. - .1)
    if inside.min() < 1.5:
        raise ValueError("Carriageway separation needs an authored junction")
    left = np.where(lateral_spacing < 0, -inside, -width / 2.)
    right = np.where(lateral_spacing > 0, inside, width / 2.)
    survey_count = 0
    if margin is not None:
        outer, survey_count = survey_offsets(stations, centres, lateral, margin)
        right = np.minimum(right, outer)
    offsets = np.column_stack((left, (left + right) / 2., right))
    sections = centres[:, None, :] + lateral[:, None, :] * offsets[:, :, None]
    return stations, sections, heights, measured, float(intervals.max()), float(grade.max()), survey_count


def road_mesh(name, sections, heights, stations):
    xz = (sections - ORIGIN) * [1, -1]
    xyz = np.stack((xz[:, :, 0], np.broadcast_to(heights[:, None], xz.shape[:2]), xz[:, :, 1]), axis=2)
    transverse = np.linalg.norm(sections - sections[:, :1], axis=2)
    uv = np.stack(np.broadcast_arrays(transverse, stations[:, None]), axis=2) / 3.
    vertices = np.concatenate((xyz, np.zeros_like(xyz), uv), axis=2).reshape(-1, 8)
    rows = np.arange(len(stations) - 1)[:, None] * 3 + np.array([0, 1])
    faces = rows[:, :, None, None] + np.array([[0, 1, 4], [0, 4, 3]])
    return triangle_mesh("1ROAD_ARGYLE_" + name, vertices[faces.reshape(-1, 3)], "ASPHALT")


def build(output, spot_path, ground_folder, transport_lines=TRANSPORT_LINES):
    source_path, = SOURCE_MODELS.rglob("I361262015407063A0.gltf")
    roads_path = MASTER / "regions/HK_E834_N816/roads_grid.json"
    ways = list(load_carriageways(roads_path))
    reference = infrastructure_tops(source_path)
    approach_roads, terrain = ground_elevations(ground_folder)
    spots = json.loads(spot_path.read_text(encoding="utf-8"))["features"]
    east_margin = east_outer_margin(transport_lines)
    meshes, reports, footprints, probe_data = [], [], [], {}
    for (name, line, width), (_, opposite, _) in zip(ways, reversed(ways)):
        stations, sections, heights, measured, gap, grade, margin_probes = cross_sections(
            line, opposite, width, reference, approach_roads, east_margin if name == "EASTBOUND" else None)
        mesh = road_mesh(name, sections, heights, stations)
        meshes.append(mesh)
        deck_triangles = mesh[1][mesh[2], :3]
        footprints.append(geo.union_all(geo.polygons(deck_triangles[:, :, [0, 2]])))
        collision = Elevations(deck_triangles)
        checks = sections[:, 1:2] + (sections - sections[:, 1:2]) * .75
        actual = collision.highest(checks.reshape(-1, 2)).reshape(checks.shape[:2])
        # The first and last rows are seams. Check wheel positions inside each deck.
        errors = np.abs(actual[1:-1] - heights[1:-1, None])
        if not np.isfinite(errors).all() or errors.max() > .02:
            raise ValueError(f"Float32 {name} pavement has missing or inconsistent collision")
        ground_y = terrain.highest(checks.reshape(-1, 2)).reshape(checks.shape[:2])
        road_y = approach_roads.highest(checks.reshape(-1, 2)).reshape(checks.shape[:2])
        existing = np.fmax(ground_y, road_y)
        intrusion = existing - heights[:, None]
        # These probes are beyond the junctions where the deck meets the at-grade pavement.
        crossings = (stations >= 30.) & (stations <= line.length - 30.)
        clearance = (heights[:, None] - road_y)[crossings]
        clearance = clearance[np.isfinite(clearance)]
        probe_data[f"{name.lower()}_xy_epsg2326"] = checks
        probe_data[f"{name.lower()}_road_y_m"] = heights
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
                                 "road_y_m": round(float(np.interp(chainage, stations, heights)), 3)})
        widths = np.linalg.norm(sections[:, 0] - sections[:, -1], axis=1)
        reports.append({"carriageway": name, "ways": CARRIAGEWAYS[name], "length_m": round(line.length, 2),
                        "mapped_width_m": width, "candidate_width_m": np.round([widths.min(), widths.max()], 2).tolist(),
                        "native_centreline_samples": int(measured.sum()),
                        "survey_margin_samples": margin_probes,
                        "longest_interpolated_gap_m": round(gap, 2), "maximum_grade": round(grade, 4),
                        "collision_probes": errors.size,
                        "ground_or_road_intrusion_probes": int((intrusion[1:-1] > .05).sum()),
                        "existing_road_intrusion_probes": int(((road_y - heights[:, None])[1:-1] > .05).sum()),
                        "road_crossing_probe_count": len(clearance),
                        "minimum_road_to_deck_separation_m": round(float(clearance.min()), 3) if len(clearance) else None,
                        "maximum_ground_or_road_intrusion_m": round(float(np.nanmax(intrusion)), 3),
                        "elevated_survey_points": measurements})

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
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    if args.fetch_survey:
        fetch_survey(SPOT_HEIGHTS.parent)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent, prefix=".argyle_") as temporary:
        staged = Path(temporary) / "candidate"
        staged.mkdir()
        build(staged, args.spot_heights, args.ground, args.transport_lines)
        publish(staged, args.output)


if __name__ == "__main__":
    main()
