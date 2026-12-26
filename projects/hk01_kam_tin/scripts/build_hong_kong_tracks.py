"""Build and verify local Assetto Corsa free-roam tracks from the Hong Kong master."""
from __future__ import annotations

import argparse
from collections import Counter
import json
import math
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image, ImageDraw, ImageFont
import shapely as geo
from shapely.geometry import box, LineString, Point, shape

from collect_build_data import ROOT, digest
from kn5_test_writer import export_arrays
from research_quality_sources import save
from verify_track import scan, support

MASTER = ROOT / "gis/hong_kong_master"
RELEASE = ROOT / "release_full_hk"
STEP = 20
TILE = 600
PRECISION = .002
COLORS = {"ASPHALT": (77, 77, 78), "GROUND": (111, 123, 87),
          "WATER": (66, 108, 130), "BUILDINGS": (173, 166, 146)}


def create_building_texture(path, base=(142, 136, 126), seed=7492):
    """Create a restrained tiled façade for buildings without source imagery."""
    size = 256
    rng = np.random.default_rng(seed)
    pixels = np.empty((size, size, 3), dtype=np.int16)
    pixels[:] = np.asarray(base, dtype=np.int16)
    pixels += rng.integers(-9, 10, pixels.shape[:2])[:, :, None]
    image = Image.fromarray(np.clip(pixels, 0, 255).astype(np.uint8), "RGB")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, size - 1, size - 1), outline=(92, 88, 82), width=2)
    for floor in range(0, size, 32):
        draw.line((0, floor, size, floor), fill=(105, 101, 95), width=2)
        draw.line((0, floor + 29, size, floor + 29), fill=(181, 175, 162), width=1)
        for column in range(8, size, 32):
            shade = int(rng.integers(35, 65))
            draw.rectangle((column, floor + 7, column + 14, floor + 22),
                           fill=(shade, shade + 9, shade + 12), outline=(76, 78, 78))
            draw.line((column + 7, floor + 8, column + 7, floor + 21), fill=(112, 121, 123))
    image.save(path)


class Terrain:
    def __init__(self, path):
        with np.load(path) as data:
            self.z = data["z"]
            self.nodata = float(data["nodata"])
            self.x = float(data["x_first_center"])
            self.y = float(data["y_first_center"])
            self.cell = float(data["cell_m"])
        if STEP % self.cell:
            raise ValueError("Terrain mesh step must align with the native raster")

    def grid(self, xy):
        c, r = np.rint((xy - (self.x, self.y)) / (self.cell, -self.cell)).astype(int).T
        rows, cols = self.z.shape
        supported = (r >= 0) & (r < rows) & (c >= 0) & (c < cols)
        out = np.full(len(c), np.nan)
        out[supported] = self.z[r[supported], c[supported]]
        out[out == self.nodata] = np.nan
        return out

    def height(self, xy):
        xy = np.atleast_2d(xy)
        lower = np.floor(xy / STEP) * STEP
        u, v = ((xy - lower) / STEP).T
        a, b, c, d = (self.grid(lower + np.array(offset) * STEP)
                      for offset in ((0, 0), (1, 0), (0, 1), (1, 1)))
        return np.where(u >= v, a * (1-u) + b * (u-v) + d * v,
                        a * (1-v) + d * u + c * (v-u))


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def road_lines(records, bounds):
    """Select the at-grade vehicle roads used by both paving and the map."""
    excluded = Counter()
    lines = []
    for row in records:
        line = LineString(row["xy"])
        if not line.intersects(bounds):
            continue
        if row["access_state"] != "public_candidate":
            excluded[row["access_state"]] += 1
        elif row["grade_review_required"]:
            excluded["grade_separated"] += 1
        else:
            width = min(28., max(2., row["width_m"]))
            lines.append((row, line, width))
    return lines, excluded


def structure_kind(row):
    """Classify a grade-separated road segment without fitting it to ground."""
    tags = row.get("tags", {})
    if tags.get("tunnel", "no") != "no" or tags.get("covered", "no") != "no":
        return "tunnel"
    if tags.get("bridge", "no") != "no":
        return "bridge"
    try:
        layer = int(tags.get("layer", "0"))
    except (TypeError, ValueError):
        layer = 0
    return "bridge" if layer > 0 else "underpass" if layer < 0 else "grade_separated"


def structure_lines(records, bounds):
    """Select accessible grade-separated roads for a separate elevation pass."""
    excluded = Counter()
    lines = []
    for row in records:
        line = LineString(row["xy"])
        if not line.intersects(bounds):
            continue
        if row["access_state"] != "public_candidate":
            excluded[row["access_state"]] += 1
        elif row["grade_review_required"]:
            width = min(28., max(2., row["width_m"]))
            lines.append((row, line, width))
    return lines, excluded


def surfaces(records, bounds):
    lines, excluded = road_lines(records, bounds)
    buffers = [line.buffer(width / 2, cap_style="flat", quad_segs=3) for _, line, width in lines]
    merged = geo.union_all(buffers, grid_size=PRECISION)
    merged = geo.intersection(merged, bounds, grid_size=PRECISION)
    return merged, lines, excluded


def polygon_triangles(polygons):
    triangles, parent = geo.get_parts(geo.constrained_delaunay_triangles(polygons), return_index=True)
    if not len(triangles):
        return np.empty((0, 3, 2)), parent
    xy = geo.get_coordinates(triangles).reshape(-1, 4, 2)[:, :3]
    return xy, parent


def tile_meshes(x, y, road, terrain):
    vals = np.arange(0, TILE, STEP, dtype=float)
    ax, ay = np.meshgrid(vals + x, vals + y)
    base = np.column_stack((ax.ravel(), ay.ravel()))
    corners = base[:, None] + STEP * np.array([[0, 0], [1, 0], [1, 1], [0, 1]])
    xy = corners[:, [[0, 1, 2], [0, 2, 3]], :].reshape(-1, 3, 2)
    heights = terrain.grid(xy.reshape(-1, 2)).reshape(-1, 3)
    valid = np.isfinite(heights).all(axis=1)
    xy, heights = xy[valid], heights[valid]
    xyz = np.dstack((xy, heights))
    tile = box(x, y, x + TILE, y + TILE)
    cut = road.intersection(tile)
    water = (heights == 0).all(axis=1)
    if cut.is_empty:
        return xyz[~water], np.empty((0, 3, 3)), xyz[water]

    triangles = geo.polygons(xy)
    geo.prepare(cut)
    touched = geo.intersects(cut, triangles)
    parents = triangles[touched]
    split_xy, split_z = xy[touched], heights[touched]

    def lift(polys):
        fragments, parent = polygon_triangles(polys)
        anchor = split_xy[parent, 0]
        a, b, c = split_z[parent].T
        u, v = ((fragments - anchor[:, None]) / STEP).transpose(2, 0, 1)
        vertical = np.where(split_xy[parent, 1, 1, None] == anchor[:, 1, None],
                            a[:, None] * (1-u) + b[:, None] * (u-v) + c[:, None] * v,
                            a[:, None] * (1-v) + b[:, None] * u + c[:, None] * (v-u))
        return np.dstack((fragments, vertical)), water[touched][parent]

    paved, _ = lift(geo.intersection(parents, cut))
    ground, ocean = lift(geo.difference(parents, cut))
    return (np.concatenate((xyz[~touched & ~water], ground[~ocean])), paved,
            np.concatenate((xyz[~touched & water], ground[ocean])))


def height_tag(tags):
    for key, multiplier in (("height", 1), ("building:levels", 3)):
        try:
            value = float(tags.get(key, "").strip().removesuffix("m").strip()) * multiplier
        except ValueError:
            continue
        if math.isfinite(value) and 2 <= value <= 500:
            return value
    return 5. if tags.get("building") in {"house", "shed", "garage", "hut"} else 10.


def footprint_polygons(geometry):
    if geometry.geom_type == "Polygon" and not geometry.is_empty:
        yield geometry
    elif geometry.geom_type in {"MultiPolygon", "GeometryCollection"}:
        for part in geometry.geoms:
            yield from footprint_polygons(part)


def building_meshes(records, origin, road, terrain, bounds):
    batches = {}
    count = 0
    geo.prepare(road)
    polygons = ((part, row["tags"]) for row in records
                for part in footprint_polygons(shape(row["geometry"])))
    for polygon, tags in polygons:
        centre = polygon.centroid
        if not (bounds.bounds[0] <= centre.x < bounds.bounds[2] and
                bounds.bounds[1] <= centre.y < bounds.bounds[3]) or road.intersects(polygon):
            continue
        rim = np.asarray(polygon.exterior.coords)
        elevations = terrain.height(rim)
        if not np.isfinite(elevations).all():
            continue
        base, roof = elevations.min() - .15, elevations.max() + height_tag(tags)
        oriented = geo.orient_polygons(polygon)
        roof_xy, _ = polygon_triangles(np.array([oriented]))
        roof_xy = roof_xy.copy()
        clockwise = ~geo.is_ccw(geo.linearrings(roof_xy))
        roof_xy[clockwise] = roof_xy[clockwise][:, [0, 2, 1]]
        pieces = [np.dstack((roof_xy, np.full(roof_xy.shape[:2], roof)))]
        for ring in (oriented.exterior, *oriented.interiors):
            path = np.asarray(ring.coords)[:, :2]
            bottom = np.column_stack((path, np.full(len(path), base)))
            top = np.column_stack((path, np.full(len(path), roof)))
            pieces.extend((np.stack((bottom[:-1], bottom[1:], top[1:]), axis=1),
                           np.stack((bottom[:-1], top[1:], top[:-1]), axis=1)))
        key = tuple(np.floor((np.array(centre.coords[0]) - origin) / TILE).astype(int))
        batches.setdefault(key, []).extend(pieces)
        count += 1
    return batches, count


def as_mesh(name, triangles, origin, material, *, facing_up=True):
    xyz = np.asarray(triangles, dtype=float) - np.r_[origin, 0.]
    xyz = xyz[:, :, [0, 2, 1]] * [1, 1, -1]
    xyz = xyz.astype(np.float32)
    normals = np.cross(xyz[:, 1] - xyz[:, 0], xyz[:, 2] - xyz[:, 0])
    if facing_up:
        flip = normals[:, 1] < 0
        xyz[flip] = xyz[flip][:, [0, 2, 1]]
        normals[flip] *= -1
    length = np.linalg.norm(normals, axis=1)
    keep = length > 2e-7
    xyz = xyz[keep].reshape(-1, 3)
    normal = np.repeat(normals[keep] / length[keep, None], 3, axis=0)
    if material in {"BUILDINGS", "GOV_BUILDINGS"}:
        # Box-project wall UVs so tiled window façades span storeys vertically (24 m ≈ 8 floors),
        # while mapping flat roofs onto the concrete slab band rather than windows.
        tile_m = 24.
        is_roof = np.abs(normal[:, 1]) >= .6
        use_z = np.abs(normal[:, 0]) >= np.abs(normal[:, 2])
        u = np.where(is_roof, xyz[:, 0], np.where(use_z, xyz[:, 2], xyz[:, 0])) / tile_m
        v = np.where(is_roof, .016, -xyz[:, 1] / tile_m)
        uv = np.column_stack((u, v))
    else:
        uv = xyz[:, [0, 2]] / (6 if material == "ASPHALT" else 15)
    attributes = np.column_stack((xyz, normal, uv)).astype("<f4")
    faces = np.arange(len(xyz), dtype=np.int32).reshape(-1, 3)
    return name, attributes, faces, material, material == "BUILDINGS", True, 8000.


def choose_spawn(lines, origin, bounds, road_triangles, terrain, target):
    inner = bounds.buffer(-5)
    options = []
    for row, line, width in lines:
        if line.length < 9 or width < 2.4:
            continue
        for station in np.linspace(4, line.length - 4, math.ceil(line.length / 35) + 1):
            centre = line.interpolate(station)
            if not inner.covers(centre):
                continue
            a, b = (np.array(line.interpolate(station + offset).coords[0]) for offset in (-2, 2))
            delta = b - a
            if np.linalg.norm(delta) < 3:
                continue
            direction = delta / np.linalg.norm(delta)
            if row["tags"].get("oneway") == "-1":
                direction *= -1
            xy = np.array(centre.coords[0])
            priority = centre.distance(target) + 35 / width
            options.append((priority, xy, direction))

    for _, xy, direction in sorted(options, key=lambda item: item[0])[:2000]:
        side = np.array([-direction[1], direction[0]])
        probes = xy + np.array([longitudinal * direction + lateral * side
                                for longitudinal in (-1.6, 0, 1.6) for lateral in (-.9, 0, .9)])
        z = terrain.height(probes)
        if not np.isfinite(z).all() or np.ptp(z) > .5:
            continue
        local = probes - origin
        if all(support([x, h, -y], road_triangles) is not None for (x, y), h in zip(local, z)):
            return xy, direction, float(z[4])
    return None


def game_nodes(spawn, origin):
    xy, direction, z = spawn
    dx, dz = direction * [1, -1]

    def at(name, point, height):
        x, y = point - origin
        return name, (dz, 0, -dx, 0, 0, 1, 0, 0, dx, 0, dz, 0, x, height, -y, 1)

    nodes = [at(name, xy, z+.04) for name in ("AC_PIT_0", "AC_START_0", "AC_HOTLAP_START_0")]
    side = np.array([-direction[1], direction[0]])
    for gate, ahead in enumerate((5, 22)):
        for label, sign in (("L", 1), ("R", -1)):
            nodes.append(at(f"AC_TIME_{gate}_{label}", xy + ahead * direction + 5 * sign * side, z))
    return nodes


def draw_map(folder, region, lines, spawn):
    west, south, east, north = region["bounds_epsg2326"]
    size = 1024
    scale = (east - west) / size

    def pixel(xy):
        return (xy[0] - west) / scale, (north - xy[1]) / scale

    map_image = Image.new("RGBA", (size, size))
    draw = ImageDraw.Draw(map_image)
    for _, line, width in lines:
        draw.line([pixel(p) for p in line.coords], fill="white", width=max(1, round(width / scale)))
    map_image.save(folder / "map.png")
    map_image.save(folder / "ui/outline.png")
    preview = Image.new("RGB", map_image.size, "#182e36")
    preview.paste("#a8d4c0", mask=map_image.getchannel("A"))
    draw = ImageDraw.Draw(preview)
    x, y = pixel(spawn[0])
    draw.ellipse((x-8, y-8, x+8, y+8), fill="#ffc47c", outline="#172a2e", width=2)
    draw.rectangle((0, 0, size, 100), fill="#15242b")
    draw.text((24, 10), f"HONG KONG 1:1   {region['id']}", fill="white", font=ImageFont.load_default(size=33))
    draw.text((25, 57), "SOLO FREE ROAM  /  6 KM REGION  /  MAP PREVIEW", fill="#b5cfc4",
              font=ImageFont.load_default(size=21))
    preview.resize((512, 512)).save(folder / "ui/preview.png")
    preview.resize((512, 512)).save(folder / "ui/preview.jpg", quality=92)
    (folder / "data/map.ini").write_text(
        f"[PARAMETERS]\nWIDTH={size}\nHEIGHT={size}\nMARGIN=0\nSCALE_FACTOR={scale}\n"
        f"MAX_SIZE={size}\nX_OFFSET=0\nZ_OFFSET={north-south}\nDRAWING_SIZE=10\n", encoding="utf-8")


def build(region, terrain, centres, textures, staging, master=MASTER):
    region_id = region["id"]
    track = region_id.lower().replace("hk_", "hk_full_")
    min_x, min_y, max_x, max_y = map(int, region["bounds_epsg2326"])
    origin = np.array([min_x, min_y])
    bounds = box(min_x, min_y, max_x, max_y)
    files = master / "regions" / region_id
    road, lines, exclusions = surfaces(read(files / "roads_grid.json")["roads"], bounds)
    meshes, road_batches = [], []
    ground_count = water_count = 0
    # Spatial chunks let the game cull nearby road, terrain and building groups.
    for j, y in enumerate(range(min_y, max_y, TILE)):
        for i, x in enumerate(range(min_x, max_x, TILE)):
            ground, asphalt, water = tile_meshes(x, y, road, terrain)
            for suffix, material, tris in (("1GRASS", "GROUND", ground),
                                            ("1ROAD", "ASPHALT", asphalt), ("WATER", "WATER", water)):
                if len(tris):
                    mesh = as_mesh(f"{suffix}_{i}_{j}", tris, origin, material)
                    if len(mesh[2]):
                        meshes.append(mesh)
                        if material == "ASPHALT":
                            road_batches.append(mesh[1][:, :3].reshape(-1, 3, 3))
                        elif material == "GROUND":
                            ground_count += len(mesh[2])
                        else:
                            water_count += len(mesh[2])
    summary = {"region": region_id, "road_records": len(lines), "excluded_records": dict(exclusions),
               "exam_centres": region["exam_centres"], "status": "no_supported_spawn"}
    if not road_batches:
        return summary
    road_triangles = np.concatenate(road_batches)
    target = Point(centres[region["exam_centres"][0]] if region["exam_centres"]
                   else [825350, 832545] if bounds.covers(Point(825350, 832545))
                   else bounds.centroid.coords[0])
    spawn = choose_spawn(lines, origin, bounds, road_triangles, terrain, target)
    summary.update(road_triangles=len(road_triangles), ground_triangles=ground_count, water_triangles=water_count)
    if spawn is None:
        return summary
    buildings, count = building_meshes(read(files / "building_footprints_grid.json")["buildings"],
                                       origin, road, terrain, bounds)
    for (i, j), pieces in sorted(buildings.items()):
        meshes.append(as_mesh(f"BLDG_{i}_{j}", np.concatenate(pieces), origin, "BUILDINGS", facing_up=False))

    folder = staging / track
    (folder / "data").mkdir(parents=True)
    (folder / "ui").mkdir()
    track_config = ROOT / "track_config/data"
    for name in ("surfaces.ini", "lighting.ini"):
        shutil.copy2(track_config / name, folder / "data" / name)
    shutil.copy2(ROOT / "ATTRIBUTION.md", folder)
    (folder / "models.ini").write_text(f"[MODEL_0]\nFILE={track}.kn5\nPOSITION=0,0,0\nROTATION=0,0,0\n")
    nodes = game_nodes(spawn, origin)
    kn5 = folder / f"{track}.kn5"
    names = [(material, path.name) for material, path in textures.items()]
    export_arrays(kn5, meshes, names, [(path.name, path) for path in textures.values()],
                  nodes, root_name=track)
    checks = scan(kn5, require_spawns=False)
    for name, matrix in nodes[:3]:
        actual = checks["logical_nodes"][name]["matrix"]
        hit = support(actual[12:15], road_triangles)
        if not hit or not .02 <= hit["clearance_m"] <= .06 or not np.allclose(actual, matrix, atol=.001):
            raise RuntimeError(f"{region_id} invalid serialized spawn {name}")
    if not checks["passed"]:
        raise RuntimeError(f"{region_id} invalid KN5: {checks['errors']}")
    km = sum(line.intersection(bounds).length for _, line, _ in lines) / 1000
    title = "Kam Tin" if region_id == "HK_E822_N828" else region_id.removeprefix("HK_").replace("_", " ")
    save(folder / "ui/ui_track.json", {
        "name": f"Hong Kong 1:1 – {title}", "description": "Regional free roam for solo Practice. "
        "OpenStreetMap roads and simplified buildings on Lands Department terrain. "
        "Bridge decks, tunnels, finished scenery and current driving-test itineraries await authoring.",
        "tags": ["Hong Kong", "freeroam", "test"], "country": "Hong Kong", "city": title,
        "length": f"{km:.1f} km mapped road lines", "width": "Variable", "pitboxes": "1",
        "run": "Free roam", "author": "HK 1:1 Project", "version": "0.1-regional-base",
    })
    draw_map(folder, region, lines, spawn)
    summary.update(track=track, status="verified", road_line_km=round(km, 3), buildings=count,
                   spawn_epsg2326=spawn[0].tolist(), bytes=checks["file_bytes"],
                   sha256=checks["kn5_sha256"], mesh_nodes=checks["mesh_nodes"], triangles=checks["triangles"])
    save(folder / "hk_full_manifest.json", {"track": track, "files": {
        path.relative_to(folder).as_posix(): digest(path) for path in sorted(folder.rglob("*")) if path.is_file()}})
    return summary


def install(folder, destination):
    manifest_name = "hk_full_manifest.json"
    incoming = read(folder / manifest_name)
    if destination.exists():
        installed = read(destination / manifest_name)
        actual = {path.relative_to(destination).as_posix() for path in destination.rglob("*") if path.is_file()}
        if installed != incoming or actual != {*incoming["files"], manifest_name} or any(
                digest(destination / path) != value for path, value in incoming["files"].items()):
            raise RuntimeError(f"Existing track differs from this package: {destination}")
        return
    with TemporaryDirectory(dir=destination.parent, prefix=".hk_full_") as staging:
        copied = Path(staging) / destination.name
        shutil.copytree(folder, copied)
        if any(digest(copied / path) != value for path, value in incoming["files"].items()):
            raise RuntimeError(f"Copy hash mismatch: {destination}")
        copied.rename(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", action="append", help="Select a regional ID. Defaults to all regions.")
    parser.add_argument("--master", type=Path, default=MASTER, help="Hong Kong master directory.")
    parser.add_argument("--release", type=Path, default=RELEASE, help="Output regional release directory.")
    parser.add_argument("--install-root", type=Path, help="Assetto Corsa directory for verified new track IDs.")
    args = parser.parse_args()
    master = args.master
    release = args.release
    release.mkdir(parents=True, exist_ok=True)
    regions = read(master / "regions.json")["regions"]
    if args.region:
        unknown = set(args.region) - {region["id"] for region in regions}
        if unknown:
            parser.error(f"Unknown regions {sorted(unknown)}")
        regions = [region for region in regions if region["id"] in args.region]
    if args.install_root and (not (args.install_root / "acs.exe").is_file() or
                              not (args.install_root / "content/tracks").is_dir()):
        parser.error("An Assetto Corsa installation must contain acs.exe and content/tracks")
    tracks = release / "content/tracks"
    tracks.mkdir(parents=True, exist_ok=True)
    terrain = Terrain(master / "hk_terrain_5m.npz")
    centres = {row["id"]: row["approximate_location_epsg2326"] for row in
               read(master / "exam_route_name_candidates.json")["centres"]}
    results = []
    with TemporaryDirectory(dir=release, prefix=".build_") as temporary:
        staging = Path(temporary)
        textures = {}
        for material, color in COLORS.items():
            path = staging / f"hk_{material.lower()}.png"
            if material == "BUILDINGS":
                create_building_texture(path, color)
            else:
                rng = np.random.default_rng(7492)
                noise = rng.integers(-7, 8, (64, 64, 1))
                Image.fromarray(np.clip(noise + color, 0, 255).astype(np.uint8)).save(path)
            textures[material] = path
        for region in regions:
            row = build(region, terrain, centres, textures, staging, master=master)
            if row["status"] == "verified":
                folder = staging / row["track"]
                install(folder, tracks / folder.name)
                if args.install_root:
                    install(folder, args.install_root / "content/tracks" / folder.name)
                    row["installed"] = True
                shutil.rmtree(folder)
            results.append(row)
            print(f"{row['region']}  {row['status']}  {row.get('road_line_km', 0):.1f} km", flush=True)
    name = "selected_regions.json" if args.region else "coverage.json"
    save(release / name, {"regions": results, "scope": "Static verification. In-game Practice awaits testing."})


if __name__ == "__main__":
    main()
