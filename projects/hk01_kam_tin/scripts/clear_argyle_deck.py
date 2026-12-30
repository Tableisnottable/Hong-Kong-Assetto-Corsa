"""Clear terrain below the Argyle Street deck candidate in the full-map frame."""
import argparse
from collections import defaultdict
from dataclasses import replace
import json
from pathlib import Path
import shutil
import struct
from tempfile import TemporaryDirectory

import numpy as np
import shapely as geo

from build_landsd_surfaces import clip_attributes, triangle_mesh
from collect_build_data import ROOT, digest
from kn5_test_writer import mesh_blob
from package_hong_kong_map import Kn5, ORIGIN, publish, verify_manifest
from refit_argyle_ground import FULL_OUTPUT, SHEET, static_faces
from research_quality_sources import save
from verify_track import scan


CANDIDATE = ROOT / "gis/argyle_flyover/full_approach_road_candidate"
OUTPUT = ROOT / "gis/argyle_flyover/deck_clearance_surfaces"
TERRAIN_GAP_M = .08
FLOAT_TOLERANCE_M = .003


def plane_coefficients(triangles):
    """Return local X/Z gradients of each nonvertical triangle."""
    xz = triangles[:, :, [0, 2]]
    return np.linalg.solve(xz[:, 1:] - xz[:, :1],
                           (triangles[:, 1:, 1] - triangles[:, :1, 1])[:, :, None])[:, :, 0]


class Deck:
    def __init__(self, triangles):
        self.triangles = triangles
        self.polygons = geo.polygons(triangles[:, :, [0, 2]])
        self.tree = geo.STRtree(self.polygons)
        self.origins = triangles[:, 0, [0, 2]]
        self.gradients = plane_coefficients(triangles)

    def elevations(self, indices, xz):
        return self.triangles[indices, 0, 1] + ((xz - self.origins[indices]) * self.gradients[indices]).sum(axis=-1)

    def intrusions(self, terrain, gap=TERRAIN_GAP_M, min_area=1e-6):
        """Return face pairs whose interpolated heights violate the deck gap."""
        terrain = np.asarray(terrain, dtype=float)
        polygons = geo.polygons(terrain[:, :, [0, 2]])
        valid = np.flatnonzero(geo.area(polygons) > 1e-6)
        local, deck_ids = self.tree.query(polygons[valid], predicate="intersects")
        ground_ids = valid[local]
        plausible = (terrain[ground_ids, :, 1].max(axis=1) + gap
                     > self.triangles[deck_ids, :, 1].min(axis=1))
        ground_ids, deck_ids = ground_ids[plausible], deck_ids[plausible]
        shared = geo.intersection(polygons[ground_ids], self.polygons[deck_ids])
        intersects = geo.area(shared) > min_area
        ground_ids, deck_ids, shared = ground_ids[intersects], deck_ids[intersects], shared[intersects]
        points, pairs = geo.get_coordinates(shared, return_index=True)
        if not len(points):
            return ground_ids, deck_ids, np.empty(0)
        ground_triangles = terrain[ground_ids]
        gradients = plane_coefficients(ground_triangles)
        rise = ((points - ground_triangles[pairs, 0][:, [0, 2]]) * gradients[pairs]).sum(axis=1)
        delta = ground_triangles[pairs, 0, 1] + rise - self.elevations(deck_ids[pairs], points)
        maxima = np.full(len(ground_ids), -np.inf)
        np.maximum.at(maxima, pairs, delta)
        violating = maxima > -gap + FLOAT_TOLERANCE_M
        return ground_ids[violating], deck_ids[violating], maxima[violating]

    def lower_terrain(self, attributes):
        ground_ids, deck_ids, _ = self.intrusions(attributes[:, :, :3])
        if not len(ground_ids):
            return attributes, 0
        cuts = defaultdict(list)
        for ground_id, deck_id in zip(ground_ids, deck_ids):
            cuts[ground_id].append(deck_id)
        unchanged = np.ones(len(attributes), dtype=bool)
        unchanged[list(cuts)] = False
        result = [attributes[unchanged]]
        for index, decks in cuts.items():
            original = attributes[index:index + 1]
            outside = clip_attributes(original, geo.union_all(self.polygons[decks]), inside=False)
            for deck_id in decks:
                pieces = clip_attributes(original, self.polygons[deck_id], inside=True)
                ceiling = self.elevations(deck_id, pieces[:, :, [0, 2]]) - TERRAIN_GAP_M
                pieces[:, :, 1] = np.minimum(pieces[:, :, 1], ceiling)
                result.append(pieces)
                # Match the terrain rim to the lowered edge at KN5 coordinate precision.
                rim = outside.reshape(-1, 8)
                xz = rim[:, [0, 2]]
                near = geo.dwithin(self.polygons[deck_id], geo.points(xz), .002)
                ceiling = self.elevations(deck_id, xz[near]) - TERRAIN_GAP_M
                rim[near, 1] = np.minimum(rim[near, 1], ceiling)
            result.append(outside)
        return np.concatenate(result), len(cuts)


def replace_ground_node(node, triangles):
    cast, visible, _ = struct.unpack_from("3B", node.payload)
    lodout = struct.unpack_from("<f", node.payload, len(node.payload) - 21)[0]
    _, attributes, faces, _, _, _, _ = triangle_mesh(node.name, triangles, "", lodout)
    for i in range(0, len(faces), 5000):
        name = f"{node.name}_ARGYLE_CLEAR_{i // 5000}"
        indices = faces[i:i + 5000]
        blob = mesh_blob(name, attributes, indices, node.material_id, bool(cast), bool(visible), lodout)
        payload = bytearray(blob[13 + len(name.encode("utf-8")):])
        yield replace(node, name=name, payload=payload, vertex_count=struct.unpack_from("<I", payload, 3)[0],
                      vertex_offset=7, index_count=indices.size)


def clear_model(path, deck):
    model = Kn5(path)
    children = []
    changed = 0
    for node in model.root.children:
        if node.kind == 2 and node.name.startswith("1GRASS_"):
            attributes = node.vertices[static_faces(node), :8].astype(float)
            clipped, count = deck.lower_terrain(attributes)
            if count:
                children.extend(replace_ground_node(node, clipped))
                changed += count
                continue
        children.append(node)
    if changed:
        model.root.children = children
        model.write(path)
    return changed


def load_deck(folder):
    verify_manifest(folder)
    review = json.loads((folder / "review.json").read_text(encoding="utf-8"))
    if review["origin_epsg2326"] != ORIGIN.tolist():
        raise ValueError("Deck candidate uses a different map origin")
    model = Kn5(folder / review["model"])
    triangles = [node.vertices[static_faces(node), :3]
                 for node in model.root.children if node.kind == 2 and node.name.startswith("1ROAD_")]
    return Deck(np.concatenate(triangles).astype(float))


def load_decks(folders):
    triangles = [load_deck(folder).triangles for folder in folders]
    return Deck(np.concatenate(triangles).astype(float))


def build(source, candidates, output, sheets=None):
    if isinstance(candidates, Path):
        candidates = [candidates]
    target_sheets = set(sheets) if sheets else {SHEET, "11-NW-15C", "transition_collar"}
    manifest = verify_manifest(source)
    deck = load_decks(candidates)
    prepared = json.loads((source / "prepared.json").read_text(encoding="utf-8"))
    if prepared["origin_epsg2326"] != ORIGIN.tolist():
        raise ValueError("Detailed surfaces use a different map origin")
    for name in manifest["files"]:
        if name not in {"prepared.json", "argyle_deck_clearance.json"}:
            shutil.copy2(source / name, output / name)
    changes = {}
    for row in prepared["models"]:
        if row["sheet"] not in target_sheets:
            continue
        path = output / row["model"]
        changed = clear_model(path, deck)
        if not changed:
            continue
        checks = scan(path, require_spawns=False)
        if not checks["passed"]:
            raise ValueError(f"{path.name}: {checks['errors']}")
        model = Kn5(path)
        remaining = 0
        for _, node in model.root.walk():
            if node.kind == 2 and node.name.startswith("1GRASS_"):
                # Exclude sub-cm^2 edge chords caused by clip_attributes 2 mm grid snapping + float32.
                remaining += len(deck.intrusions(
                    node.vertices[static_faces(node), :3], gap=0., min_area=1e-4)[0])
        if remaining:
            raise ValueError(f"{path.name} has {remaining} remaining terrain overlaps above the deck")
        changes[path.name] = changed
        row.update({"sha256": checks["kn5_sha256"], "bytes": checks["file_bytes"],
                    "triangles": checks["triangles"], "mesh_nodes": checks["mesh_nodes"]})
    manifest_hashes = {folder.name: digest(folder / "hk_full_manifest.json") for folder in candidates}
    result = {"design_terrain_gap_m": TERRAIN_GAP_M, "maximum_overlap_tolerance_m": FLOAT_TOLERANCE_M,
              "changed_source_terrain_faces": changes, "road_collision_sha256": digest(output / "road_collision.npz"),
              "deck_manifest_sha256": next(iter(manifest_hashes.values())),
              "deck_manifest_sha256s": manifest_hashes}
    save(output / "argyle_deck_clearance.json", result)
    save(output / "prepared.json", prepared)
    save(output / "hk_full_manifest.json", {"track": "landsd_surfaces", "files": {
        path.name: digest(path) for path in output.iterdir() if path.is_file()}})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=FULL_OUTPUT)
    parser.add_argument("--candidate", action="append", type=Path,
                        help="Flyover candidate folder(s). Repeat to clear terrain under multiple decks.")
    parser.add_argument("--sheet", action="append",
                        help="Sheet name(s) to clear (default: 11-NW-20A, 11-NW-15C, transition_collar).")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    candidates = args.candidate or [CANDIDATE]
    if args.output.resolve() in {args.source.resolve(), *(c.resolve() for c in candidates)}:
        parser.error("Choose a separate output for the clearance surfaces")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent, prefix=".argyle_clearance_") as temporary:
        staged = Path(temporary)
        result = build(args.source, candidates, staged, sheets=args.sheet)
        publish(staged, args.output)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
