"""Refit the Argyle Street approaches to native LandsD terrain."""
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
FULL_OUTPUT = ROOT / "gis/argyle_flyover/full_approach_surfaces"
FULL_AREAS = (
    (LineString([(836134., 820159.), (836464., 820299.)]).buffer(26.), BLEND_M),
    (LineString([(836551., 820354.), (836631., 820403.)]).buffer(11.), 22.),
)
# Refit only the elevated viaduct span over lower roads; keep the northern
# Waterloo Road ramp embankment (N > 820365) at its approach elevation.
PMR_AREAS = (
    (LineString([(836390., 820312.), (836402., 820278.), (836506., 820090.)]).buffer(22.), 28.),
)
# Refit the Waterloo Road viaduct span so Prince Edward Rd W, Boundary St and
# at-grade Waterloo Rd return to native ground (~11 m) while keeping the south
# ramp embankment (N <= 820695) and tile edge (N >= 820960) unchanged.
WATERLOO_AREAS = (
    (LineString([(836424., 820735.), (836428., 820835.), (836432., 820915.)]).buffer(16.), 20.),
)
# Refit Princess Margaret Rd (888280054 NB & 888280059 SB) under Pui Ching Rd
# Bridge back to native ground (~17.5 m) while covering BOTH carriageways in the
# core so the 10 m blend stays off PMR's eastern edge and Pui Ching's ramps.
PUI_CHING_AREAS = (
    (LineString([(836426., 819795.), (836434., 819824.), (836444., 819852.)]).buffer(14.), 10.),
)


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


def fit_road_grid(native, sheet, footprint, master=MASTER):
    coverage = footprint.buffer(36.).intersection(sheet.buffer(-5.))
    roads_path = master / "regions/HK_E834_N816/roads_grid.json"
    rows = json.loads(roads_path.read_text(encoding="utf-8"))["roads"]
    roads, lines, _ = surfaces(rows, coverage)
    clipped_lines = [(row, part, width) for row, line, width in lines
                     for part in geo.get_parts(line.intersection(coverage))
                     if part.geom_type == "LineString" and part.length > .01]
    return RoadHeightfield(clipped_lines, None, coverage, roads,
                           sample_elevation=native.highest, anchor_to_terrain=False), roads


def refit_node(node, native, profile, roads, areas):
    vertices = node.vertices
    xy = vertices[:, [0, 2]].astype(float) * [1, -1] + ORIGIN
    points = geo.points(xy)
    weight = np.maximum.reduce([np.clip(1. - geo.distance(core, points) / blend, 0., 1.)
                                for core, blend in areas])
    changed = weight > 0.
    if not changed.any():
        return 0
    elevations = native.highest(xy[changed])
    if not np.isfinite(elevations).all():
        raise ValueError(f"Native terrain has a gap in the correction area: {node.name}")
    margin = geo.distance(roads, geo.points(xy[changed]))
    roadside = np.clip(1. - margin / 8., 0., 1.)
    roadside = roadside * roadside * (3. - 2. * roadside)
    elevations += roadside * (profile.height(xy[changed]) - elevations)
    weight = weight[changed]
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
    areas = np.linalg.norm(face_normals, axis=1)
    keep = areas >= 2e-8
    if node.name.startswith("1ROAD"):
        changed_idx = np.flatnonzero(touched & keep)
        changed_tris = triangles[changed_idx]
        changed_normals = face_normals[changed_idx]
        slopes = np.degrees(np.arctan2(np.linalg.norm(changed_normals[:, [0, 2]], axis=1),
                                      changed_normals[:, 1]))
        steep = slopes > 25.
        if steep.any():
            steep_idx = changed_idx[steep]
            steep_tris = changed_tris[steep]
            edges_xz = np.linalg.norm(
                np.roll(steep_tris[:, :, [0, 2]], -1, axis=1) - steep_tris[:, :, [0, 2]], axis=2)
            altitudes = areas[steep_idx] / np.maximum(edges_xz.max(axis=1), 1e-12)
            hairline = altitudes < .02
            if not hairline.all():
                worst_local = np.flatnonzero(~hairline)[slopes[steep][~hairline].argmax()]
                worst = steep_tris[worst_local]
                location = worst[:, [0, 2]].mean(axis=0) * [1, -1] + ORIGIN
                raise ValueError(f"Refitted road grade exceeds 25 degrees in {node.name}: "
                                 f"{slopes[steep][~hairline].max():.2f} at {location.round(2).tolist()} "
                                 f"(face area {areas[steep_idx[worst_local]] / 2.:.5f} m², "
                                 f"width {altitudes[worst_local]:.4f} m)")
            keep[steep_idx] = False
            print(f"Dropped {int(hairline.sum())} steep hairline clipping sliver(s) "
                  f"(<2 cm wide) from {node.name}", flush=True)
    # Remove microscopic slivers that collapsed or turned vertical after elevation refitting.
    if not keep.all():
        kept_indices = faces[keep]
        count_offset = node.vertex_offset + node.vertex_count * node.vertex_stride
        index_offset = count_offset + 4
        trailer = node.payload[index_offset + node.index_count * 2:]
        import struct
        node.index_count = kept_indices.size
        node.payload = (node.payload[:count_offset] + struct.pack("<I", node.index_count)
                        + kept_indices.astype("<u2").tobytes() + trailer)
    return int(changed.sum())


def review_ground(before, after, master=MASTER):
    roads_path = master / "regions/HK_E834_N816/roads_grid.json"
    rows = json.loads(roads_path.read_text(encoding="utf-8"))["roads"]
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


def build(source, output, *, full_approaches=False, include_pmr=False,
          include_waterloo=False, include_pui_ching=False, master=MASTER):
    manifest = verify_manifest(source)
    prepared = json.loads((source / "prepared.json").read_text(encoding="utf-8"))
    if prepared["origin_epsg2326"] != ORIGIN.tolist():
        raise ValueError("Detailed surfaces use a different map origin")
    tile_index = json.loads((TILE.parents[1] / "prepared_sources.json").read_text(encoding="utf-8"))["tiles"]
    sheets = [SHEET]
    if full_approaches or include_pmr or include_waterloo:
        sheets.append("11-NW-15C")
    if include_pui_ching:
        sheets.append("11-NW-20C")
    sheets = tuple(sheets)
    by_sheet = {row["sheet"]: row for row in tile_index}
    source_paths = [next((ROOT / by_sheet[name]["folder"]).glob("TERRAIN*/*/*.gltf")) for name in sheets]
    areas = FULL_AREAS if full_approaches else ((CORE, BLEND_M),)
    if include_pmr:
        areas = areas + PMR_AREAS
    if include_waterloo:
        areas = areas + WATERLOO_AREAS
    if include_pui_ching:
        areas = areas + PUI_CHING_AREAS
    footprint = geo.union_all([core.buffer(blend) for core, blend in areas])
    extent = geo.union_all([Polygon(by_sheet[name]["bounds_epsg2326"]) for name in sheets], grid_size=.002)
    if not extent.contains(footprint):
        raise ValueError("Ground correction crosses the source sheet boundary")
    game_mask = geo.transform(footprint, lambda xy: (xy - ORIGIN) * [1, -1])
    if not shape(prepared["replacement_mask_game_xz"]).contains(game_mask):
        raise ValueError("Ground correction crosses the detailed surface boundary")
    native = Elevations(np.concatenate([source_terrain(path).triangles for path in source_paths]))
    profile, pavement = fit_road_grid(native, extent, footprint, master=master)
    for name in manifest["files"]:
        if name not in {"prepared.json", "road_collision.npz", "argyle_ground_review.json"}:
            shutil.copy2(source / name, output / name)
    changed = 0
    base_hashes = {}
    for model_row in prepared["models"]:
        if (model_row["sheet"] not in sheets
                and not ((full_approaches or include_pmr or include_waterloo or include_pui_ching)
                         and model_row["sheet"] == "transition_collar")):
            continue
        model_path = output / model_row["model"]
        model = Kn5(model_path)
        count = sum(refit_node(node, native, profile, pavement, areas) for _, node in model.root.walk()
                    if node.kind == 2 and node.name.startswith(("1ROAD_", "1GRASS_")))
        if not count:
            continue
        base_hashes[model_path.name] = model_row["sha256"]
        changed += count
        model.write(model_path)
        checks = scan(model_path, require_spawns=False)
        if not checks["passed"]:
            raise ValueError(checks["errors"])
        model_row["sha256"] = checks["kn5_sha256"]
        model_row["bytes"] = checks["file_bytes"]
    if not changed:
        raise ValueError("Ground correction did not touch any mesh vertices")
    save(output / "prepared.json", prepared)
    before, _ = ground_elevations(source)
    roads, _ = ground_elevations(output)
    np.savez_compressed(output / "road_collision.npz", triangles=roads.triangles.astype(float))
    result = {"source_sheets": list(sheets), "corrected_vertices": changed,
              "source_terrain_sha256": {path.name: digest(path) for path in source_paths},
              "base_surface_sha256": base_hashes,
              "lower_road_survey_checks": review_ground(before, roads, master=master)}
    save(output / "argyle_ground_review.json", result)
    save(output / "hk_full_manifest.json", {"track": "landsd_surfaces", "files": {
        path.name: digest(path) for path in output.iterdir() if path.is_file()}})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=GROUND)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--full-approaches", action="store_true",
                        help="Extend the refit through the crossings and eastern approach")
    parser.add_argument("--include-pmr", action="store_true",
                        help="Also refit ground and lower roads beneath Princess Margaret Road Flyover")
    parser.add_argument("--include-waterloo", action="store_true",
                        help="Also refit ground and lower roads beneath Waterloo Road Flyover")
    parser.add_argument("--include-pui-ching", action="store_true",
                        help="Also refit PMR ground beneath Pui Ching Road Bridge")
    parser.add_argument("--master", type=Path, default=MASTER)
    args = parser.parse_args()
    args.output = args.output or (FULL_OUTPUT if args.full_approaches else OUTPUT)
    if args.source.resolve() == args.output.resolve():
        parser.error("Choose a separate output for the ground correction")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent, prefix=".argyle_ground_") as temporary:
        staged = Path(temporary)
        result = build(args.source, staged, full_approaches=args.full_approaches,
                       include_pmr=args.include_pmr, include_waterloo=args.include_waterloo,
                       include_pui_ching=args.include_pui_ching, master=args.master)
        publish(staged, args.output)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
