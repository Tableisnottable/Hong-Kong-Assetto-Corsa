"""Prepare cached LandsD building geometry for the combined Hong Kong track."""
import argparse
from collections import Counter, defaultdict
import json
import hashlib
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image
import shapely as geo
from shapely.affinity import translate
from shapely.geometry import box, shape

from build_hong_kong_tracks import (MASTER, Terrain, as_mesh, building_meshes,
                                    create_building_texture, surfaces)
from collect_build_data import ROOT, digest
from kn5_test_writer import export_arrays
from package_hong_kong_map import ORIGIN, publish, regional_inputs, verify_manifest
from prepare_building_review import ORIGIN as IMPORT_ORIGIN, local_resource, model_primitives
from prepare_route_scenery import dds_mips
from research_quality_sources import save
from verify_track import scan

OUTPUT = ROOT / "gis/official_buildings"
DEFAULT_SOURCES = (ROOT / "source/chung_ngai_detail/extracted",
                   ROOT / "source/map_build_full_loop/extracted")
TEXTURED_REVIEW = ROOT / "gis/building_review/prepared.json"
START_DETAIL_RADIUS_M = 230.


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def projected_building_footprint(triangles):
    """Keep courtyards and gaps in the actual projected source geometry."""
    polygons = geo.polygons(np.asarray(triangles)[:, :, :2])
    return geo.union_all(polygons[geo.area(polygons) > 1e-6], grid_size=.002)


def source_buildings(folders, regions, textured_folders=(), *, allowed_sheets=None, sheet_boxes=None):
    """Import complete native models and retain hashes of their dependencies."""
    clean_paths = sorted({
        p.resolve() for folder in folders
        for p in folder.glob("nontextured_models_*/BUILDING/*/*.gltf")
        if allowed_sheets is None or sheet_boxes is None
        or p.parents[2].name.removeprefix("nontextured_models_") not in sheet_boxes
        or p.parents[2].name.removeprefix("nontextured_models_") in allowed_sheets
    })
    textured_paths = sorted({
        p.resolve() for folder in textured_folders
        for p in folder.glob("*/BUILDING/*/*.gltf")
        if allowed_sheets is None or p.relative_to(folder).parts[0] in allowed_sheets
    })
    # Prefer the complete textured source for a model when its data are usable.
    # Failed texture/material checks leave the clean model available for import.
    paths = textured_paths + clean_paths
    clean_set = set(clean_paths)
    if not paths:
        raise ValueError("No extracted LandsD BUILDING models found")
    seen = {}
    textured_ids = set()
    grouped = defaultdict(list)
    skipped = []
    bounds = [box(*row["bounds"]) for row in regions]
    for index, path in enumerate(paths):
        document = read(path)
        dependencies = [local_resource(path.parent, b["uri"]) for b in document["buffers"]]
        hashes = {p.name: digest(p) for p in (path, *dependencies)}
        if path.stem in seen:
            if path in clean_set and path.stem in textured_ids:
                continue
            if seen[path.stem] != hashes:
                raise ValueError(f"Conflicting copies of official model {path.stem}")
            continue
        seen[path.stem] = hashes.copy()
        parts = list(model_primitives(path))
        if not parts:
            skipped.append({"id": path.stem, "reason": "empty_source_model"})
            continue
        textured = any(part["image"] is not None for part in parts)
        if textured:
            if any(part["image"] is None or not part["image"].is_file()
                   or part["uv"] is None or not np.isfinite(part["uv"]).all()
                   or (part["colors"] is not None and not np.allclose(part["colors"], 1.))
                   for part in parts):
                skipped.append({"id": path.stem, "reason": "missing_or_unsupported_source_material"})
                del seen[path.stem]
                continue
            hashes.update({part["image"].name: digest(part["image"]) for part in parts})
        vertices = np.concatenate([part["vertices"] + IMPORT_ORIGIN for part in parts])
        if not np.isfinite(vertices).all():
            raise ValueError(f"Non-finite official building {path.stem}")
        triangles = np.concatenate([
            (part["vertices"] + IMPORT_ORIGIN)[part["faces"]] for part in parts])
        footprint = projected_building_footprint(triangles)
        if footprint.is_empty:
            skipped.append({"id": path.stem, "reason": "flat_or_tiny_source_geometry"})
            if textured:
                del seen[path.stem]
            continue
        centre = footprint.centroid
        owners = [i for i, extent in enumerate(bounds)
                  if extent.bounds[0] <= centre.x < extent.bounds[2]
                  and extent.bounds[1] <= centre.y < extent.bounds[3]]
        reason = None
        if len(owners) != 1:
            reason = "outside_installed_regions"
        elif not bounds[owners[0]].covers(footprint):
            reason = "region_boundary_needs_review"
        elif footprint.area < 1 or np.ptp(vertices[:, 2]) < .5:
            reason = "flat_or_tiny_source_geometry"
        elif not textured:
            colors = np.concatenate([
                part["colors"][:, :3] * np.asarray(part["color"][:3])
                if part["colors"] is not None
                else np.tile(part["color"][:3], (len(part["vertices"]), 1))
                for part in parts])
            # The cached non-textured models use one grey. Preserve it through
            # a diffuse texture, since static KN5 vertices carry no colours.
            if not np.allclose(colors, .8, atol=1e-5):
                reason = "source_color_requires_material_import"
        if reason:
            skipped.append({"id": path.stem, "reason": reason})
            if textured:
                del seen[path.stem]
            continue
        candidate = {
            "id": path.stem, "footprint": footprint, "triangles": triangles,
            "source": path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else str(path),
            "source_hashes": hashes,
            "native_base_m": float(vertices[:, 2].min()),
            "native_top_m": float(vertices[:, 2].max()),
        }
        if textured:
            candidate.update({"parts": parts, "path": path,
                              "georef_no": path.stem[1:11]})
            textured_ids.add(path.stem)
        grouped[regions[owners[0]]["id"]].append(candidate)
        if (index + 1) % 500 == 0:
            print(f"Imported {index+1}/{len(paths)} official models", flush=True)
    return grouped, skipped, len(paths)


def displaced_outline_match(footprint, polygon):
    """Recognize a slightly displaced outline without moving the source model."""
    overlap = footprint.intersection(polygon).area
    if overlap < .35 * max(footprint.area, polygon.area):
        return None
    source, target = footprint.centroid, polygon.centroid
    distance = source.distance(target)
    if distance > 5.:
        return None
    aligned = translate(footprint, target.x - source.x, target.y - source.y)
    iou = aligned.intersection(polygon).area / aligned.union(polygon).area
    if iou < .80:
        return None
    return {"centroid_distance_m": distance, "aligned_iou": iou}


def select_replacements(candidates, records, road):
    """Match complete OSM footprints against connected groups of official pieces."""
    polygons = np.asarray([shape(row["geometry"]) for row in records], dtype=object)
    tree = geo.STRtree(polygons)
    accepted, skipped, replaced = [], [], set()
    eligible, matches, owners = [], [], defaultdict(list)
    for candidate in candidates:
        footprint = candidate["footprint"]
        if footprint.intersection(road).area > max(2., footprint.area * .05):
            skipped.append({"id": candidate["id"], "reason": "road_alignment_needs_review"})
            continue
        overlaps = []
        for index in tree.query(footprint, predicate="intersects"):
            polygon = polygons[index]
            overlap = footprint.intersection(polygon).area
            if (overlap <= max(.2, min(polygon.area, footprint.area) * .02)
                    or overlap / footprint.area < .05):
                continue
            overlaps.append(int(index))
            owners[int(index)].append(len(eligible))
        eligible.append(candidate)
        matches.append(overlaps)
    visited = set()
    for start in range(len(eligible)):
        if start in visited:
            continue
        pending, group, footprint_ids = [start], [], set()
        while pending:
            index = pending.pop()
            if index in visited:
                continue
            visited.add(index)
            group.append(eligible[index])
            for footprint_id in matches[index]:
                if footprint_id in footprint_ids:
                    continue
                footprint_ids.add(footprint_id)
                pending.extend(owners[footprint_id])
        footprint = geo.union_all([candidate["footprint"] for candidate in group])
        complete = all(footprint.intersection(polygons[index]).area / polygons[index].area >= .6
                       for index in footprint_ids)
        if complete:
            accepted.extend(group)
            replaced.update(footprint_ids)
            continue
        # Ambiguous groups still require collective footprint coverage.
        if len(group) == len(footprint_ids) == 1 and "parts" in group[0]:
            index = next(iter(footprint_ids))
            alignment = displaced_outline_match(footprint, polygons[index])
            if alignment is not None and footprint.intersection(road).area <= .2:
                alignment["osm_id"] = records[index].get("osm_id")
                accepted.append(group[0] | {"displaced_outline_match": alignment})
                replaced.add(index)
                continue
        skipped.extend({"id": candidate["id"], "reason": "partial_osm_building_overlap"}
                       for candidate in group)
    return accepted, skipped, replaced


def textured_attributes(part):
    """Convert review coordinates and UVs to static KN5 triangle vertices."""
    local = part["vertices"][part["faces"]] + IMPORT_ORIGIN - np.r_[ORIGIN, 0.]
    xyz = local[:, :, [0, 2, 1]] * [1, 1, -1]
    normals = np.cross(xyz[:, 1] - xyz[:, 0], xyz[:, 2] - xyz[:, 0])
    lengths = np.linalg.norm(normals, axis=1)
    keep = lengths > 1e-8
    uv = part["uv"][part["faces"][keep]].copy()
    uv[:, :, 1] = 1. - uv[:, :, 1]
    shading_normals = np.repeat((normals[keep] / lengths[keep, None])[:, None], 3, axis=1)
    if part.get("normals") is not None:
        shading_normals = part["normals"][part["faces"][keep]][:, :, [0, 2, 1]] * [1, 1, -1]
    return np.concatenate((xyz[keep], shading_normals,
                           uv), axis=2).reshape(-1, 8).astype("<f4")


def _reusable_from_previous(reuse_from, regions, textured_folders):
    """Return verified regional KN5 metadata that cannot be affected by new sheets."""
    current_sheets = {p.name for tf in textured_folders for p in tf.iterdir() if p.is_dir()}
    sheet_boxes = {}
    for tf in textured_folders:
        ps_path = tf.parent / "prepared_sources.json"
        if ps_path.is_file():
            for tile in read(ps_path).get("tiles", []):
                pts = np.asarray(tile["bounds_epsg2326"], dtype=float)
                sheet_boxes[tile["sheet"]] = box(pts[:, 0].min(), pts[:, 1].min(), pts[:, 0].max(), pts[:, 1].max())
    if reuse_from is None:
        return {}, None, current_sheets, sheet_boxes
    verify_manifest(reuse_from)
    prev = read(reuse_from / "prepared.json")
    if prev.get("origin_epsg2326") != ORIGIN.tolist():
        return {}, None, current_sheets, sheet_boxes
    expected_folders = [p.relative_to(ROOT).as_posix() if p.is_relative_to(ROOT) else str(p)
                        for p in textured_folders]
    if prev.get("textured_source_folders") != expected_folders:
        return {}, None, current_sheets, sheet_boxes
    if "textured_source_sheets" in prev:
        prev_sheets = set(prev["textured_source_sheets"])
    else:
        prev_sheets = {
            row["source"].split("/")[3] for row in prev.get("buildings", [])
            if row.get("source", "").startswith("source/full_map_visualisation/extracted/")
        }
    new_sheets = current_sheets - prev_sheets
    if not prev_sheets or any(sheet not in sheet_boxes for sheet in new_sheets):
        return {}, None, current_sheets, sheet_boxes
    dirty_boxes = [sheet_boxes[sheet] for sheet in new_sheets]
    region_map = {row["id"]: row for row in regions}
    reusable = {}
    for model_row in prev.get("models", []):
        rid = model_row["region"]
        reg = region_map.get(rid)
        if reg is None:
            continue
        if digest(reg["model"]) != model_row["source_kn5_sha256"]:
            continue
        if any(box(*reg["bounds"]).intersects(db) for db in dirty_boxes):
            continue
        if not (reuse_from / model_row["file"]).is_file():
            continue
        reusable[rid] = model_row
    return reusable, prev, current_sheets, sheet_boxes


def build(folders, regions, output, textured_folders=(), texture_cache=None, master=MASTER, reuse_from=None):
    output.mkdir()
    reusable, prev_prepared, current_sheets, sheet_boxes = _reusable_from_previous(
        reuse_from, regions, textured_folders)
    active_regions = [row for row in regions if row["id"] not in reusable]
    allowed_sheets = None
    if reusable and active_regions and current_sheets and all(s in sheet_boxes for s in current_sheets):
        allowed_sheets = {
            s for s in current_sheets
            if any(box(*row["bounds"]).intersects(sheet_boxes[s]) for row in active_regions)
        }
    if active_regions:
        grouped, skipped, active_source_count = source_buildings(
            folders, active_regions, textured_folders,
            allowed_sheets=allowed_sheets, sheet_boxes=sheet_boxes if allowed_sheets is not None else None)
    else:
        grouped, skipped, active_source_count = defaultdict(list), [], 0
    total_source_count = sum(
        1 for _ in {
            *{p.resolve() for folder in folders for p in folder.glob("nontextured_models_*/BUILDING/*/*.gltf")},
            *{p.resolve() for folder in textured_folders for p in folder.glob("*/BUILDING/*/*.gltf")},
        }
    ) if reusable else active_source_count
    source_count = total_source_count
    terrain = Terrain(master / "hk_terrain_5m.npz")
    # Source colours are linear RGB. PNG diffuse textures store sRGB.
    grey = round((1.055 * .8 ** (1 / 2.4) - .055) * 255)
    base_textures = {"BUILDINGS": output / "official_fallback.png",
                     "GOV_BUILDINGS": output / "official_native_grey.png"}
    create_building_texture(base_textures["BUILDINGS"], (142, 136, 126), seed=7492)
    create_building_texture(base_textures["GOV_BUILDINGS"], (158, 158, 154), seed=18431)
    results, provenance = [], []
    if reusable and prev_prepared is not None:
        reused_ids = set(reusable)
        for row in regions:
            if row["id"] not in reused_ids:
                continue
            model_row = reusable[row["id"]]
            shutil.copy2(reuse_from / model_row["file"], output / model_row["file"])
            results.append(model_row)
        provenance.extend(b for b in prev_prepared.get("buildings", []) if b.get("region") in reused_ids)
        active_ids = {b["id"] for cands in grouped.values() for b in cands} | {s["id"] for s in skipped}
        skipped.extend(s for s in prev_prepared.get("skipped", []) if s.get("id") not in active_ids)
        print(f"Reused {len(reused_ids)} unchanged official building region(s) from {reuse_from.name}", flush=True)
    primary = regions[0]
    spawn = scan(primary["model"], full=False, require_spawns=False)["logical_nodes"]["AC_PIT_0"]["matrix"]
    start = geo.Point(primary["origin"] + np.array([spawn[12], -spawn[14]]))
    textured_candidates = []
    textured_rejections = Counter()
    if TEXTURED_REVIEW.is_file():
        for record in read(TEXTURED_REVIEW)["models"]:
            if (record["variant"] != "textured_reference" or record["flags"]
                    or record["footprint_hull_iou"] < .60):
                continue
            path = ROOT / record["source_file"]
            if not path.is_file():
                textured_rejections["source_not_cached"] += 1
                continue
            gltf_hash = digest(path)
            if gltf_hash != record["source_gltf_sha256"]:
                textured_rejections["source_changed_since_review"] += 1
                continue
            parts = list(model_primitives(path))
            if not parts or any(part["image"] is None or not part["image"].is_file()
                                or part["uv"] is None or not np.isfinite(part["uv"]).all()
                                or not np.isfinite(part["vertices"]).all() for part in parts):
                textured_rejections["missing_or_invalid_material_data"] += 1
                continue
            vertices = np.concatenate([part["vertices"] + IMPORT_ORIGIN for part in parts])
            buffers = [local_resource(path.parent, b["uri"]) for b in read(path)["buffers"]]
            textured_candidates.append({"id": record["model_id"], "georef_no": record["georef_no"],
                                        "path": path, "parts": parts,
                                        "footprint": projected_building_footprint(np.concatenate([
                                            (part["vertices"] + IMPORT_ORIGIN)[part["faces"]] for part in parts])),
                                        "source_hashes": {path.name: gltf_hash} | {p.name: digest(p) for p in buffers},
                                        "native_base_m": float(vertices[:, 2].min()),
                                        "native_top_m": float(vertices[:, 2].max()),
                                        "footprint_hull_iou": record["footprint_hull_iou"],
                                        "building_object_id": record["building_object_id"]})
    for row in active_regions:
        candidates = grouped.get(row["id"], [])
        if not candidates:
            continue
        region_id = row["id"].replace("hk_full_", "HK_").upper()
        files = master / "regions" / region_id
        records = read(files / "building_footprints_grid.json")["buildings"]
        road, _, _ = surfaces(read(files / "roads_grid.json")["roads"], box(*row["bounds"]))
        accepted, rejected, replaced = select_replacements(candidates, records, road)
        skipped.extend(rejected)
        if not accepted:
            continue
        textures = base_textures.copy()
        textured = [candidate for candidate in accepted if "parts" in candidate]
        accepted = [candidate for candidate in accepted if "parts" not in candidate]
        accepted_georefs = {candidate["id"][1:11] for candidate in accepted if candidate["id"].startswith("B")}
        textured_georefs = {candidate["georef_no"] for candidate in textured}
        extent = box(*row["bounds"])
        for candidate in textured_candidates:
            georef = candidate["georef_no"]
            if georef not in accepted_georefs or georef in textured_georefs:
                continue
            footprint = candidate["footprint"]
            if not extent.covers(footprint) or footprint.intersection(road).area > max(2., footprint.area * .05):
                textured_rejections["road_or_region_alignment_needs_review"] += 1
                continue
            textured.append(candidate)
            textured_georefs.add(georef)
        accepted = [candidate for candidate in accepted if candidate["id"][1:11] not in textured_georefs]
        fallback = [record for i, record in enumerate(records) if i not in replaced]
        batches, count = building_meshes(fallback, row["origin"], road, terrain, box(*row["bounds"]))
        meshes = [as_mesh(f"FALLBACK_{row['id']}_{i}_{j}", np.concatenate(pieces), ORIGIN,
                          "BUILDINGS", facing_up=False)
                  for (i, j), pieces in sorted(batches.items())]
        native = defaultdict(list)
        for candidate in accepted:
            key = tuple(np.floor((np.asarray(candidate["footprint"].centroid.coords[0]) - ORIGIN) / 200).astype(int))
            native[key].append(candidate["triangles"])
            provenance.append({key: value for key, value in candidate.items()
                               if key not in {"footprint", "triangles"}} | {"region": row["id"]})
        official_triangles = 0
        for (i, j), pieces in sorted(native.items()):
            mesh = as_mesh(f"GOV_BUILDINGS_{row['id']}_{i}_{j}", np.concatenate(pieces), ORIGIN,
                           "GOV_BUILDINGS", facing_up=False)
            meshes.append((*mesh[:4], True, True, 8000.))
            official_triangles += len(mesh[2])
        textured_groups = defaultdict(list)
        high_detail_textures = set()
        for candidate in textured:
            texture_hashes = set()
            near_start = row is primary and candidate["footprint"].distance(start) <= START_DETAIL_RADIUS_M
            for part in candidate["parts"]:
                image = part["image"]
                source_hash = digest(image)
                factor = np.asarray(part["color"][:3], dtype=float)
                limit = 1024
                if near_start:
                    with Image.open(image) as source:
                        if max(source.size) > limit:
                            limit = 2048
                cache_input = source_hash + repr(factor.tolist())
                if limit == 2048:
                    cache_input += ":bc1-2048"
                key = hashlib.sha256(cache_input.encode()).hexdigest()
                texture_path = textures.get("FACADE_" + key[:16])
                cached_texture = texture_cache / ("facade_" + key[:16] + ".dds") if texture_cache else None
                if texture_path is None and cached_texture is not None and cached_texture.is_file():
                    texture_path = output / cached_texture.name
                    shutil.copy2(cached_texture, texture_path)
                    textures["FACADE_" + key[:16]] = texture_path
                if texture_path is None:
                    texture_path = output / ("facade_" + key[:16] + ".dds")
                    with Image.open(image) as source:
                        prepared_texture = source.convert("RGB")
                        prepared_texture.thumbnail((limit, limit), Image.Resampling.LANCZOS)
                    # Base-colour factors multiply linear RGB in glTF.
                    pixels = np.asarray(prepared_texture, dtype=float) / 255.
                    linear = np.where(pixels <= .04045, pixels / 12.92, ((pixels + .055) / 1.055) ** 2.4)
                    linear = np.clip(linear * factor, 0., 1.)
                    srgb = np.where(linear <= .0031308, linear * 12.92, 1.055 * linear ** (1 / 2.4) - .055)
                    prepared_texture = Image.fromarray(np.rint(srgb * 255).astype(np.uint8))
                    # Power-of-two dimensions provide a complete BC1 mip chain.
                    dimensions = tuple(max(4, 2 ** int(np.floor(np.log2(v)))) for v in prepared_texture.size)
                    prepared_texture = prepared_texture.resize(dimensions, Image.Resampling.LANCZOS)
                    dds_mips(prepared_texture, texture_path)
                    textures["FACADE_" + key[:16]] = texture_path
                if limit == 2048:
                    high_detail_textures.add(texture_path)
                texture_hashes.add(digest(texture_path))
                textured_groups[key].append(textured_attributes(part))
            provenance.append({"id": candidate["id"], "georef_no": candidate["georef_no"],
                               "building_object_id": candidate.get("building_object_id"),
                               "source": candidate["path"].relative_to(ROOT).as_posix(),
                               "source_hashes": candidate["source_hashes"], "region": row["id"],
                               "native_base_m": candidate["native_base_m"],
                               "native_top_m": candidate["native_top_m"],
                               "footprint_hull_iou": candidate.get("footprint_hull_iou"),
                               "texture_sha256": sorted(texture_hashes),
                               "material_role": "official textured facade and roof",
                               **({"displaced_outline_match": candidate["displaced_outline_match"]}
                                  if "displaced_outline_match" in candidate else {})})
        for key, triangles in textured_groups.items():
            attribute = np.concatenate(triangles)
            faces = np.arange(len(attribute), dtype=np.int32).reshape(-1, 3)
            material_name = "FACADE_" + key[:16]
            meshes.append(("GOV_FACADE_" + row["id"] + "_" + key[:16], attribute,
                           faces, material_name, True, True, 2500.))
            official_triangles += len(faces)
        path = output / f"official_{row['id']}.kn5"
        settings = {name: {"ambient": .4, "diffuse": .85, "specular": .02}
                    for name in textures if name.startswith("FACADE_")}
        export_arrays(path, meshes, [(name, p.name) for name, p in textures.items()],
                      [(p.name, p) for p in textures.values()], [], material_settings=settings,
                      root_name=f"OFFICIAL_{row['id']}")
        checks = scan(path, require_spawns=False)
        if not checks["passed"] or checks["physical_mesh_hashes"] or checks["logical_nodes"].keys() != {f"OFFICIAL_{row['id']}"}:
            raise ValueError(f"Invalid scenery replacement {path.name}: {checks['errors']}")
        results.append({"region": row["id"], "file": path.name,
                        "sha256": checks["kn5_sha256"], "source_kn5_sha256": digest(row["model"]),
                        "official_buildings": len(accepted) + len(textured),
                        "textured_buildings": len(textured), "osm_footprints_replaced": len(replaced),
                        "remaining_fallback_buildings": count, "official_triangles": official_triangles,
                        "high_detail_atlases": len(high_detail_textures),
                        "high_detail_atlas_payload_bytes": sum(p.stat().st_size - 128 for p in high_detail_textures),
                        "triangles": checks["triangles"], "mesh_nodes": checks["mesh_nodes"],
                        "bytes": checks["file_bytes"]})
        print(f"Verified {row['id']}: {len(accepted) + len(textured)} official buildings "
              f"({len(textured)} textured), {len(replaced)} OSM replacements", flush=True)
    if not results:
        raise ValueError("No official buildings passed source/alignment checks")
    prepared = {"origin_epsg2326": ORIGIN.tolist(), "source_models": source_count,
                "official_buildings": sum(r["official_buildings"] for r in results),
                "textured_buildings": sum(r["textured_buildings"] for r in results),
                "osm_footprints_replaced": sum(r["osm_footprints_replaced"] for r in results),
                "official_triangles": sum(r["official_triangles"] for r in results),
                "start_detail": {"radius_m": START_DETAIL_RADIUS_M, "texture_limit_px": 2048,
                                 "atlases": sum(r["high_detail_atlases"] for r in results),
                                 "atlas_payload_bytes": sum(r["high_detail_atlas_payload_bytes"] for r in results)},
                "models": results, "buildings": provenance, "skipped": skipped,
                "skip_reasons": dict(Counter(row["reason"] for row in skipped)),
                "textured_variant_rejections": dict(textured_rejections),
                "material": "Native source-grey diffuse and mipmapped LandsD facade and roof atlases",
                "textured_source_folders": [p.relative_to(ROOT).as_posix() if p.is_relative_to(ROOT) else str(p)
                                             for p in textured_folders],
                "textured_source_sheets": sorted(current_sheets),
                "reused_regions": sorted(reusable),
                "source": "Lands Department 3D Visualisation Map BUILDING models",
                "runtime_test": "pending player test"}
    save(output / "prepared.json", prepared)
    save(output / "hk_full_manifest.json", {"track": "official_buildings", "files": {
        p.relative_to(output).as_posix(): digest(p) for p in sorted(output.rglob("*")) if p.is_file()}})
    return {key: value for key, value in prepared.items() if key not in {"models", "buildings", "skipped"}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-root", action="append", type=Path,
                        help="Extracted source folder containing nontextured_models_* folders. Repeat for more sources.")
    parser.add_argument("--source-root", type=Path, default=ROOT / "release_full_hk/content/tracks")
    parser.add_argument("--master", type=Path, default=MASTER)
    parser.add_argument("--textured-root", action="append", type=Path,
                        help="Extracted Individualised tiles, with SHEET/BUILDING/model/model.gltf folders.")
    parser.add_argument("--texture-cache", type=Path,
                        help="Existing verified official-building folder supplying cached facade DDS files.")
    parser.add_argument("--reuse-from", type=Path,
                        help="Existing verified official-building folder supplying unchanged regional KN5s.")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    regions = regional_inputs(args.source_root.resolve())
    folders = [folder.resolve() for folder in (args.model_root or DEFAULT_SOURCES)]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    cache_candidate = args.texture_cache if args.texture_cache is not None else args.output
    texture_cache = cache_candidate.resolve() if cache_candidate.is_dir() else None
    if texture_cache:
        verify_manifest(texture_cache)
    reuse_from = args.reuse_from.resolve() if args.reuse_from is not None else None
    with TemporaryDirectory(dir=args.output.parent, prefix=".official_buildings_") as temporary:
        staged = Path(temporary) / "buildings"
        summary = build(folders, regions, staged, [p.resolve() for p in (args.textured_root or [])],
                        texture_cache, master=args.master, reuse_from=reuse_from)
        publish(staged, args.output)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
