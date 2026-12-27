"""Clip confirmed upward ground-sheet overlaps from LandsD scenery over Argyle Flyover."""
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

from audit_argyle_scenery import Deck, audit, wheel_corridor
from build_landsd_surfaces import clip_attributes
from clear_argyle_deck import CANDIDATE, load_deck, load_decks
from collect_build_data import ROOT, digest
from kn5_test_writer import mesh_blob
from package_hong_kong_map import Kn5, ORIGIN, publish, verify_manifest
from refit_argyle_ground import static_faces
from research_quality_sources import save
from verify_track import scan


OUTPUT = ROOT / "gis/argyle_flyover/parapet_aligned_scenery"


def clip_node_upward_overlaps(node, deck, hit_faces, height_margin_m=.02, max_height_m=None):
    """Remove only the deck-overlapping parts of upward INFRASTRUCTURE_TB faces."""
    faces = static_faces(node)
    attributes = node.vertices[faces, :8].astype(float)
    normals = np.cross(attributes[:, 1, :3] - attributes[:, 0, :3],
                       attributes[:, 2, :3] - attributes[:, 0, :3])
    lengths = np.maximum(np.linalg.norm(normals, axis=1), 1e-12)
    upward = (normals[:, 1] / lengths) > .9

    cuts = defaultdict(list)
    for face_id in hit_faces:
        if not upward[face_id]:
            continue
        tri = attributes[face_id, :, :3]
        poly = geo.Polygon(tri[:, [0, 2]])
        if poly.area <= 1e-8:
            continue
        for deck_id in deck.tree.query(poly, predicate="intersects"):
            inter = poly.intersection(deck.polygons[deck_id])
            if inter.area <= 1e-6:
                continue
            pts = geo.get_coordinates(inter)
            if not len(pts):
                continue
            # Check height at intersection corners against the sloped deck plane.
            g_a = tri[0, [0, 2]]
            edges = np.stack((tri[1, [0, 2]] - g_a, tri[2, [0, 2]] - g_a), axis=1)
            if abs(np.linalg.det(edges)) < 1e-10:
                continue
            weights = np.linalg.solve(edges, (pts - g_a).T).T
            face_y = tri[0, 1] + weights[:, 0] * (tri[1, 1] - tri[0, 1]) + weights[:, 1] * (tri[2, 1] - tri[0, 1])
            deck_y = deck.elevations(deck_id, pts)
            above = face_y - deck_y
            in_band = above > -height_margin_m
            if max_height_m is not None:
                in_band &= above <= max_height_m
            if in_band.any():
                cuts[face_id].append(deck_id)

    if not cuts:
        return [], 0, 0

    unchanged = np.ones(len(attributes), dtype=bool)
    unchanged[list(cuts)] = False
    kept = [attributes[unchanged]]
    clipped_faces = 0
    dropped_area = 0.
    for face_id, deck_ids in cuts.items():
        original = attributes[face_id:face_id + 1]
        mask = geo.union_all(deck.polygons[deck_ids])
        outside = clip_attributes(original, mask, inside=False)
        dropped_area += float(geo.area(geo.Polygon(original[0][:, [0, 2]]).intersection(mask)))
        if len(outside):
            kept.append(outside)
        clipped_faces += 1

    combined = np.concatenate(kept).astype("<f4").reshape(-1, 8)
    new_faces = np.arange(len(combined), dtype=np.int32).reshape(-1, 3)
    xyz = combined[new_faces, :3].astype(float)
    face_normals = np.cross(xyz[:, 1] - xyz[:, 0], xyz[:, 2] - xyz[:, 0])
    face_lengths = np.linalg.norm(face_normals, axis=1)
    valid = face_lengths > 2e-8
    new_faces = new_faces[valid]
    # Preserve original winding so downward and side faces keep their orientation.
    combined[new_faces.ravel(), 3:6] = np.repeat(face_normals[valid] / face_lengths[valid, None], 3, axis=0)
    cast, visible, _ = struct.unpack_from("3B", node.payload)
    lodout = struct.unpack_from("<f", node.payload, len(node.payload) - 21)[0]
    new_nodes = []
    for start in range(0, len(new_faces), 5000):
        name = f"{node.name}_ARGYLE_CLEAR_{start // 5000}" if start else node.name
        indices = new_faces[start:start + 5000]
        blob = mesh_blob(name, combined, indices, node.material_id, bool(cast), bool(visible), lodout)
        payload = bytearray(blob[13 + len(name.encode("utf-8")):])
        new_nodes.append(replace(node, name=name, payload=payload,
                                 vertex_count=struct.unpack_from("<I", payload, 3)[0],
                                 vertex_offset=7, index_count=indices.size))
    return new_nodes, clipped_faces, dropped_area


def clear_scenery(source_dir, candidate_dirs, output_dir, *, model_name=None, upward_prefixes=(),
                  max_height_m=None):
    if isinstance(candidate_dirs, Path):
        candidate_dirs = [candidate_dirs]
    verify_manifest(source_dir)
    report = json.loads((source_dir / "scenery_report.json").read_text(encoding="utf-8"))
    target_entry = None
    if model_name is None and "model" in report:
        model_name = report["model"]
    elif "models" in report:
        if model_name is None:
            model_name = report["models"][0]["model"]
        target_entry = next((e for e in report["models"] if e["model"] == model_name), None)
        if target_entry is None:
            raise ValueError(f"Scenery model {model_name} not found in scenery_report.json")
    deck = load_decks(candidate_dirs)
    hits = audit(source_dir / model_name, deck, .02, 2.)
    allowed = ("INFRASTRUCTURE_TB_", *upward_prefixes)
    by_node = {row["node"]: row["faces"] for row in hits
               if any(token in row["node"] for token in allowed)}

    model = Kn5(source_dir / model_name)
    new_children = []
    changes = {}
    for node in model.root.children:
        if node.name in by_node:
            replacements, count, area = clip_node_upward_overlaps(
                node, deck, by_node[node.name], max_height_m=max_height_m)
            if count:
                new_children.extend(replacements)
                changes[node.name] = {"clipped_faces": count, "removed_area_m2": round(area, 4)}
                continue
        new_children.append(node)

    output_dir.mkdir(parents=True, exist_ok=True)
    for item in source_dir.iterdir():
        if item.is_file() and item.name not in {model_name, "scenery_report.json", "hk_full_manifest.json",
                                                "argyle_scenery_clearance.json"}:
            shutil.copy2(item, output_dir / item.name)

    model.root.children = new_children
    out_model = output_dir / model_name
    model.write(out_model)
    checks = scan(out_model, require_spawns=False)
    if not checks["passed"] or checks["physical_mesh_hashes"]:
        raise ValueError(f"Cleared scenery failed KN5 verification: {checks['errors']}")

    corridor_tris = []
    for cdir in candidate_dirs:
        corridor_tris.append(wheel_corridor(cdir).triangles)
    corridor = Deck(np.concatenate(corridor_tris))
    remaining_wheel = audit(out_model, corridor, .02, 2.)
    remaining_full = audit(out_model, deck, .02, 2.)
    updated_meta = {key: value for key, value in checks.items() if key not in {"physical_mesh_hashes", "logical_nodes"}}
    if target_entry is not None:
        target_entry.update(updated_meta)
        new_report = report | {
            "triangles": sum(e["triangles"] for e in report["models"]),
            "mesh_nodes": sum(e["mesh_nodes"] for e in report["models"]),
            "texture_gpu_payload_bytes": sum(e["texture_gpu_payload_bytes"] for e in report["models"]),
        }
    else:
        new_report = updated_meta | {
            "model": model_name,
            "origin_epsg2326": report["origin_epsg2326"],
            "road_reference": report["road_reference"],
            "surface_dependency_sha256": report["surface_dependency_sha256"],
        }
    clearance = {
        "source_scenery_sha256": digest(source_dir / model_name),
        "model": model_name,
        "deck_manifest_sha256s": {d.name: digest(d / "hk_full_manifest.json") for d in candidate_dirs},
        "upward_prefixes": list(allowed),
        "max_height_m": max_height_m,
        "changed_nodes": changes,
        "remaining_wheel_corridor_faces": sum(len(r["faces"]) for r in remaining_wheel),
        "remaining_wheel_corridor_upward_faces": sum(r["upward_faces"] for r in remaining_wheel),
        "remaining_full_deck_faces": sum(len(r["faces"]) for r in remaining_full),
        "remaining_full_deck_upward_faces": sum(r["upward_faces"] for r in remaining_full),
        "remaining_full_deck_nodes": remaining_full,
    }
    save(output_dir / "scenery_report.json", new_report)
    save(output_dir / "argyle_scenery_clearance.json", clearance)
    save(output_dir / "hk_full_manifest.json", {"track": "landsd_scenery", "files": {
        p.relative_to(output_dir).as_posix(): digest(p) for p in sorted(output_dir.rglob("*"))
        if p.is_file() and p.name != "hk_full_manifest.json"}})
    return clearance


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT / "gis/landsd_scenery")
    parser.add_argument("--candidate", action="append", type=Path,
                        help="Flyover candidate folder(s). Repeat for multiple decks.")
    parser.add_argument("--model-name", help="Specific KN5 inside a multi-cluster scenery folder")
    parser.add_argument("--upward-prefix", action="append", default=[],
                        help="Additional node-name substring whose upward faces overlap a flyover deck")
    parser.add_argument("--max-height", type=float, default=None,
                        help="Optional maximum height (m) above deck to clip (preserves parapet tops/gantries)")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    candidates = args.candidate or [CANDIDATE]
    if args.output.resolve() == args.source.resolve():
        parser.error("Choose a separate output for cleared scenery")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent, prefix=".argyle_scenery_") as temporary:
        staged = Path(temporary) / "scenery"
        result = clear_scenery(args.source, candidates, staged,
                               model_name=args.model_name, upward_prefixes=args.upward_prefix,
                               max_height_m=args.max_height)
        publish(staged, args.output)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
