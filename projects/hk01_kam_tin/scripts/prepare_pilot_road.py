"""Fit the Kam Tin checkpoint 1–2 road to iB1000 margins and LiDAR."""
from collections import Counter
import csv
import json
import math
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "source/python_deps"))
import numpy as np
from PIL import Image, ImageDraw
from shapely import constrained_delaunay_triangles, covers, get_parts, points, polygons, union_all
from shapely.geometry import LineString, Polygon, shape, box

from collect_build_data import ROOT, digest
from prepare_building_review import ORIGIN, pilot_line
from research_quality_sources import save

SOURCE = ROOT / "gis/high_quality_full_loop"
OUTPUT = ROOT / "gis/pilot_road"
PREVIEW = ROOT / "previews/pilot_road"
MARGINS = SOURCE / "iB1000_CartoTransLine_full_loop_grid.json"
DTM = SOURCE / "full_loop_dtm_05m.npz"
ORTHO = SOURCE / "full_loop_orthophoto.jpg"
WORLDFILE = ORTHO.with_suffix(".jgw")


def margin_samples(line, stations, centres, normals):
    features = json.loads(MARGINS.read_text(encoding="utf-8"))["features"]
    candidates = []
    for feature in features:
        if feature["properties"].get("TRANSPORTATIONLINETYPE") != "RM":
            continue
        geometry = shape(feature["geometry"])
        if geometry.distance(line) <= 9:
            candidates.append((feature["id"], geometry))

    widths = np.full((len(stations), 2), np.nan)
    ids = np.full(widths.shape, "", dtype=object)
    for index, (centre, normal) in enumerate(zip(centres, normals)):
        section = LineString([centre - 9 * normal, centre + 9 * normal])
        for source_id, geometry in candidates:
            for hit in get_parts(geometry.intersection(section)):
                if hit.geom_type != "Point" or hit.is_empty:
                    continue
                signed = (np.asarray(hit.coords[0]) - centre) @ normal
                side = 0 if signed > 0 else 1
                offset = abs(signed)
                # Distant returns at side-road mouths are not the through-road edge.
                if 1.5 <= offset <= 4.4 and (not ids[index, side] or offset < widths[index, side]):
                    widths[index, side], ids[index, side] = offset, source_id
    for side in range(2):
        supported = ids[:, side] != ""
        anchors = stations[supported]
        if (len(anchors) < 2 or not supported[[0, -1]].all() or np.diff(anchors).max() > 12):
            raise ValueError("Road margin gap needs an authored junction or additional source linework")
        widths[:, side] = np.interp(stations, anchors, widths[supported, side])
    return widths, ids


def lidar_at(xy, raster):
    z, west, north, cell = raster
    col, row = ((xy - (west, north)) / (cell, -cell) - .5).T
    c, r = np.floor(col).astype(int), np.floor(row).astype(int)
    if (c.min() < 0 or r.min() < 0 or c.max() + 1 >= z.shape[1] or r.max() + 1 >= z.shape[0]):
        raise ValueError("Road or context extends beyond the LiDAR crop")
    u, v = col - c, row - r
    values = (z[r, c] * (1-u) * (1-v) + z[r, c+1] * u * (1-v)
              + z[r+1, c] * (1-u) * v + z[r+1, c+1] * u * v)
    if not np.isfinite(values).all():
        raise ValueError("LiDAR has unsupported samples in the requested surface")
    return values


def smooth(values, distance, step):
    radius = math.ceil(3 * distance / step)
    offsets = np.arange(-radius, radius + 1) * step
    kernel = np.exp(-.5 * (offsets / distance) ** 2)
    return np.convolve(np.pad(values, radius, mode="edge"), kernel / kernel.sum(), "valid")


def verify_surface(vertices, faces, outline):
    triangles = vertices[faces, :2]
    a, b = triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0]
    area = (a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0]) * .5
    if not np.isfinite(vertices).all() or np.any(area <= 0) or not outline.is_valid:
        raise ValueError("Road has degenerate faces, reversed winding or a crossed outline")
    covered = union_all(polygons(triangles))
    if covered.symmetric_difference(outline).area > 1e-6 or abs(area.sum() - covered.area) > 1e-6:
        raise ValueError("Road triangles have gaps or overlaps")
    edges = Counter(tuple(sorted(edge)) for a, b, c in faces for edge in ((a, b), (b, c), (c, a)))
    if max(edges.values()) != 2 or sum(v == 1 for v in edges.values()) != len(outline.exterior.coords) - 1:
        raise ValueError("Road triangles do not share a continuous interior")
    return float(covered.area)


def build_ground(outline, raster, road_edges):
    # Cut only this review scene's terrain so the old ground cannot intrude into
    # the pavement. Constrain the cut boundary to the same road-edge elevations.
    min_x, min_y, max_x, max_y = outline.bounds
    xs = np.arange(math.floor(min_x / 2) * 2 - 50, math.ceil(max_x / 2) * 2 + 52, 2)
    ys = np.arange(math.floor(min_y / 2) * 2 - 50, math.ceil(max_y / 2) * 2 + 52, 2)
    ground_vertices, ground_faces, indices = [], [], {}
    road_z = {tuple(point[:2].round(7)): point[2] for point in road_edges}
    cut = outline.buffer(.001)
    for y0, y1 in zip(ys, ys[1:]):
        for x0, x1 in zip(xs, xs[1:]):
            tile = box(x0, y0, x1, y1)
            if cut.intersects(tile):
                clipped = tile.difference(outline)
                parts = [triangle for part in get_parts(clipped)
                         for triangle in get_parts(constrained_delaunay_triangles(part))]
            else:
                parts = (Polygon([(x0, y0), (x1, y0), (x1, y1)]),
                         Polygon([(x0, y0), (x1, y1), (x0, y1)]))
            for triangle in parts:
                coords = list(triangle.exterior.coords)[:3]
                if not triangle.exterior.is_ccw:
                    coords.reverse()
                face = []
                for coord in coords:
                    key = tuple(round(value, 7) for value in coord)
                    if key not in indices:
                        indices[key] = len(ground_vertices)
                        ground_vertices.append(key)
                    face.append(indices[key])
                if len(set(face)) == 3:
                    ground_faces.append(face)

    xy = np.asarray(ground_vertices)
    z = lidar_at(xy, raster)
    source_segments = np.roll(road_edges, -1, axis=0)
    segment_xy = source_segments[:, :2] - road_edges[:, :2]
    length_sq = (segment_xy ** 2).sum(axis=1)
    for index in np.flatnonzero(covers(cut, points(xy))):
        point = xy[index]
        key = tuple(point)
        if key in road_z:
            z[index] = road_z[key]
        else:
            offset = point - road_edges[:, :2]
            t = np.clip((offset * segment_xy).sum(axis=1) / length_sq, 0, 1)
            edge_index = np.argmin(np.sum((offset - t[:, None] * segment_xy) ** 2, axis=1))
            z[index] = road_edges[edge_index, 2] + t[edge_index] * (
                source_segments[edge_index, 2] - road_edges[edge_index, 2])
    return np.column_stack((xy, z)), np.asarray(ground_faces, dtype=np.int32)


def worldfile():
    x_scale, x_rotate, y_rotate, y_scale, x, y = map(float, WORLDFILE.read_text().splitlines())
    if x_rotate or y_rotate or x_scale <= 0 or y_scale >= 0:
        raise ValueError("Expected north-up orthophoto")
    return np.array([x, y]), np.array([x_scale, y_scale])


def draw_preview(sections, ids):
    origin, pixel = worldfile()
    xy = (sections[:, [0, -1], :2] - origin) / pixel
    left, top = np.floor(xy.reshape(-1, 2).min(axis=0) - 110).astype(int)
    right, bottom = np.ceil(xy.reshape(-1, 2).max(axis=0) + 110).astype(int)
    with Image.open(ORTHO) as photo:
        base = photo.crop((left, top, right, bottom)).convert("RGBA")
    xy -= (left, top)
    overlay = Image.new("RGBA", base.size)
    draw = ImageDraw.Draw(overlay)
    draw.polygon([tuple(p) for p in np.vstack((xy[:, 0], xy[::-1, 1]))], fill=(18, 101, 143, 80))
    for side in range(2):
        for idx in range(len(xy) - 1):
            color = "#ffc062" if not ids[idx, side] or not ids[idx+1, side] else "#74f2ef"
            draw.line([tuple(p) for p in xy[idx:idx+2, side]], fill=color, width=3)
    for index, label in ((0, "CP1"), (-1, "CP2")):
        x, y = xy[index].mean(axis=0)
        draw.text((x + 18, y), label, fill="white", stroke_width=2, stroke_fill="#142025")
    draw.rectangle((0, 0, base.width, 38), fill="#142025")
    draw.text((10, 5), "Cyan: iB1000 margins   Amber: interpolated edge", fill="white")
    draw.text((10, 20), "Orthophoto: Lands Department, HKSAR Government", fill="white")
    Image.alpha_composite(base, overlay).convert("RGB").save(PREVIEW / "road_margins.jpg", quality=93)


def main():
    line = pilot_line()
    stations = np.linspace(0, line.length, math.ceil(line.length) + 1)
    def coordinates(distances):
        return np.asarray([line.interpolate(float(d)).coords[0] for d in distances])

    centres = coordinates(stations)
    directions = coordinates(np.minimum(stations + 4, line.length)) - coordinates(np.maximum(stations - 4, 0))
    normals = directions[:, [1, 0]] * [-1, 1] / np.linalg.norm(directions, axis=1)[:, None]
    widths, ids = margin_samples(line, stations, centres, normals)
    step = stations[1] - stations[0]
    fractions = np.array([1, .5, 0, -.5, -1])
    offsets = np.where(fractions > 0, widths[:, 0, None], widths[:, 1, None]) * fractions
    xy = centres[:, None, :] + normals[:, None, :] * offsets[..., None]
    with np.load(DTM) as data:
        raster = (data["z"], float(data["west_edge"]), float(data["north_edge"]), float(data["cell_m"]))
    samples = lidar_at(xy.reshape(-1, 2), raster).reshape(offsets.shape)
    centre_z = smooth(np.median(samples[:, 1:4], axis=1), 4, step)
    slope = smooth((samples[:, 1] - samples[:, 3]) / (offsets[:, 1] - offsets[:, 3]), 5, step)
    slope = np.clip(slope, -.04, .04)
    sections = np.dstack((xy, centre_z[:, None] + slope[:, None] * offsets))
    vertices = sections.reshape(-1, 3)
    indices = np.arange(len(vertices), dtype=np.int32).reshape(offsets.shape)
    a, b, c, d = [v.ravel() for v in (indices[:-1, :-1], indices[:-1, 1:], indices[1:, :-1], indices[1:, 1:])]
    faces = np.vstack((np.column_stack((a, b, c)), np.column_stack((b, d, c))))
    boundary = np.vstack((sections[:, 0], sections[-1, 1:-1], sections[::-1, -1], sections[0, -2:0:-1]))
    outline = Polygon(boundary[:, :2])
    area = verify_surface(vertices, faces, outline)
    ground, ground_faces = build_ground(outline, raster, boundary)
    photo_origin, photo_pixel = worldfile()
    with Image.open(ORTHO) as photo:
        ground_uv = ((ground[:, :2] - photo_origin) / photo_pixel + .5) / photo.size
    ground_uv[:, 1] = 1 - ground_uv[:, 1]
    if np.any((ground_uv < 0) | (ground_uv > 1)):
        raise ValueError("Review terrain extends beyond the orthophoto")

    OUTPUT.mkdir(parents=True, exist_ok=True)
    PREVIEW.mkdir(parents=True, exist_ok=True)
    mesh = OUTPUT / "pilot_road.npz"
    np.savez_compressed(mesh, road_xyz=vertices - ORIGIN, road_faces=faces,
                        terrain_xyz=ground-ORIGIN, terrain_faces=ground_faces, terrain_uv=ground_uv,
                        sections_xyz=sections-ORIGIN, stations=stations, interpolated=ids == "")
    with (OUTPUT / "road_sections.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["station_m", "centre_e", "centre_n", "level_hkpd_m", "left_width_m",
                         "right_width_m", "left_rm_id", "right_rm_id", "crossfall_percent"])
        for index, s in enumerate(stations):
            writer.writerow([round(s, 3), *np.round(centres[index], 3), round(centre_z[index], 3),
                             *np.round(widths[index], 3), *ids[index], round(100 * slope[index], 3)])
    draw_preview(sections, ids)
    stats = {
        "route_length_m": round(line.length, 3),
        "cross_sections": len(stations),
        "road_triangles": len(faces),
        "surface_area_m2": round(area, 3),
        "width_min_m": round(float(widths.sum(axis=1).min()), 3),
        "width_max_m": round(float(widths.sum(axis=1).max()), 3),
        "margin_interpolated_stations": int(np.any(ids == "", axis=1).sum()),
        "left_edge_interpolated_stations": int((ids[:, 0] == "").sum()),
        "right_edge_interpolated_stations": int((ids[:, 1] == "").sum()),
        "max_centre_grade_percent": round(float(np.max(np.abs(np.diff(centre_z))) / step * 100), 3),
        "max_abs_crossfall_percent": round(float(np.max(np.abs(slope)) * 100), 3),
        "source_sha256": {path.name: digest(path) for path in (MARGINS, DTM, ORTHO, WORLDFILE)},
        "scope": "Checkpoint 1–2 through-road authoring mesh. Side-road surfaces and game tests pending.",
    }
    save(OUTPUT / "manifest.json", dict(stats, mesh_sha256=digest(mesh)))
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()
