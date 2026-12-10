"""Refit the western Argyle Street approaches to native LandsD terrain."""
import argparse
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

import numpy as np
import shapely as geo
from shapely.geometry import LineString, Point, Polygon, shape

from build_argyle_flyover import Elevations, GROUND, SPOT_HEIGHTS, ground_elevations
from build_hong_kong_tracks import MASTER, surfaces
from build_landsd_surfaces import RoadHeightfield
from collect_build_data import ROOT, digest
from package_hong_kong_map import Kn5, ORIGIN, publish, verify_manifest
from prepare_building_review import ORIGIN as SOURCE_ORIGIN, model_primitives
from research_quality_sources import save
from verify_track import scan


SHEET = "11-NW-20A"
TILE = ROOT / "source/full_map_visualisation/extracted" / SHEET
OUTPUT = ROOT / "gis/argyle_flyover/refitted_surfaces"
ROADS = MASTER / "regions/HK_E834_N816/roads_grid.json"
LOWER_ROAD_WAYS = (104806430, 442790120, 1071959715, 813663016, 435421051, 98532450, 99696732)
CORE = LineString([(836134., 820159.), (836320., 820237.)]).buffer(26.)
BLEND_M = 45.


def static_faces(node):
    offset = node.vertex_offset + node.vertex_count * node.vertex_stride + 4
    return np.frombuffer(node.payload, "<u2", count=node.index_count, offset=offset).reshape(-1, 3)


def source_terrain(path):
    parts = []
    for part in model_primitives(path):
        game = (part["vertices"] + SOURCE_ORIGIN)[part["faces"]][:, :, [0, 2, 1]]
        game[:, :, [0, 2]] = (game[:, :, [0, 2]] - ORIGIN) * [1, -1]
        parts.append(game)
    return Elevations(np.concatenate(parts))


def fit_road_grid(native, sheet):
    coverage = CORE.buffer(BLEND_M + 36.).intersection(sheet.buffer(-5.))
    rows = json.loads(ROADS.read_text(encoding="utf-8"))["roads"]
    roads, lines, _ = surfaces(rows, coverage)
    clipped_lines = [(row, part, width) for row, line, width in lines
                     for part in geo.get_parts(line.intersection(coverage))
                     if part.geom_type == "LineString" and part.length > .01]
    return RoadHeightfield(clipped_lines, None, coverage, roads,
                           sample_elevation=native.highest, anchor_to_terrain=False), roads


def refit_node(node, native, profile, roads):
    vertices = node.vertices
    xy = vertices[:, [0, 2]].astype(float) * [1, -1] + ORIGIN
    distance = geo.distance(CORE, geo.points(xy))
    changed = distance < BLEND_M
    if not changed.any():
        return 0
    elevations = native.highest(xy[changed])
    if not np.isfinite(elevations).all():
        raise ValueError(f"Native terrain has a gap in the correction area: {node.name}")
    margin = geo.distance(roads, geo.points(xy[changed]))
    roadside = np.clip(1. - margin / 8., 0., 1.)
    roadside = roadside * roadside * (3. - 2. * roadside)
    elevations += roadside * (profile.height(xy[changed]) - elevations)
    weight = 1. - distance[changed] / BLEND_M
    weight = weight * weight * (3. - 2. * weight)
    original = vertices[changed, 1]
    vertices[changed, 1] = original + weight * (elevations - original)
    faces = static_faces(node)
    touched = changed[faces].any(axis=1)
    indices = np.unique(faces[touched])
    triangles = vertices[faces, :3].astype(float)
    face_normals = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
    normals = np.zeros((len(vertices), 3))
    np.add.at(normals, faces.ravel(), np.repeat(face_normals, 3, axis=0))
    unit = normals[indices] / np.maximum(np.linalg.norm(normals[indices], axis=1, keepdims=True), 1e-12)
    vertices[indices, 3:6] = unit
    tangents = vertices[indices, 8:11].astype(float)
    tangents -= (tangents * unit).sum(axis=1, keepdims=True) * unit
    vertices[indices, 8:11] = tangents / np.maximum(np.linalg.norm(tangents, axis=1, keepdims=True), 1e-12)
    bounds = np.frombuffer(node.payload, "<f4", count=4, offset=len(node.payload) - 17)
    bounds[:3] = (vertices[:, :3].min(axis=0) + vertices[:, :3].max(axis=0)) / 2.
    bounds[3] = np.linalg.norm(vertices[:, :3] - bounds[:3], axis=1).max()
    if node.name.startswith("1ROAD"):
        changed_normals = face_normals[touched]
        slopes = np.degrees(np.arctan2(np.linalg.norm(changed_normals[:, [0, 2]], axis=1),
                                      changed_normals[:, 1]))
        if (slopes > 25.).any():
            worst = triangles[touched][slopes.argmax()]
            location = worst[:, [0, 2]].mean(axis=0) * [1, -1] + ORIGIN
            raise ValueError(f"Refitted road grade exceeds 25 degrees in {node.name}: "
                             f"{slopes.max():.2f} at {location.round(2).tolist()} "
                             f"(face area {np.linalg.norm(changed_normals[slopes.argmax()]) / 2.:.5f} m²)")
    return int(changed.sum())


def review_ground(before, after):
    rows = json.loads(ROADS.read_text(encoding="utf-8"))["roads"]
    spots = json.loads(SPOT_HEIGHTS.read_text(encoding="utf-8"))["features"]
    reports = []
    for feature in spots:
        props = feature["properties"]
        point = Point(feature["geometry"]["coordinates"])
        if props.get("FEATURETYPE") != "SHG" or props.get("DISPLAYSTATUS") != "0" or not CORE.covers(point):
            continue
        if not any(LineString(row["xy"]).distance(point) <= min(2., row["width_m"] * .3)
                   for row in rows if row["osm_id"] in LOWER_ROAD_WAYS):
            continue
        xy = np.asarray(point.coords)
        old, new = before.highest(xy)[0], after.highest(xy)[0]
        if not np.isfinite([old, new]).all():
            continue
        reports.append({"source_id": feature["id"], "survey_m": float(props["HEIGHTVALUE"]),
                        "previous_m": round(float(old), 3), "refitted_m": round(float(new), 3)})
    if len(reports) < 2 or any(abs(row["refitted_m"] - row["survey_m"]) > .5 for row in reports):
        raise ValueError(f"Lower Argyle Street spot-height review failed: {reports}")
    return reports


def build(source, output):
    manifest = verify_manifest(source)
    prepared = json.loads((source / "prepared.json").read_text(encoding="utf-8"))
    if prepared["origin_epsg2326"] != ORIGIN.tolist():
        raise ValueError("Detailed surfaces use a different map origin")
    model_row, = (row for row in prepared["models"] if row["sheet"] == SHEET)
    model_path = source / model_row["model"]
    source_path, = TILE.glob("TERRAIN*/*/*.gltf")
    tile_index = json.loads((TILE.parents[1] / "prepared_sources.json").read_text(encoding="utf-8"))["tiles"]
    tile, = (row for row in tile_index if row["sheet"] == SHEET)
    sheet = Polygon(tile["bounds_epsg2326"])
    if not sheet.contains(CORE.buffer(BLEND_M)):
        raise ValueError("Ground correction crosses the source sheet boundary")
    game_mask = geo.transform(CORE.buffer(BLEND_M), lambda xy: (xy - ORIGIN) * [1, -1])
    if not shape(prepared["replacement_mask_game_xz"]).contains(game_mask):
        raise ValueError("Ground correction crosses the detailed surface boundary")
    model = Kn5(model_path)
    native = source_terrain(source_path)
    profile, pavement = fit_road_grid(native, sheet)
    changed = sum(refit_node(node, native, profile, pavement) for _, node in model.root.walk()
                  if node.kind == 2 and node.name.startswith(("1ROAD_", "1GRASS_")))
    if not changed:
        raise ValueError("Ground correction did not touch any mesh vertices")
    for name in manifest["files"]:
        if name not in {model_path.name, "prepared.json", "road_collision.npz"}:
            shutil.copy2(source / name, output / name)
    model.write(output / model_path.name)
    checks = scan(output / model_path.name, require_spawns=False)
    if not checks["passed"]:
        raise ValueError(checks["errors"])
    model_row["sha256"] = checks["kn5_sha256"]
    model_row["bytes"] = checks["file_bytes"]
    save(output / "prepared.json", prepared)
    before, _ = ground_elevations(source)
    roads, _ = ground_elevations(output)
    np.savez_compressed(output / "road_collision.npz", triangles=roads.triangles.astype(float))
    result = {"sheet": SHEET, "corrected_vertices": changed, "outer_blend_m": BLEND_M,
              "source_terrain_sha256": digest(source_path), "base_surface_sha256": digest(model_path),
              "lower_road_survey_checks": review_ground(before, roads)}
    save(output / "argyle_ground_review.json", result)
    save(output / "hk_full_manifest.json", {"track": "landsd_surfaces", "files": {
        path.name: digest(path) for path in output.iterdir() if path.is_file()}})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=GROUND)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    if args.source.resolve() == args.output.resolve():
        parser.error("Choose a separate output for the ground correction")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent, prefix=".argyle_ground_") as temporary:
        staged = Path(temporary)
        result = build(args.source, staged)
        publish(staged, args.output)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
