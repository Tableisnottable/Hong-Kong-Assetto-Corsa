"""Locate installed scenery within the driving envelope of the Argyle flyover."""
import argparse
import json
from pathlib import Path

import numpy as np
import shapely as geo
from shapely.geometry import MultiPoint

from build_landsd_surfaces import clip_attributes
from clear_argyle_deck import CANDIDATE, Deck, load_deck
from collect_build_data import ROOT, digest
from package_hong_kong_map import Kn5, ORIGIN
from refit_argyle_ground import static_faces
from research_quality_sources import save


def wheel_corridor(candidate):
    """Use the drive probe cross sections to bound the sides of the review."""
    deck = load_deck(candidate)
    strips = []
    with np.load(candidate / "clearance_probes.npz") as data:
        for key in sorted(data.files):
            if not key.endswith("_xy_epsg2326"):
                continue
            xy = (data[key] - ORIGIN) * [1., -1.]
            left, right = xy[:, 0], xy[:, -1]
            strips.append(geo.polygons(np.stack((left[:-1], right[:-1], right[1:], left[1:]), axis=1)))
    polygon = geo.union_all(geo.make_valid(np.concatenate(strips)), grid_size=.001)
    attributes = np.pad(deck.triangles, ((0, 0), (0, 0), (0, 5)))
    triangles = clip_attributes(attributes, polygon, inside=True)[:, :, :3]
    return Deck(triangles[geo.area(geo.polygons(triangles[:, :, [0, 2]])) > 1e-8])


def clip_halfspace(polygon, distance):
    """Clip a 3D polygon against a plane with positive distance on the inside."""
    previous = np.roll(polygon, 1, axis=0)
    previous_distance = np.roll(distance, 1)
    points = []
    for a, b, da, db in zip(previous, polygon, previous_distance, distance):
        if (da >= 0.) != (db >= 0.):
            points.append(a + (b - a) * (da / (da - db)))
        if db >= 0.:
            points.append(b)
    return np.asarray(points).reshape(-1, 3)


def clip_envelope(face, corridor, index, bottom, top):
    """Intersect the actual 3D face with one inclined road-envelope prism."""
    polygon = face
    rim = corridor.triangles[index][:, [0, 2]]
    edges = np.roll(rim, -1, axis=0) - rim
    sign = np.sign(edges[0, 0] * edges[1, 1] - edges[0, 1] * edges[1, 0])
    for point, (dx, dz) in zip(rim, edges):
        polygon = clip_halfspace(polygon, sign * (dx * (polygon[:, 2] - point[1])
                                                  - dz * (polygon[:, 0] - point[0])))
    above = polygon[:, 1] - corridor.elevations(index, polygon[:, [0, 2]])
    polygon = clip_halfspace(polygon, above - bottom)
    above = polygon[:, 1] - corridor.elevations(index, polygon[:, [0, 2]])
    return clip_halfspace(polygon, top - above)


def envelope_hits(triangles, corridor, bottom, top):
    lo, hi = triangles.min(axis=1), triangles.max(axis=1)
    lower, upper = corridor.triangles.min(axis=(0, 1)), corridor.triangles.max(axis=(0, 1))
    candidates = np.flatnonzero((lo[:, 0] <= upper[0]) & (hi[:, 0] >= lower[0])
                               & (lo[:, 2] <= upper[2]) & (hi[:, 2] >= lower[2])
                               & (lo[:, 1] <= upper[1] + top) & (hi[:, 1] >= lower[1] + bottom))
    for face_id in candidates:
        face = triangles[face_id].astype(float)
        # A projected vertical face is a line. Keep it in the spatial query.
        footprint = MultiPoint(face[:, [0, 2]]).convex_hull
        for deck_id in corridor.tree.query(footprint, predicate="intersects"):
            levels = corridor.triangles[deck_id, :, 1]
            if lo[face_id, 1] > levels.max() + top or hi[face_id, 1] < levels.min() + bottom:
                continue
            piece = clip_envelope(face, corridor, deck_id, bottom, top)
            if len(piece) < 3:
                continue
            area = np.linalg.norm(np.cross(piece[1:-1] - piece[0], piece[2:] - piece[0]), axis=1).sum() / 2.
            if area > 1e-6:
                yield int(face_id), float(area), piece


def audit(path, corridor, bottom, top):
    model = Kn5(path)
    if model.root.kind != 1 or not np.array_equal(model.root.matrix, np.eye(4)) or any(
            node.children or node.kind != 2 for node in model.root.children):
        raise ValueError("The scenery audit requires a flat KN5 in the map coordinate frame")
    report = []
    for node in model.root.children:
        if not node.active or not node.payload[1]:
            continue
        vertices = node.vertices[:, :3]
        if not len(vertices):
            continue
        triangles = vertices[static_faces(node)]
        hits = list(envelope_hits(triangles, corridor, bottom, top))
        if not hits:
            continue
        faces = sorted({index for index, _, _ in hits})
        points = np.concatenate([piece for _, _, piece in hits])
        normals = np.cross(triangles[faces, 1] - triangles[faces, 0],
                           triangles[faces, 2] - triangles[faces, 0])
        upward = normals[:, 1] > .9 * np.linalg.norm(normals, axis=1)
        report.append({"node": node.name, "faces": faces, "upward_faces": int(upward.sum()),
                       "area_m2": round(sum(area for _, area, _ in hits), 6),
                       "bounds_game_xyz_m": [points.min(axis=0).tolist(), points.max(axis=0).tolist()]})
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenery", type=Path, help="Flat, exported LandsD scenery KN5")
    parser.add_argument("--candidate", type=Path, default=CANDIDATE)
    parser.add_argument("--output", type=Path, default=ROOT / "gis/argyle_flyover/scenery_envelope.json")
    args = parser.parse_args()
    corridor = wheel_corridor(args.candidate)
    bottom, top = .02, 2.
    rows = audit(args.scenery, corridor, bottom, top)
    report = {"scenery_sha256": digest(args.scenery),
              "deck_manifest_sha256": digest(args.candidate / "hk_full_manifest.json"),
              "wheel_corridor_fraction": .75, "vehicle_envelope_m_above_road": [bottom, top],
              "intersecting_faces": sum(len(row["faces"]) for row in rows),
              "upward_faces": sum(row["upward_faces"] for row in rows), "nodes": rows}
    save(args.output, report)
    print(json.dumps({key: value for key, value in report.items() if key != "nodes"}, indent=2))


if __name__ == "__main__":
    main()
