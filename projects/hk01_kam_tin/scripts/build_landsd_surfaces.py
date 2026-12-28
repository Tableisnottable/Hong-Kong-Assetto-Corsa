"""Build photographed LandsD ground and joined road collision in the full-map frame."""
import argparse
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import struct
from tempfile import TemporaryDirectory
import time

import numpy as np
from PIL import Image
from scipy.ndimage import gaussian_filter, gaussian_filter1d
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import dijkstra
from scipy.spatial import cKDTree
import shapely as geo
from shapely.affinity import translate
from shapely.geometry import Polygon, box, mapping, shape

from build_hong_kong_tracks import MASTER, Terrain, structure_kind, structure_lines, surfaces
from collect_build_data import ROOT, digest
from kn5_test_writer import export_arrays, mesh_blob
from package_hong_kong_map import (Kn5, ORIGIN, publish, regional_inputs, surface_texture_updates,
                                    verify_manifest)
from prepare_building_review import ORIGIN as IMPORT_ORIGIN, model_primitives
from prepare_route_scenery import dds_mips
from research_quality_sources import save
from verify_track import scan


OUTPUT = ROOT / "gis/landsd_surfaces"
SOURCE_COLLAR_M = 4500.


class BoundaryGradeConflict(ValueError):
    def __init__(self, points):
        super().__init__("Regional boundary anchors exceed the road grade constraint")
        self.points = points


def road_transition_coverage(coverage, roads, terrain):
    """Move road joins away from steep coarse-terrain faces before fitting them."""
    original = coverage
    collar = original.buffer(SOURCE_COLLAR_M)
    road_band = roads.buffer(3.)
    offsets = np.array([[1, 0], [-1, 0], [0, 1], [0, -1]])
    for _ in range(250):
        crossing = road_band.intersection(coverage.boundary)
        points = geo.get_coordinates(geo.segmentize(crossing, 1.))
        if not len(points):
            return coverage
        probes = points[:, None] + offsets
        heights = terrain.height(probes.reshape(-1, 2)).reshape(-1, 4)
        grades = np.hypot(heights[:, 0] - heights[:, 1], heights[:, 2] - heights[:, 3]) / 2.
        if not np.isfinite(grades).all():
            raise ValueError("Road transition crosses missing regional terrain")
        bad = points[grades > .28]
        if not len(bad):
            return coverage
        coverage = geo.union_all([coverage, geo.union_all(geo.buffer(geo.points(bad), 15., quad_segs=4))],
                                 grid_size=.002)
        if not collar.covers(coverage):
            samples = bad[:10].round(2).tolist()
            raise ValueError(f"A road transition exceeds the {SOURCE_COLLAR_M:g} m source collar near "
                             f"{samples}; coverage bounds are {coverage.bounds}; "
                             f"source bounds are {original.bounds}")
    raise ValueError("Could not find supported moderate-grade regional road joins")


def native_dtm_height(terrain, xy):
    """Bilinear heights from the retained 5 m raster's pixel centres."""
    step = np.array([terrain.cell, -terrain.cell])
    origin = np.array([terrain.x, terrain.y])
    pixel = (np.atleast_2d(xy) - origin) / step
    lower = np.floor(pixel)
    u, v = (pixel - lower).T
    a, b, c, d = (terrain.grid(origin + (lower + offset) * step)
                  for offset in ([0, 0], [1, 0], [0, 1], [1, 1]))
    return a * (1-u) * (1-v) + b * u * (1-v) + c * (1-u) * v + d * u * v


def road_profile_samples(lines, terrain, sample_elevation=None):
    sample_elevation = sample_elevation or (lambda xy: native_dtm_height(terrain, xy))
    points, elevations = [], []
    for _, line, _ in lines:
        stations = np.linspace(0, line.length, max(2, int(np.ceil(line.length / 2.)) + 1))
        xy = geo.get_coordinates(geo.line_interpolate_point(line, stations))
        z = sample_elevation(xy)
        valid = np.isfinite(z)
        if not valid.all():
            raise ValueError("Detailed road profile crosses missing 5 m terrain data")
        z = gaussian_filter1d(z, max(.5, 4. / (stations[1] - stations[0])), mode="nearest")
        # Raster slopes beside retaining walls need a continuous vehicle profile.
        # Bound each direction to a 25% longitudinal grade before junction blending.
        change = np.diff(stations) * .25
        for i in range(1, len(z)):
            z[i] = np.clip(z[i], z[i-1] - change[i-1], z[i-1] + change[i-1])
        for i in range(len(z) - 2, -1, -1):
            z[i] = np.clip(z[i], z[i+1] - change[i], z[i+1] + change[i])
        points.append(xy)
        elevations.append(z)
    if not points:
        raise ValueError("No supported roads in the detailed source footprint")
    return cKDTree(np.concatenate(points)), np.concatenate(elevations)


class RoadHeightfield:
    """A shared 2 m road grid keeps clipped junctions and lane edges continuous."""

    def __init__(self, lines, terrain, coverage, roads, *, sample_elevation=None, anchor_to_terrain=True):
        tree, elevations = road_profile_samples(lines, terrain, sample_elevation)
        west, south, east, north = coverage.bounds
        self.origin = np.floor(np.array([west, south]) / 2.) * 2. - 2.
        x = np.arange(self.origin[0], east + 4., 2.)
        y = np.arange(self.origin[1], north + 4., 2.)
        xx, yy = np.meshgrid(x, y)
        xy = np.column_stack((xx.ravel(), yy.ravel()))
        # Road and ground blending use the grid up to 8 m outside the asphalt.
        # Allow another 3 m for interpolation and 17 m for the kernel diagonal.
        sample_band = roads.buffer(29.)
        geo.prepare(sample_band)
        sampled = geo.intersects_xy(sample_band, xy[:, 0], xy[:, 1])
        distance, indices = tree.query(xy[sampled], k=min(12, len(elevations)))
        if indices.ndim == 1:
            distance, indices = distance[:, None], indices[:, None]
        weights = 1. / (distance * distance + 9.)
        heights = np.zeros(len(xy))
        heights[sampled] = (elevations[indices] * weights).sum(axis=1) / weights.sum(axis=1)
        heights = gaussian_filter(heights.reshape(xx.shape), 1.5).ravel()
        # Include all corners of every 2 m cell touched by the road polygon.
        corridor = roads.buffer(4.)
        geo.prepare(corridor)
        selected = geo.intersects_xy(corridor, xy[:, 0], xy[:, 1])
        ids = np.full(xx.size, -1, dtype=int)
        ids[selected] = np.arange(int(selected.sum()))
        grid_ids = ids.reshape(xx.shape)
        graph_a, graph_b, costs = [], [], []
        for dr, dc in ((0, 1), (1, 0), (1, 1), (1, -1)):
            rows = slice(0, len(y) - dr)
            cols = slice(max(0, -dc), len(x) - max(0, dc))
            a = grid_ids[rows, cols].ravel()
            b = grid_ids[slice(dr, len(y)), slice(max(0, dc), len(x) - max(0, -dc))].ravel()
            valid = (a >= 0) & (b >= 0)
            graph_a.extend((a[valid], b[valid]))
            graph_b.extend((b[valid], a[valid]))
            costs.extend((np.full(int(valid.sum()), np.hypot(dr, dc) * 2. * .25),) * 2)
        count = int(selected.sum())
        a, b, cost = np.concatenate(graph_a), np.concatenate(graph_b), np.concatenate(costs)
        selected_z = heights[selected]

        def envelope(values, sources=None):
            sources = np.arange(count) if sources is None else sources
            values = values[sources]
            base = float(values.min())
            graph = coo_matrix((np.r_[cost, values - base],
                                (np.r_[a, np.full(len(sources), count)], np.r_[b, sources])),
                               shape=(count + 1, count + 1)).tocsr()
            return dijkstra(graph, directed=True, indices=count)[:count] + base

        heights[selected] = (envelope(selected_z) - envelope(-selected_z)) / 2.
        if anchor_to_terrain:
            boundary = coverage.boundary
            near_boundary = boundary.buffer(36.)
            geo.prepare(near_boundary)
            near = sampled & geo.intersects_xy(near_boundary, xy[:, 0], xy[:, 1])
            edge = np.full(len(xy), 35.)
            edge[near] = geo.distance(geo.points(xy[near]), boundary)
            blend = np.clip(edge / 35., 0., 1.)
            blend = blend * blend * (3 - 2 * blend)
            baseline = terrain.height(xy)
            heights = np.where(np.isfinite(baseline), baseline + (heights - baseline) * blend, heights)
            # Fix the regional joins while bounding gradients throughout the collar.
            # The aligned 2 m grid subdivides the existing 20 m terrain exactly.
            anchor_band = roads.buffer(3.)
            geo.prepare(anchor_band)
            selected_xy = xy[selected]
            anchors = np.flatnonzero((edge[selected] < 4.)
                                     & geo.intersects_xy(anchor_band, selected_xy[:, 0], selected_xy[:, 1]))
            if len(anchors):
                cost *= .32 / .25
                anchor_heights = baseline[selected]
                upper = envelope(anchor_heights, anchors)
                lower = -envelope(-anchor_heights, anchors)
                conflicts = lower[anchors] > upper[anchors] + .02
                if conflicts.any():
                    raise BoundaryGradeConflict(xy[selected][anchors[conflicts]])
                fitted = np.clip(heights[selected], lower, upper)
                heights[selected] = (envelope(fitted) - envelope(-fitted)) / 2.
        self.z = heights.reshape(xx.shape)
        lower = np.column_stack((xx[:-1, :-1].ravel(), yy[:-1, :-1].ravel()))
        # Every corner of a cell that intersects asphalt lies within 4 m of it.
        lower = lower[grid_ids[:-1, :-1].ravel() >= 0]
        corners = lower[:, None] + np.array([[0, 0], [2, 0], [2, 2], [0, 2]])
        points = corners[:, [[0, 1, 2], [0, 2, 3]]].reshape(-1, 3, 2)
        local = points - ORIGIN
        xyz = np.stack((local[:, :, 0], self.height(points.reshape(-1, 2)).reshape(-1, 3), -local[:, :, 1]), axis=2)
        self.triangles = np.concatenate((xyz, np.zeros_like(xyz), xyz[:, :, [0, 2]] / 3.), axis=2)

    def height(self, xy):
        pixel = (np.asarray(xy) - self.origin) / 2.
        lower = np.floor(pixel).astype(int)
        lower[:, 0] = np.clip(lower[:, 0], 0, self.z.shape[1] - 2)
        lower[:, 1] = np.clip(lower[:, 1], 0, self.z.shape[0] - 2)
        u, v = np.clip(pixel - lower, 0., 1.).T
        c, r = lower.T
        a, b, c_z, d = self.z[r, c], self.z[r, c+1], self.z[r+1, c], self.z[r+1, c+1]
        return np.where(u >= v, a * (1-u) + b * (u-v) + d * v,
                        a * (1-v) + d * u + c_z * (v-u))


def clip_attributes(triangles, polygon, *, inside):
    """Clip triangles in game X/Z, interpolating every vertex attribute at cuts."""
    triangles = np.asarray(triangles, dtype=float)
    if not len(triangles):
        return triangles
    if polygon.is_empty:
        return triangles[:0] if inside else triangles
    projected = triangles[:, :, [0, 2]]
    minx, miny, maxx, maxy = polygon.bounds
    near = ((projected[:, :, 0].max(axis=1) >= minx) & (projected[:, :, 0].min(axis=1) <= maxx)
            & (projected[:, :, 1].max(axis=1) >= miny) & (projected[:, :, 1].min(axis=1) <= maxy))
    if not near.any():
        return triangles[:0] if inside else triangles
    candidates = triangles[near]
    polygons = geo.polygons(projected[near])
    geo.prepare(polygon)
    intersects = geo.intersects(polygon, polygons)
    covered = geo.covers(polygon, polygons)
    kept_parts = []
    if not inside and (~near).any():
        kept_parts.append(triangles[~near])
    untouched = candidates[covered if inside else ~intersects]
    if len(untouched):
        kept_parts.append(untouched)
    partial = intersects & ~covered & (geo.area(polygons) > 1e-10)
    originals = candidates[partial]
    if not len(originals):
        return np.concatenate(kept_parts) if kept_parts else triangles[:0]
    fragments = (geo.intersection(polygons[partial], polygon) if inside
                 else geo.difference(polygons[partial], polygon))
    pieces, parent = geo.get_parts(geo.constrained_delaunay_triangles(fragments), return_index=True)
    if not len(pieces):
        return np.concatenate(kept_parts) if kept_parts else triangles[:0]
    xy = geo.get_coordinates(pieces).reshape(-1, 4, 2)[:, :3]
    source = originals[parent]
    a = source[:, 0, [0, 2]]
    edges = np.stack((source[:, 1, [0, 2]] - a, source[:, 2, [0, 2]] - a), axis=2)
    weights = np.linalg.solve(edges, (xy - a[:, None]).transpose(0, 2, 1)).transpose(0, 2, 1)
    result = (source[:, :1] + weights[:, :, :1] * (source[:, 1:2] - source[:, :1])
              + weights[:, :, 1:] * (source[:, 2:3] - source[:, :1]))
    original_cross = np.cross(source[:, 1, :3] - source[:, 0, :3], source[:, 2, :3] - source[:, 0, :3])
    result_cross = np.cross(result[:, 1, :3] - result[:, 0, :3], result[:, 2, :3] - result[:, 0, :3])
    flip = (original_cross * result_cross).sum(axis=1) < 0
    result[flip] = result[flip][:, [0, 2, 1]]
    kept_parts.append(result)
    return np.concatenate(kept_parts)


def crop_regional_surfaces(model, global_mask, offset, *, inside=False):
    """Keep road, ground and water triangles on one side of a map footprint."""
    mask = translate(global_mask, xoff=-float(offset[0]), yoff=-float(offset[2]))
    children = []
    changed = 0
    for node in model.root.children:
        if node.kind != 2 or not node.name.startswith(("1ROAD", "1GRASS", "WATER")):
            children.append(node)
            continue
        count_offset = node.vertex_offset + node.vertex_count * node.vertex_stride
        indices = np.frombuffer(node.payload, dtype="<u2", count=node.index_count,
                                offset=count_offset + 4).reshape(-1, 3)
        attributes = node.vertices[:, :8][indices]
        polygons = geo.polygons(attributes[:, :, [0, 2]])
        if not geo.intersects(polygons, mask).any():
            if not inside:
                children.append(node)
            continue
        clipped = clip_attributes(attributes, mask, inside=inside).astype("<f4")
        if len(clipped):
            xyz = clipped[:, :, :3].astype(float)
            areas = np.linalg.norm(np.cross(xyz[:, 1] - xyz[:, 0], xyz[:, 2] - xyz[:, 0]), axis=1)
            clipped = clipped[areas >= 2e-8]
        changed += 1
        cast, visible, _ = struct.unpack_from("3B", node.payload)
        lodout = struct.unpack_from("<f", node.payload, len(node.payload) - 21)[0]
        for start in range(0, len(clipped), 5000):
            part = clipped[start:start + 5000].reshape(-1, 8)
            faces = np.arange(len(part), dtype=np.int32).reshape(-1, 3)
            name = f"{node.name}_LANDSD_CUT_{start // 5000}"
            blob = mesh_blob(name, part, faces, node.material_id, bool(cast), bool(visible), lodout)
            # A serialized static node has kind, length-prefixed name, child count and active byte.
            payload = bytearray(blob[13 + len(name.encode("utf-8")):])
            vertex_count = struct.unpack_from("<I", payload, 3)[0]
            index_count = struct.unpack_from("<I", payload, 7 + vertex_count * 44)[0]
            children.append(replace(node, name=name, payload=payload, vertex_count=vertex_count,
                                    vertex_offset=7, index_count=index_count, children=[]))
    model.root.children = children
    return changed


def clip_collision_triangles(triangles, mask):
    """Clip road collision to a cluster's exclusive replacement footprint."""
    attributes = np.zeros((len(triangles), 3, 8), dtype=float)
    attributes[:, :, :3] = triangles
    clipped = clip_attributes(attributes, mask, inside=True)
    return clipped[:, :, :3].astype(float)


def triangle_mesh(name, attributes, material, lodout=8000.):
    attributes = np.asarray(attributes, dtype="<f4").reshape(-1, 8)
    faces = np.arange(len(attributes), dtype=np.int32).reshape(-1, 3)
    xyz = attributes[faces, :3].astype(float)
    normals = np.cross(xyz[:, 1] - xyz[:, 0], xyz[:, 2] - xyz[:, 0])
    flip = normals[:, 1] < 0
    faces[flip] = faces[flip][:, [0, 2, 1]]
    normals[flip] *= -1
    lengths = np.linalg.norm(normals, axis=1)
    valid = lengths > 2e-8
    if name.startswith("1ROAD"):
        # Float32 clipping can collapse a projected sliver into a vertical face.
        valid &= normals[:, 1] > 1e-6
    faces = faces[valid]
    attributes[faces.ravel(), 3:6] = np.repeat(normals[valid] / lengths[valid, None], 3, axis=0)
    return name, attributes, faces, material, False, True, lodout


def road_triangle_mesh(name, paved, profile):
    """Fit elevations at the exact float32 positions the game will receive."""
    paved = np.asarray(paved, dtype="<f4")
    xy = paved[:, :, [0, 2]].reshape(-1, 2).astype(float) * [1, -1] + ORIGIN
    paved.reshape(-1, 8)[:, 1] = profile.height(xy)
    return triangle_mesh(name, paved, "ASPHALT")


def connected_tile_clusters(tiles, tolerance=.05):
    """Group adjacent LandsD sheets without bridging separate districts."""
    remaining = [(tile, Polygon(tile["bounds_epsg2326"])) for tile in tiles]
    clusters = []
    while remaining:
        cluster = [remaining.pop(0)]
        changed = True
        while changed:
            changed = False
            for candidate in remaining[:]:
                if any(candidate[1].distance(member[1]) <= tolerance for member in cluster):
                    cluster.append(candidate)
                    remaining.remove(candidate)
                    changed = True
        clusters.append([tile for tile, _ in cluster])
    return clusters


def save_cluster_checkpoint(output, checkpoint_dir, *, cluster_name, sheet, tile_index, tile_count,
                            summary=None):
    """Keep a durable copy after each completed survey tile and finished cluster."""
    if checkpoint_dir is None:
        return
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    snapshot = checkpoint_dir / cluster_name
    staging = checkpoint_dir / f".{cluster_name}_staging"
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(output, staging)
    save(staging / "checkpoint.json", {
        "cluster": cluster_name,
        "status": "cluster_complete" if summary is not None else "in_progress",
        "last_completed_sheet": sheet,
        "completed_tiles": tile_index,
        "tile_count": tile_count,
        "source_folder": str(output),
        "saved_at_utc": datetime.now(timezone.utc).isoformat(),
    })
    if summary is not None:
        save(staging / "summary.json", summary)
        save(staging / "hk_full_manifest.json", {"track": cluster_name, "files": {
            p.relative_to(staging).as_posix(): digest(p) for p in sorted(staging.rglob("*")) if p.is_file()}})
    backup = checkpoint_dir / f".{cluster_name}_previous"
    for attempt in range(8):
        try:
            if backup.exists():
                shutil.rmtree(backup)
            if snapshot.exists():
                snapshot.rename(backup)
            try:
                staging.rename(snapshot)
            except Exception:
                if backup.exists() and not snapshot.exists():
                    backup.rename(snapshot)
                raise
            if backup.exists():
                shutil.rmtree(backup)
            break
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(.5 * (attempt + 1))


def reuse_checkpoint_cluster(source, rows, output, tiles, cluster_name, checkpoint_dir):
    """Reuse a finished cluster snapshot when every input and output hash matches."""
    if checkpoint_dir is None:
        return None
    snapshot = checkpoint_dir / cluster_name
    summary_path = snapshot / "summary.json"
    manifest_path = snapshot / "hk_full_manifest.json"
    if not summary_path.is_file() or not manifest_path.is_file():
        return None
    try:
        manifest = verify_manifest(snapshot)
    except (ValueError, OSError, KeyError):
        return None
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    if summary.get("road_profile") != "Smoothed 5 m LandsD DTM centreline profiles for at-grade roads only":
        return None
    surface_tiles = [model for model in summary["models"] if model["sheet"] != "transition_collar"]
    if {model["sheet"] for model in surface_tiles} != {tile["sheet"] for tile in tiles}:
        return None
    source_tiles = {tile["sheet"]: tile for tile in tiles}
    for model in surface_tiles:
        tile = source_tiles[model["sheet"]]
        if tile["archive_sha256"] != model["archive_sha256"]:
            return None
        for name, checksum in model["source_hashes"].items():
            paths = list((ROOT / tile["folder"]).rglob(name))
            if len(paths) != 1 or digest(paths[0]) != checksum:
                return None
    sources = {row["id"]: row for row in rows}
    if any(region not in sources or digest(sources[region]["model"]) != checksum
           for region, checksum in summary["affected_regions"].items()):
        return None
    for model in summary["models"]:
        path = snapshot / model["model"]
        if (not path.is_file() or digest(path) != model["sha256"]
                or not scan(path, require_spawns=False)["passed"]):
            return None
    if not (snapshot / "road_collision.npz").is_file():
        return None
    output.mkdir()
    for name in manifest["files"]:
        path = snapshot / name
        if path.suffix in {".kn5", ".dds", ".npz"}:
            shutil.copy2(path, output / path.name)
    print(f"Reused verified checkpoint {cluster_name} ({', '.join(tile['sheet'] for tile in tiles)})", flush=True)
    return summary


def build_cluster(source, rows, output, tiles, cluster_name, checkpoint_dir=None, master=MASTER):
    output.mkdir()
    prepared = json.loads((source / "prepared_sources.json").read_text(encoding="utf-8"))
    extents = [Polygon(tile["bounds_epsg2326"]) for tile in tiles]
    source_coverage = geo.union_all(extents, grid_size=.002)
    terrain = Terrain(master / "hk_terrain_5m.npz")
    search = source_coverage.buffer(SOURCE_COLLAR_M + 40.).envelope
    available = [row for row in rows if box(*row["bounds"]).intersects(search)]
    road_shapes, road_lines, elevated_lines = [], [], []
    for row in available:
        region_id = row["id"].replace("hk_full_", "HK_").upper()
        data = json.loads((master / "regions" / region_id / "roads_grid.json").read_text(encoding="utf-8"))
        region = box(*row["bounds"])
        road, lines, _ = surfaces(data["roads"], region)
        structures, _ = structure_lines(data["roads"], region)
        road_shapes.append(road)
        road_lines.extend(item for item in lines if item[1].intersects(search))
        elevated_lines.extend(item for item in structures if item[1].intersects(search))
    all_roads = geo.union_all(road_shapes).intersection(search)
    coverage = road_transition_coverage(source_coverage, all_roads, terrain)
    for attempt in range(20):
        profile_area = coverage.buffer(40.)
        roads = all_roads.intersection(profile_area)
        geo.prepare(profile_area)
        lines = [item for item in road_lines if profile_area.intersects(item[1])]
        try:
            profile = RoadHeightfield(lines, terrain, coverage, roads)
            break
        except BoundaryGradeConflict as error:
            print(f"Extending {len(error.points)} conflicting road-join anchors, pass {attempt + 1}", flush=True)
            coverage = geo.union_all([coverage, geo.union_all(geo.buffer(geo.points(error.points), 15., quad_segs=4))],
                                     grid_size=.002)
            coverage = road_transition_coverage(coverage, all_roads, terrain)
            if not source_coverage.buffer(SOURCE_COLLAR_M).covers(coverage):
                raise ValueError("Road anchor conflicts extend beyond the source collar") from error
    else:
        raise ValueError("Road boundary height constraints still conflict after collar expansion")
    affected = [row for row in available if box(*row["bounds"]).intersects(coverage)]
    global_mask = geo.transform(coverage, lambda xy: (xy - ORIGIN) * [1, -1])
    source_mask = geo.transform(source_coverage, lambda xy: (xy - ORIGIN) * [1, -1])
    global_roads = geo.transform(roads, lambda xy: (xy - ORIGIN) * [1, -1])
    asphalt = output / f"{cluster_name}_hk_asphalt.dds"
    asphalt.write_bytes(surface_texture_updates()["hk_asphalt.dds"])
    source_boundary = source_coverage.boundary
    global_boundary = global_mask.boundary
    geo.prepare(source_boundary)
    geo.prepare(global_boundary)
    road_triangles = []
    models = []
    for tile_index, tile in enumerate(tiles, start=1):
        folder = ROOT / tile["folder"]
        paths = sorted(folder.glob("TERRAIN*/*/*.gltf"))
        if len(paths) != 1:
            raise ValueError(f"Expected one native terrain model in {folder}")
        path = paths[0]
        tile_poly = geo.Polygon(tile["bounds_epsg2326"])
        mask = geo.transform(tile_poly, lambda pts: (pts - ORIGIN) * [1, -1])
        local_all_roads = geo.intersection(all_roads, tile_poly.buffer(10.))
        local_global_roads = geo.intersection(global_roads, mask.buffer(1.))
        geo.prepare(local_all_roads)
        meshes, materials, textures = [], [("ASPHALT", asphalt.name)], [(asphalt.name, asphalt)]
        source_hashes = {path.name: digest(path)}
        for index, part in enumerate(model_primitives(path)):
            vertices = part["vertices"] + IMPORT_ORIGIN
            xy = vertices[:, :2]
            baseline = terrain.height(xy)
            distance = geo.distance(geo.points(xy), source_boundary)
            weight = np.clip(distance / 35., 0., 1.)
            weight = weight * weight * (3 - 2 * weight)
            vertices[:, 2] = np.where(np.isfinite(baseline), baseline + (vertices[:, 2] - baseline) * weight,
                                      vertices[:, 2])
            fitted = profile.height(xy)
            margin = (geo.distance(geo.points(xy), local_all_roads)
                      if not local_all_roads.is_empty else np.full(len(xy), np.inf))
            roadside_blend = np.clip(1. - margin / 8., 0., 1.)
            roadside_blend = roadside_blend * roadside_blend * (3 - 2 * roadside_blend)
            vertices[:, 2] += (fitted - vertices[:, 2]) * roadside_blend
            local = (vertices - np.r_[ORIGIN, 0.])[:, [0, 2, 1]] * [1, 1, -1]
            attributes = np.column_stack((local, np.zeros_like(local), part["uv"] * [1, -1] + [0, 1]))
            native = attributes[part["faces"]]
            finite_faces = np.isfinite(native).all(axis=(1, 2))
            if not finite_faces.all():
                print(f"Dropped {int((~finite_faces).sum())} source terrain face(s) with non-finite attributes "
                      f"in {tile['sheet']} part {index}", flush=True)
                native = native[finite_faces]
            native = clip_attributes(native, mask, inside=True)
            # Force every perimeter vertex onto the adjoining regional surface.
            points = native[:, :, [0, 2]].reshape(-1, 2)
            edge = geo.distance(geo.points(points), global_boundary) < .005
            heights = terrain.height(points * [1, -1] + ORIGIN)
            flat = native.reshape(-1, 8)
            flat[edge & np.isfinite(heights), 1] = heights[edge & np.isfinite(heights)]
            paved = clip_attributes(clip_attributes(profile.triangles, mask, inside=True), local_global_roads, inside=True)
            ground = clip_attributes(native, local_global_roads, inside=False)
            ground_xy = ground[:, :, [0, 2]].reshape(-1, 2) * [1, -1] + ORIGIN
            kerb_edge = (geo.distance(geo.points(ground_xy), local_all_roads) < .005
                         if not local_all_roads.is_empty else np.zeros(len(ground_xy), dtype=bool))
            ground.reshape(-1, 8)[kerb_edge, 1] = profile.height(ground_xy[kerb_edge])
            paved[:, :, 6:8] = paved[:, :, [0, 2]] / 3.
            road_mesh = road_triangle_mesh(f"1ROAD_LANDSD_{tile['sheet']}_{index}", paved, profile)
            meshes.append(road_mesh)
            road_triangles.append(road_mesh[1][road_mesh[2], :3].astype(float))
            texture = output / f"{cluster_name}_terrain_{tile['sheet']}_{index}.dds"
            previous_limit = Image.MAX_IMAGE_PIXELS
            Image.MAX_IMAGE_PIXELS = 512_000_000
            try:
                with Image.open(part["image"]) as image:
                    image = image.convert("RGB").resize((2048, 2048), Image.Resampling.LANCZOS)
                    dds_mips(image, texture)
            finally:
                Image.MAX_IMAGE_PIXELS = previous_limit
            source_hashes[part["image"].name] = digest(part["image"])
            material = f"LANDSD_GROUND_{tile['sheet']}_{index}"
            materials.append((material, texture.name))
            textures.append((texture.name, texture))
            meshes.append(triangle_mesh(f"1GRASS_LANDSD_{tile['sheet']}_{index}", ground, material))
        model_path = output / f"{cluster_name}_landsd_surface_{tile['sheet']}.kn5"
        export_arrays(model_path, meshes, materials, textures, [], root_name="LANDSD_" + tile["sheet"])
        checks = scan(model_path, require_spawns=False)
        if not checks["passed"]:
            raise ValueError(checks["errors"])
        models.append({"model": model_path.name, "sha256": digest(model_path), "bytes": model_path.stat().st_size,
                       "triangles": checks["triangles"], "mesh_nodes": checks["mesh_nodes"],
                       "sheet": tile["sheet"], "archive_sha256": tile["archive_sha256"],
                       "source_hashes": source_hashes})
        print(f"Verified detailed road/ground {tile['sheet']}: {checks['triangles']} triangles", flush=True)
        save_cluster_checkpoint(output, checkpoint_dir, cluster_name=cluster_name,
                                sheet=tile["sheet"], tile_index=tile_index, tile_count=len(tiles))
    extension = global_mask.difference(source_mask)
    if not extension.is_empty:
        paved = clip_attributes(clip_attributes(profile.triangles, extension, inside=True), global_roads, inside=True)
        road_mesh = road_triangle_mesh("1ROAD_LANDSD_TRANSITIONS", paved, profile)
        road_triangles.append(road_mesh[1][road_mesh[2], :3].astype(float))
        west, south, east, north = coverage.bounds
        xx, yy = np.meshgrid(np.arange(np.floor(west / 20.) * 20., east + 20., 20.),
                             np.arange(np.floor(south / 20.) * 20., north + 20., 20.))
        lower = np.column_stack((xx[:-1, :-1].ravel(), yy[:-1, :-1].ravel()))
        corners = lower[:, None] + np.array([[0, 0], [20, 0], [20, 20], [0, 20]])
        xy = corners[:, [[0, 1, 2], [0, 2, 3]]].reshape(-1, 2)
        z = terrain.height(xy)
        distance = geo.distance(geo.points(xy), roads)
        weight = np.clip(1. - distance / 8., 0., 1.)
        weight = weight * weight * (3 - 2 * weight)
        z += (profile.height(xy) - z) * weight
        local = (xy - ORIGIN) * [1, -1]
        xyz = np.column_stack((local[:, 0], z, local[:, 1]))
        attributes = np.column_stack((xyz, np.zeros_like(xyz), local / 15.)).reshape(-1, 3, 8)
        ground = clip_attributes(clip_attributes(attributes, extension, inside=True), global_roads, inside=False)
        points = ground[:, :, [0, 2]].reshape(-1, 2)
        xy = points * [1, -1] + ORIGIN
        kerb = geo.distance(geo.points(xy), all_roads) < .005
        ground.reshape(-1, 8)[kerb, 1] = profile.height(xy[kerb])
        perimeter = geo.distance(geo.points(points), global_mask.boundary) < .005
        ground.reshape(-1, 8)[perimeter, 1] = terrain.height(xy[perimeter])
        ground_texture = output / f"{cluster_name}_hk_ground.dds"
        ground_texture.write_bytes(surface_texture_updates()["hk_ground.dds"])
        model_path = output / f"{cluster_name}_landsd_surface_transitions.kn5"
        export_arrays(model_path, [road_mesh, triangle_mesh("1GRASS_LANDSD_TRANSITIONS", ground, "GROUND")],
                      [("ASPHALT", asphalt.name), ("GROUND", ground_texture.name)],
                      [(asphalt.name, asphalt), (ground_texture.name, ground_texture)], [], root_name="LANDSD_TRANSITIONS")
        checks = scan(model_path, require_spawns=False)
        if not checks["passed"]:
            raise ValueError(checks["errors"])
        models.append({"model": model_path.name, "sha256": digest(model_path), "bytes": model_path.stat().st_size,
                       "triangles": checks["triangles"], "mesh_nodes": checks["mesh_nodes"], "sheet": "transition_collar"})
        print(f"Verified extended road joins: {checks['triangles']} triangles", flush=True)
    road_triangles = np.concatenate(road_triangles)
    np.savez_compressed(output / "road_collision.npz", triangles=road_triangles)
    structure_ids = {}
    for row, _, _ in elevated_lines:
        kind = structure_kind(row)
        identity = ":".join(str(row.get(key, "")) for key in ("osm_id", "part", "regional_part"))
        structure_ids.setdefault(kind, set()).add(identity)
    unresolved_structures = {kind: sorted(identities) for kind, identities in structure_ids.items()}
    summary = {"origin_epsg2326": ORIGIN.tolist(), "replacement_mask_game_xz": mapping(global_mask),
               "source_mask_game_xz": mapping(source_mask),
               "transition_collar_area_m2": float(coverage.area - source_coverage.area),
               "affected_regions": {row["id"]: digest(row["model"]) for row in affected}, "models": models,
               "road_triangles": len(road_triangles), "transition_width_m": 35,
               "road_profile": "Smoothed 5 m LandsD DTM centreline profiles for at-grade roads only",
               "unresolved_grade_separated_source_parts": unresolved_structures,
               "unresolved_grade_separated_segments": {kind: len(identities)
                                                        for kind, identities in unresolved_structures.items()},
               "transition_collar_limit_m": SOURCE_COLLAR_M,
               "runtime_test": "pending in-game driving"}
    save_cluster_checkpoint(output, checkpoint_dir, cluster_name=cluster_name,
                            sheet=tiles[-1]["sheet"], tile_index=len(tiles), tile_count=len(tiles),
                            summary=summary)
    return summary


def reuse_verified_surface_cluster(source, rows, output, tiles):
    """Reuse the checked Kowloon surface package when all source hashes still match."""
    existing = ROOT / "gis/landsd_surfaces"
    if not (existing / "prepared.json").is_file():
        return None
    verify_manifest(existing)
    prepared = json.loads((existing / "prepared.json").read_text(encoding="utf-8"))
    if prepared.get("road_profile") not in {
            "Smoothed 5 m LandsD DTM centreline profiles, blended at junctions and source edges",
            "Smoothed 5 m LandsD DTM centreline profiles for at-grade roads only"}:
        return None
    surface_tiles = [model for model in prepared["models"] if model["sheet"] != "transition_collar"]
    if {model["sheet"] for model in surface_tiles} != {tile["sheet"] for tile in tiles}:
        return None
    source_tiles = {tile["sheet"]: tile for tile in
                    json.loads((source / "prepared_sources.json").read_text(encoding="utf-8"))["tiles"]}
    for model in surface_tiles:
        tile = source_tiles[model["sheet"]]
        if tile["archive_sha256"] != model["archive_sha256"]:
            return None
        for name, checksum in model["source_hashes"].items():
            paths = list((ROOT / tile["folder"]).rglob(name))
            if len(paths) != 1 or digest(paths[0]) != checksum:
                return None
    sources = {row["id"]: row for row in rows}
    if any(region not in sources or digest(sources[region]["model"]) != checksum
           for region, checksum in prepared["affected_regions"].items()):
        return None
    for model in prepared["models"]:
        path = existing / model["model"]
        if digest(path) != model["sha256"] or not scan(path, require_spawns=False)["passed"]:
            return None
    unresolved = {}
    for region in prepared["affected_regions"]:
        region_id = region.replace("hk_full_", "HK_").upper()
        roads_path = MASTER / "regions" / region_id / "roads_grid.json"
        records = json.loads(roads_path.read_text(encoding="utf-8"))["roads"]
        lines, _ = structure_lines(records, geo.union_all([Polygon(tile["bounds_epsg2326"]) for tile in tiles]))
        for row, _, _ in lines:
            kind = structure_kind(row)
            identity = ":".join(str(row.get(key, "")) for key in ("osm_id", "part", "regional_part"))
            unresolved.setdefault(kind, set()).add(identity)
    prepared["unresolved_grade_separated_source_parts"] = {
        kind: sorted(identities) for kind, identities in unresolved.items()}
    prepared["unresolved_grade_separated_segments"] = {
        kind: len(identities) for kind, identities in unresolved.items()}
    output.mkdir()
    for name in verify_manifest(existing)["files"]:
        path = existing / name
        if path.suffix in {".kn5", ".dds", ".npz"}:
            shutil.copy2(path, output / path.name)
    print("Reused verified detailed Kowloon surface cluster", flush=True)
    return prepared


def build(source, rows, output, checkpoint_dir=None, master=MASTER):
    """Build each connected survey-sheet cluster and combine the map references."""
    output.mkdir()
    prepared = json.loads((source / "prepared_sources.json").read_text(encoding="utf-8"))
    clusters = connected_tile_clusters(prepared["tiles"])
    temporary = output / ".clusters"
    temporary.mkdir()
    summaries = []
    for index, tiles in enumerate(clusters, start=1):
        name = f"cluster_{index:02d}"
        folder = temporary / name
        summary = reuse_checkpoint_cluster(source, rows, folder, tiles, name, checkpoint_dir)
        if summary is None and index == 1:
            summary = reuse_verified_surface_cluster(source, rows, folder, tiles)
        if summary is None:
            summary = build_cluster(source, rows, folder, tiles, name, checkpoint_dir, master=master)
        summaries.append((folder, summary))
        print(f"Built LandsD cluster {index}/{len(clusters)} ({', '.join(tile['sheet'] for tile in tiles)})", flush=True)

    masks, source_masks, collisions = [], [], []
    occupied = geo.GeometryCollection()
    affected, models = {}, []
    structure_parts = {}
    for folder, summary in summaries:
        proposed_mask = shape(summary["replacement_mask_game_xz"])
        if occupied.is_empty or not proposed_mask.intersects(occupied):
            mask = proposed_mask
            for model in summary["models"]:
                path = folder / model["model"]
                checks = scan(path, require_spawns=False)
                if not checks["passed"] or not checks["physical_mesh_hashes"]:
                    raise ValueError(f"Detailed surface failed verification: {model['model']}: "
                                     f"{checks['errors']}")
                model["sha256"] = digest(path)
                model["bytes"] = path.stat().st_size
                model["triangles"] = checks["triangles"]
                model["mesh_nodes"] = checks["mesh_nodes"]
            with np.load(folder / "road_collision.npz") as data:
                collision = data["triangles"].copy()
        else:
            mask = proposed_mask.difference(occupied)
            if mask.is_empty or mask.area <= .01:
                raise ValueError("A detailed surface cluster has no exclusive replacement area")
            for model in summary["models"]:
                path = folder / model["model"]
                kn5 = Kn5(path)
                crop_regional_surfaces(kn5, mask, np.zeros(3), inside=True)
                kn5.write(path)
                checks = scan(path, require_spawns=False)
                if not checks["passed"] or not checks["physical_mesh_hashes"]:
                    raise ValueError(f"Exclusive detailed surface failed verification: {model['model']}: "
                                     f"{checks['errors']}")
                model["sha256"] = digest(path)
                model["bytes"] = path.stat().st_size
                model["triangles"] = checks["triangles"]
                model["mesh_nodes"] = checks["mesh_nodes"]
            with np.load(folder / "road_collision.npz") as data:
                collision = clip_collision_triangles(data["triangles"], mask)
        if not len(collision):
            raise ValueError("An exclusive detailed surface has no road collision")
        np.savez_compressed(folder / "road_collision.npz", triangles=collision)
        masks.append(mask)
        occupied = geo.union_all([occupied, mask])
        source_masks.append(shape(summary["source_mask_game_xz"]))
        affected.update(summary["affected_regions"])
        models.extend(summary["models"])
        for key, identities in summary.get("unresolved_grade_separated_source_parts", {}).items():
            structure_parts.setdefault(key, set()).update(identities)
        collisions.append(collision)
        for path in folder.iterdir():
            if path.suffix in {".kn5", ".dds"}:
                shutil.move(str(path), output / path.name)
    shutil.rmtree(temporary)

    road_triangles = np.concatenate(collisions)
    np.savez_compressed(output / "road_collision.npz", triangles=road_triangles)
    summary = {"origin_epsg2326": ORIGIN.tolist(),
               "replacement_mask_game_xz": mapping(geo.union_all(masks)),
               "source_mask_game_xz": mapping(geo.union_all(source_masks)),
               "transition_collar_area_m2": float(occupied.area - geo.union_all(source_masks).area),
               "affected_regions": affected,
               "models": models, "road_triangles": len(road_triangles), "transition_width_m": 35,
               "road_profile": "Smoothed 5 m LandsD DTM centreline profiles for at-grade roads only",
               "unresolved_grade_separated_source_parts": {
                   kind: sorted(identities) for kind, identities in structure_parts.items()},
               "unresolved_grade_separated_segments": {
                   kind: len(identities) for kind, identities in structure_parts.items()},
               "transition_collar_limit_m": SOURCE_COLLAR_M,
               "cluster_count": len(clusters),
               "clusters": [[tile["sheet"] for tile in cluster] for cluster in clusters],
               "runtime_test": "pending in-game driving"}
    save(output / "prepared.json", summary)
    save(output / "hk_full_manifest.json", {"track": "landsd_surfaces", "files": {
        p.relative_to(output).as_posix(): digest(p) for p in sorted(output.rglob("*")) if p.is_file()}})
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT / "source/full_map_visualisation")
    parser.add_argument("--source-root", type=Path, default=ROOT / "release_full_hk/content/tracks")
    parser.add_argument("--master", type=Path, default=MASTER)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--checkpoint-dir", type=Path,
                        help="Durable folder for completed survey-tile snapshots")
    args = parser.parse_args()
    rows = regional_inputs(args.source_root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    checkpoint_dir = args.checkpoint_dir or args.output.parent / ("." + args.output.name + "_checkpoints")
    with TemporaryDirectory(dir=args.output.parent, prefix=".landsd_surfaces_") as temporary:
        staged = Path(temporary) / "surfaces"
        summary = build(args.source, rows, staged, checkpoint_dir, master=args.master)
        publish(staged, args.output)
    print(json.dumps({key: value for key, value in summary.items()
                      if key not in {"models", "replacement_mask_game_xz", "source_mask_game_xz"}}, indent=2))


if __name__ == "__main__":
    main()
