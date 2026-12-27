"""Assemble regional Hong Kong models into one metre-scale AC Practice track."""
import argparse
import configparser
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image, ImageDraw, ImageFont
import shapely as geo
from shapely.geometry import box

from build_hong_kong_tracks import MASTER, road_lines
from collect_build_data import ROOT, digest
from prepare_route_scenery import dds_mips
from research_quality_sources import save
from verify_track import scan, support

sys.path.insert(0, str(ROOT.parents[1] / "tools"))
from kn5_tools import Kn5


TRACK = "hk_full_hong_kong"
OUTPUT = ROOT / "release_hong_kong_map/content/tracks" / TRACK
ORIGIN = np.array([828000., 822000.])
FINISH_LIBRARY = ROOT / "source/finish_library"
CONTROL_PREFIXES = ("AC_PIT_", "AC_START_", "AC_HOTLAP_START_", "AC_TIME_")
VERSION = "0.4.3-single-map"
MINIMAP_SIZE = 16384


def verify_manifest(folder):
    manifest = json.loads((folder / "hk_full_manifest.json").read_text(encoding="utf-8"))
    if any(not (folder / name).is_file() or digest(folder / name) != value
           for name, value in manifest["files"].items()):
        raise ValueError(f"Package files differ from their recorded hashes: {folder}")
    actual = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}
    if actual != set(manifest["files"]) | {"hk_full_manifest.json"}:
        raise ValueError(f"Package contains additional files: {folder}")
    return manifest


def regional_inputs(source):
    regions = json.loads((ROOT / "gis/hong_kong_master/regions.json").read_text(encoding="utf-8"))["regions"]
    rows = []
    for region in regions:
        track = region["id"].lower().replace("hk_", "hk_full_")
        folder = source / track
        if not folder.exists():
            continue
        manifest = verify_manifest(folder)
        name = f"{track}.kn5"
        if name not in manifest["files"]:
            raise ValueError(f"Missing regional model: {folder / name}")
        rows.append({"id": track, "folder": folder, "model": folder / name,
                     "origin": np.asarray(region["origin_epsg2326"], dtype=float),
                     "bounds": region["bounds_epsg2326"]})
    if not rows:
        raise ValueError(f"No regional packages under {source}")
    rows.sort(key=lambda row: (row["id"] != "hk_full_e834_n816", row["id"]))
    return rows


def surface_texture_updates():
    """Build compact mipmapped asphalt and terrain textures for the full map."""
    updates = {}
    sources = (("asphalt_02/asphalt_02_diff_2k.jpg", "hk_asphalt.dds", None),
               ("aerial_grass_rock/aerial_grass_rock_diff_2k.jpg", "hk_ground.dds", (.58, .82, .63)))
    with TemporaryDirectory(prefix="hk_surface_textures_") as temporary:
        for source_name, texture_name, tint in sources:
            path = FINISH_LIBRARY / source_name
            if not path.is_file():
                raise ValueError(f"Missing {path}. Run scripts/fetch_finish_assets.py first.")
            with Image.open(path) as source:
                image = source.convert("RGB")
            if tint is not None:
                image = Image.fromarray((np.asarray(image) * tint).astype(np.uint8))
            output = Path(temporary) / texture_name
            dds_mips(image, output)
            updates[texture_name] = output.read_bytes()
    return updates


def apply_surface_textures(model, updates):
    """Use the photographed 3 m road and 15 m ground atlases without moving geometry."""
    replacements = {"hk_asphalt.png": "hk_asphalt.dds", "hk_ground.png": "hk_ground.dds"}
    road_materials = set()
    matched = set()
    for material_id, material in enumerate(model.materials):
        for mapping in material["maps"]:
            if mapping["texture"] in replacements:
                old = mapping["texture"]
                matched.add(old)
                mapping["texture"] = replacements[old]
                if old == "hk_asphalt.png":
                    road_materials.add(material_id)
    if matched != replacements.keys():
        raise ValueError("Regional model needs both asphalt and ground material bindings")
    for _, node in model.root.walk():
        if node.kind == 2 and node.material_id in road_materials:
            node.vertices[:, 6:8] *= 2.
    model.rebuild_prefix(updates)


def transform_region(row, destination, primary, replace_buildings=False, texture_updates=None, detailed_surfaces=None):
    model = Kn5(row["model"])
    if texture_updates:
        apply_surface_textures(model, texture_updates)
    replaced_nodes = 0
    if replace_buildings:
        if any(node.name.startswith("BLDG_") and parent != model.root.name
               for parent, node in model.root.walk()):
            raise ValueError("Building replacement expects flat regional building nodes")
        replaced_nodes = sum(node.name.startswith("BLDG_") for node in model.root.children)
        model.root.children = [node for node in model.root.children if not node.name.startswith("BLDG_")]
    offset = np.r_[row["origin"][0] - ORIGIN[0], 0., ORIGIN[1] - row["origin"][1]]
    surface_nodes_replaced = 0
    if detailed_surfaces and row["id"] in detailed_surfaces["affected_regions"]:
        from build_landsd_surfaces import crop_regional_surfaces
        surface_nodes_replaced = crop_regional_surfaces(model, detailed_surfaces["mask"], offset)
    road_triangles = []
    spawns = {}
    collapsed_triangles = 0
    if not np.array_equal(model.root.matrix, np.eye(4)):
        raise ValueError("Regional model root must be an identity transform")
    for _, node in model.root.walk():
        if node.kind == 1:
            if node.children:
                if not np.array_equal(node.matrix, np.eye(4)):
                    raise ValueError(f"Unsupported nested transform: {node.name}")
            else:
                matrix = np.frombuffer(node.payload, dtype="<f4").reshape(4, 4)
                matrix[3, :3] += offset
                if primary and node.name in {"AC_PIT_0", "AC_START_0", "AC_HOTLAP_START_0"}:
                    if detailed_surfaces:
                        from shapely.geometry import Point
                        if detailed_surfaces["mask"].covers(Point(matrix[3, [0, 2]])):
                            hit = support(matrix[3, :3], detailed_surfaces["road_triangles"])
                            if hit is None:
                                raise ValueError(f"Detailed road does not support {node.name}")
                            matrix[3, 1] = hit["surface_y_m"] + .04
                    spawns[node.name] = matrix[3, :3].copy()
            if not (primary and node.name.startswith(CONTROL_PREFIXES)):
                node.name = row["id"] + "_" + node.name
        elif node.kind == 2:
            node.vertices[:, :3] += offset
            # KN5 static-mesh trailer stores LODs, sphere centre and radius.
            centre = np.frombuffer(node.payload, dtype="<f4", count=3, offset=len(node.payload) - 17)
            centre += offset
            count_offset = node.vertex_offset + node.vertex_count * node.vertex_stride
            index_offset = count_offset + 4
            indices = np.frombuffer(node.payload, dtype="<u2", count=node.index_count,
                                    offset=index_offset).reshape(-1, 3)
            triangles = node.vertices[indices, :3].astype(float)
            edges = triangles[:, 1:] - triangles[:, :1]
            keep = np.linalg.norm(np.cross(edges[:, 0], edges[:, 1]), axis=1) >= 2e-8
            if primary and node.name.startswith("1ROAD"):
                road_triangles.append(triangles[keep])
            # Geographic clipping leaves tiny slivers that can collapse when
            # their vertices are rounded to float32 at the full-map offset.
            if not keep.all():
                kept_indices = indices[keep]
                collapsed_triangles += len(indices) - len(kept_indices)
                trailer = node.payload[index_offset + node.index_count * 2:]
                node.index_count = kept_indices.size
                node.payload = (node.payload[:count_offset] + struct.pack("<I", node.index_count)
                                + kept_indices.tobytes() + trailer)
            node.name += "_" + row["id"]
        else:
            raise ValueError("Regional map contains a skinned mesh")
    spawn_checks = {}
    if primary:
        if detailed_surfaces:
            road_triangles.append(detailed_surfaces["road_triangles"])
        if len(spawns) != 3 or not road_triangles:
            raise ValueError("The starting region needs all three Practice start nodes and road collision")
        road = np.concatenate(road_triangles)
        for name, point in spawns.items():
            hit = support(point, road)
            if not hit or not .02 <= hit["clearance_m"] <= .06:
                raise ValueError(f"Unsupported global spawn: {name}")
            for dx in (-.9, 0, .9):
                for dz in (-1.6, 0, 1.6):
                    if support(point + [dx, 0, dz], road) is None:
                        raise ValueError(f"Unsupported vehicle footprint around {name}")
            spawn_checks[name] = {"position_m": point.tolist(), **hit}
    model.write(destination)
    result = scan(destination, require_spawns=False)
    if not result["passed"]:
        raise ValueError(f"Serialized model failed verification: {result['errors']}")
    active_controls = {name for name in result["logical_nodes"] if name.startswith(CONTROL_PREFIXES)}
    if bool(active_controls) != primary:
        raise ValueError("Secondary region exposes duplicate game controls")
    for name, point in spawns.items():
        actual = result["logical_nodes"][name]["matrix"][12:15]
        if not np.allclose(actual, point, atol=.001):
            raise ValueError("Serialized spawn transform differs from checked geometry")
    return {
        "source_region": row["id"], "model": destination.name,
        "offset_m": offset.tolist(), "triangles": result["triangles"],
        "mesh_nodes": result["mesh_nodes"], "sha256": result["kn5_sha256"],
        "source_sha256": digest(row["model"]), "bytes": result["file_bytes"],
        "spawn_checks": spawn_checks, "collapsed_triangles_removed": collapsed_triangles,
        "replaced_building_nodes": replaced_nodes,
        "replaced_surface_nodes": surface_nodes_replaced,
    }


def draw_map_roads(draw, lines, region, west, north, scale):
    for _, line, width in lines:
        clipped = line.intersection(region)
        for part in geo.get_parts(clipped):
            if part.geom_type != "LineString" or part.length < .1:
                continue
            points = np.asarray(part.coords)
            pixels = np.column_stack(((points[:, 0] - west) / scale,
                                      (north - points[:, 1]) / scale))
            draw.line([tuple(point) for point in pixels], fill="white",
                      width=max(1, round(width / scale)))


def draw_map(rows, output, spawn, master=MASTER):
    (output / "data").mkdir(parents=True, exist_ok=True)
    (output / "ui").mkdir(parents=True, exist_ok=True)
    bounds = np.asarray([row["bounds"] for row in rows])
    west, south = bounds[:, :2].min(axis=0)
    east, north = bounds[:, 2:].max(axis=0)
    # Keep territory-wide road detail legible as the in-game map zooms in.
    size = MINIMAP_SIZE
    scale = max(east - west, north - south) / size
    image = Image.new("RGBA", (size, size))
    draw = ImageDraw.Draw(image)
    for row in rows:
        region_id = row["id"].replace("hk_full_", "HK_").upper()
        path = master / "regions" / region_id / "roads_grid.json"
        region = box(*row["bounds"])
        lines, _ = road_lines(json.loads(path.read_text(encoding="utf-8"))["roads"], region)
        draw_map_roads(draw, lines, region, west, north, scale)
    image.save(output / "map.png")
    image.resize((2048, 2048), Image.Resampling.LANCZOS).save(output / "ui/outline.png")
    (output / "data/map.ini").write_text(
        f"[PARAMETERS]\nWIDTH={size}\nHEIGHT={size}\nMARGIN=0\nSCALE_FACTOR={scale}\n"
        f"MAX_SIZE={size}\nX_OFFSET={ORIGIN[0]-west}\nZ_OFFSET={north-ORIGIN[1]}\nDRAWING_SIZE=10\n",
        encoding="utf-8")
    preview = Image.new("RGB", (1024, 1024), "#15313b")
    preview.paste("#a8d4c0", mask=image.resize(preview.size).getchannel("A"))
    draw = ImageDraw.Draw(preview)
    font = ImageFont.truetype("C:/Windows/Fonts/segoeui.ttf", 30)
    small = ImageFont.truetype("C:/Windows/Fonts/segoeui.ttf", 16)
    preview_scale = scale * size / preview.width
    px = (spawn[0] + ORIGIN[0] - west) / preview_scale
    py = (north - ORIGIN[1] + spawn[2]) / preview_scale
    draw.ellipse((px-6, py-6, px+6, py+6), fill="#ffca76")
    draw.rectangle((0, 0, 1024, 82), fill="#10232b")
    draw.text((22, 8), "HONG KONG 1:1 - FULL TERRITORY", fill="white", font=font)
    draw.text((24, 52), "Single-map development build | Practice | Start in Kowloon", fill="#b5cfc4", font=small)
    draw.rectangle((0, 968, 1024, 1024), fill="#f4f4ef")
    draw.text((16, 975), "Map from Lands Department | © Government of the Hong Kong SAR", fill="#24352f", font=small)
    draw.text((16, 999), "Roads © OpenStreetMap contributors", fill="#24352f", font=small)
    preview.save(output / "ui/preview.png")
    preview.save(output / "ui/preview.jpg", quality=92)
    return [west, south, east, north]


def official_inputs(folder, rows):
    if folder is None:
        return None
    verify_manifest(folder)
    prepared = json.loads((folder / "prepared.json").read_text(encoding="utf-8"))
    if prepared["origin_epsg2326"] != ORIGIN.tolist():
        raise ValueError("Official buildings use a different map origin")
    sources = {row["id"]: row for row in rows}
    seen = set()
    for row in prepared["models"]:
        region = row["region"]
        if region in seen or region not in sources:
            raise ValueError(f"Duplicate or unavailable official scenery region: {region}")
        seen.add(region)
        if digest(sources[region]["model"]) != row["source_kn5_sha256"]:
            raise ValueError(f"Rebuild official buildings for the changed source region: {region}")
        path = folder / row["file"]
        if path.parent.resolve() != folder.resolve() or digest(path) != row["sha256"]:
            raise ValueError("Invalid official scenery model path/hash")
        checks = scan(path, require_spawns=False)
        if not checks["passed"] or checks["physical_mesh_hashes"]:
            raise ValueError(f"Invalid official scenery: {checks['errors']}")
    return prepared


def write_models_ini(path, model_names):
    models = configparser.ConfigParser()
    models.optionxform = str
    for index, name in enumerate(model_names):
        models[f"MODEL_{index}"] = {"FILE": name, "POSITION": "0,0,0", "ROTATION": "0,0,0"}
    with path.open("w", encoding="utf-8") as stream:
        # Assetto Corsa's INI reader requires keys directly before the equals sign.
        models.write(stream, space_around_delimiters=False)


def detailed_surface_inputs(folder, rows):
    if folder is None:
        return None
    from shapely.geometry import shape
    verify_manifest(folder)
    prepared = json.loads((folder / "prepared.json").read_text(encoding="utf-8"))
    if prepared["origin_epsg2326"] != ORIGIN.tolist():
        raise ValueError("Detailed surfaces use a different map origin")
    sources = {row["id"]: row for row in rows}
    for region, sha in prepared["affected_regions"].items():
        if region not in sources or digest(sources[region]["model"]) != sha:
            raise ValueError(f"Rebuild detailed surfaces for the changed source region: {region}")
    for row in prepared["models"]:
        path = folder / row["model"]
        if path.parent.resolve() != folder.resolve() or digest(path) != row["sha256"]:
            raise ValueError("Invalid detailed-surface model path/hash")
        checks = scan(path, require_spawns=False)
        if not checks["passed"] or not checks["physical_mesh_hashes"]:
            raise ValueError(f"Invalid detailed road/ground collision: {checks['errors']}")
    with np.load(folder / "road_collision.npz") as data:
        triangles = data["triangles"].copy()
    if triangles.ndim != 3 or triangles.shape[1:] != (3, 3) or not np.isfinite(triangles).all():
        raise ValueError("Invalid detailed road collision reference")
    return prepared | {"mask": shape(prepared["replacement_mask_game_xz"]), "road_triangles": triangles}


def scenery_road_reference(surface_folder, master=MASTER):
    prepared = json.loads((surface_folder / "prepared.json").read_text(encoding="utf-8"))
    return {"origin_epsg2326": prepared["origin_epsg2326"],
            "replacement_mask_game_xz": prepared.get("source_mask_game_xz", prepared["replacement_mask_game_xz"]),
            "roads_grid_sha256": {region: digest(master / "regions" /
                region.replace("hk_full_", "HK_").upper() / "roads_grid.json")
                for region in sorted(prepared["affected_regions"])},
            "clearance_terrain_sha256": digest(master / "hk_terrain_5m.npz")}


def flyover_inputs(folder, surface_folder):
    if folder is None:
        return None
    verify_manifest(folder)
    review = json.loads((folder / "review.json").read_text(encoding="utf-8"))
    if review["origin_epsg2326"] != ORIGIN.tolist():
        raise ValueError("Argyle flyover candidate uses a different map origin")
    model_path = folder / review["model"]
    if model_path.parent.resolve() != folder.resolve() or digest(model_path) != review["sha256"]:
        raise ValueError("Invalid Argyle flyover model path/hash")
    checks = scan(model_path, require_spawns=False)
    if not checks["passed"] or not checks["physical_mesh_hashes"]:
        raise ValueError(f"Invalid Argyle flyover collision: {checks['errors']}")
    if surface_folder is None or not (surface_folder / "argyle_deck_clearance.json").is_file():
        raise ValueError("Argyle flyover packaging requires terrain-clearance surfaces")
    clearance = json.loads((surface_folder / "argyle_deck_clearance.json").read_text(encoding="utf-8"))
    manifest_sha = digest(folder / "hk_full_manifest.json")
    recorded = set(clearance.get("deck_manifest_sha256s", {}).values())
    if clearance.get("deck_manifest_sha256"):
        recorded.add(clearance["deck_manifest_sha256"])
    if manifest_sha not in recorded:
        raise ValueError(f"Rebuild terrain-clearance surfaces for flyover candidate {folder.name}")
    return review | {"triangles": checks["triangles"], "mesh_nodes": checks["mesh_nodes"],
                     "bytes": checks["file_bytes"]}


def scenery_inputs(scenery_folder, surface_folder, master=MASTER):
    if scenery_folder is None:
        return None
    if surface_folder is None:
        raise ValueError("Roadside scenery requires detailed LandsD surfaces")
    verify_manifest(scenery_folder)
    scenery = json.loads((scenery_folder / "scenery_report.json").read_text(encoding="utf-8"))
    if scenery.get("origin_epsg2326") != ORIGIN.tolist():
        raise ValueError("Roadside scenery uses a different map origin")
    surface_ref = scenery_road_reference(surface_folder, master=master)
    from shapely.geometry import shape
    surface_mask = shape(surface_ref["replacement_mask_game_xz"]).buffer(1e-3)
    entries = scenery.get("models")
    if entries is None:
        if scenery.get("road_reference") != surface_ref:
            raise ValueError("Rebuild roadside scenery against the selected road footprint and clearance terrain")
        entries = [scenery]
    else:
        for entry in entries:
            ref = entry.get("road_reference", {})
            if (ref.get("origin_epsg2326") != ORIGIN.tolist()
                    or ref.get("clearance_terrain_sha256") != surface_ref["clearance_terrain_sha256"]
                    or not ref.get("roads_grid_sha256")
                    or any(surface_ref["roads_grid_sha256"].get(region) != sha
                           for region, sha in ref["roads_grid_sha256"].items())
                    or not surface_mask.covers(shape(ref["replacement_mask_game_xz"]))):
                raise ValueError(f"Rebuild roadside scenery cluster {entry.get('model')} for the selected surfaces")
    validated = []
    for entry in entries:
        path = scenery_folder / entry["model"]
        if path.parent.resolve() != scenery_folder.resolve() or digest(path) != entry["kn5_sha256"]:
            raise ValueError(f"Invalid roadside scenery model path/hash: {entry['model']}")
        checks = scan(path, require_spawns=False)
        if not checks["passed"] or checks["physical_mesh_hashes"]:
            raise ValueError(f"Invalid roadside scenery {entry['model']}: {checks['errors']}")
        validated.append(entry)
    return {
        "entries": validated,
        "triangles": sum(entry["triangles"] for entry in validated),
        "mesh_nodes": sum(entry["mesh_nodes"] for entry in validated),
        "texture_gpu_payload_bytes": sum(entry["texture_gpu_payload_bytes"] for entry in validated),
        "multi_cluster": "models" in scenery,
    }


def build(rows, output, official_folder=None, photographed_surfaces=False, surface_folder=None,
          scenery_folder=None, flyover_folders=None, master=MASTER):
    if isinstance(flyover_folders, Path):
        flyover_folders = [flyover_folders]
    official = official_inputs(official_folder, rows)
    replacements = {row["region"]: row for row in official["models"]} if official else {}
    detailed = detailed_surface_inputs(surface_folder, rows)
    flyovers = [(folder, flyover_inputs(folder, surface_folder)) for folder in (flyover_folders or ())]
    scenery = scenery_inputs(scenery_folder, surface_folder, master=master) if scenery_folder else None
    output.mkdir()
    (output / "data").mkdir()
    (output / "ui").mkdir()
    results = []
    texture_updates = surface_texture_updates() if photographed_surfaces else None
    for index, row in enumerate(rows):
        result = transform_region(row, output / (row["id"] + ".kn5"), primary=index == 0,
                                  replace_buildings=row["id"] in replacements,
                                  texture_updates=texture_updates, detailed_surfaces=detailed)
        results.append(result)
        print(f"Verified {index+1}/{len(rows)}: {row['id']}", flush=True)
    regional_results = results.copy()
    if official:
        for row in official["models"]:
            shutil.copy2(official_folder / row["file"], output / row["file"])
            results.append({"model": row["file"], "sha256": row["sha256"],
                            "triangles": row["triangles"], "mesh_nodes": row["mesh_nodes"],
                            "bytes": row["bytes"], "role": "official_and_remaining_fallback_buildings"})
        save(output / "official_buildings_report.json", official)
    if detailed:
        for row in detailed["models"]:
            shutil.copy2(surface_folder / row["model"], output / row["model"])
            results.append({key: value for key, value in row.items() if key != "source_hashes"})
        save(output / "landsd_surfaces_report.json", {key: value for key, value in detailed.items()
                                                      if key not in {"mask", "road_triangles"}})
    if flyovers:
        reports = []
        for folder, flyover in flyovers:
            shutil.copy2(folder / flyover["model"], output / flyover["model"])
            results.append({"model": flyover["model"], "sha256": flyover["sha256"],
                            "triangles": flyover["triangles"], "mesh_nodes": flyover["mesh_nodes"],
                            "bytes": flyover["bytes"], "role": "survey_backed_flyover_deck"})
            reports.append({key: value for key, value in flyover.items()
                            if key not in {"triangles", "mesh_nodes", "bytes"}})
        save(output / "argyle_flyover_report.json", reports[0] if len(reports) == 1 else {"flyovers": reports})
    if scenery:
        for entry in scenery["entries"]:
            shutil.copy2(scenery_folder / entry["model"], output / entry["model"])
            results.append({"model": entry["model"], "sha256": entry["kn5_sha256"],
                            "triangles": entry["triangles"], "mesh_nodes": entry["mesh_nodes"],
                            "bytes": entry["file_bytes"], "role": "landsd_textured_roadside_scenery"})
        if (scenery_folder / "decimation_report.json").is_file():
            shutil.copy2(scenery_folder / "decimation_report.json", output / "landsd_scenery_report.json")
        elif scenery["multi_cluster"]:
            shutil.copy2(scenery_folder / "scenery_report.json", output / "landsd_scenery_report.json")
    write_models_ini(output / "models.ini", (row["model"] for row in results))
    for name in ("surfaces.ini", "lighting.ini"):
        shutil.copy2(rows[0]["folder"] / "data" / name, output / "data" / name)
    shutil.copy2(ROOT / "ATTRIBUTION.md", output / "ATTRIBUTION.md")
    spawn = regional_results[0]["spawn_checks"]["AC_PIT_0"]["position_m"]
    bounds = draw_map(rows, output, spawn, master=master)
    km = sum(float(json.loads((row["folder"] / "ui/ui_track.json").read_text(encoding="utf-8"))
                   ["length"].split()[0]) for row in rows)
    version = VERSION + ("-photographed-surfaces" if photographed_surfaces else "")
    if official:
        version += "-official-buildings"
    if detailed:
        version += "-landsd-surfaces"
    if flyovers:
        version += f"-{len(flyovers)}flyovers" if len(flyovers) > 1 else "-argyle-flyover"
    if scenery:
        version += f"-scenery{len(scenery['entries'])}" if scenery["multi_cluster"] else "-scenery"
    save(output / "ui/ui_track.json", {
        "name": "Hong Kong 1:1 - Full Territory", "country": "Hong Kong", "city": "Hong Kong",
        "run": "Free roam", "tags": ["Hong Kong", "freeroam", "practice"], "pitboxes": "1",
        "length": f"{km:.0f} km mapped road lines", "width": "Variable",
        "author": "HK 1:1 Project", "version": version,
        "description": f"Single Practice map with {len(rows)} regional models in shared metre coordinates. "
        "Start in Kowloon. OSM roads and simplified buildings on Lands Department terrain. "
        + ("Photographed asphalt and ground textures. " if photographed_surfaces else "") +
        (f"Includes {official['official_buildings']} native LandsD building models in selected areas, "
         f"{official.get('textured_buildings', 0)} with source façades. " if official else "") +
        (f"Photographed LandsD terrain and terrain-fitted road collision across {len(detailed['models'])} surface models. " if detailed else "") +
        (f"Includes {len(flyovers)} surveyed flyover model(s). " if flyovers else "") +
        (f"Native textured vegetation, infrastructure and roadside scenery across {len(scenery['entries'])} cluster model(s). " if scenery else "") +
        "Remaining bridge decks, tunnels, detailed scenery and complete route connectivity require further authoring.",
    })
    report = {"track": TRACK, "version": version, "region_count": len(rows),
              "road_line_km_rounded_from_region_metadata": round(km, 1),
              "triangles": sum(row["triangles"] for row in results),
              "model_bytes": sum(row["bytes"] for row in results),
              "origin_epsg2326": ORIGIN.tolist(), "bounds_epsg2326": bounds,
              "spawn_region": rows[0]["id"], "models": results,
              "runtime_test": "pending player test", "offline_checks_passed": True}
    if photographed_surfaces:
        report["surface_textures"] = {
                  "asphalt": {"texture": "hk_asphalt.dds", "source": "Poly Haven asphalt_02",
                              "physical_repeat_m": 3, "mipmapped_bc1": True},
                  "ground": {"texture": "hk_ground.dds", "source": "Poly Haven aerial_grass_rock",
                             "physical_repeat_m": 15, "mipmapped_bc1": True},
                  "region_count": len(rows),
                  "visual_changes_only": True,
        }
    if official:
        report["official_buildings"] = {key: official[key] for key in
            ("source_models", "official_buildings",
             "osm_footprints_replaced", "official_triangles", "skip_reasons")}
        report["official_buildings"]["textured_buildings"] = official.get("textured_buildings", 0)
        if "start_detail" in official:
            report["official_buildings"]["start_detail"] = official["start_detail"]
    if detailed:
        report["landsd_surfaces"] = {"sheets": [row["sheet"] for row in detailed["models"]],
                                    "road_triangles": len(detailed["road_triangles"]),
                                    "transition_width_m": detailed["transition_width_m"]}
    if flyovers:
        report["flyovers"] = [{"model": f["model"], "sha256": f["sha256"],
                               "triangles": f["triangles"], "mesh_nodes": f["mesh_nodes"],
                               "carriageways": len(f["carriageways"])} for _, f in flyovers]
        if len(flyovers) == 1:
            report["argyle_flyover"] = report["flyovers"][0]
    if scenery:
        report["landsd_scenery"] = {"models": [entry["model"] for entry in scenery["entries"]],
                                    "triangles": scenery["triangles"], "mesh_nodes": scenery["mesh_nodes"],
                                    "texture_gpu_payload_bytes": scenery["texture_gpu_payload_bytes"]}
    save(output / "build_report.json", report)
    (output / "TESTING.txt").write_text(
        "HONG KONG 1:1 - FULL TERRITORY\n\n"
        "Content Manager > Drive > Single > Practice\n"
        "Track: Hong Kong 1:1 - Full Territory (hk_full_hong_kong)\n"
        "Use one car, daylight and start from the pits in Kowloon.\n"
        "Drive forward, check steering and braking, then try Return to pits.\n"
        "This development map contains all assembled regions in one session.\n"
        + (f"Includes {official['official_buildings']} LandsD building models in selected areas.\n" if official else "") +
        "Bridges, tunnels and some connecting roads still require authoring.\n"
        "Road/building scenery is simplified. In-game loading and FPS need testing.\n"
        "Send the session log or a screenshot if loading fails.\n", encoding="utf-8")
    save(output / "hk_full_manifest.json", {"track": TRACK, "files": {
        p.relative_to(output).as_posix(): digest(p) for p in sorted(output.rglob("*")) if p.is_file()}})
    verify_manifest(output)
    return report


def publish(source, destination):
    """Validate a complete staged package before a same-volume directory swap."""
    verify_manifest(source)
    if source.resolve() == destination.resolve():
        raise ValueError("Package source and destination must differ")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        verify_manifest(destination)
    with TemporaryDirectory(dir=destination.parent, prefix=".hk_full_install_") as temporary:
        staged = Path(temporary) / TRACK
        previous = Path(temporary) / "previous"
        shutil.copytree(source, staged)
        verify_manifest(staged)
        if destination.exists():
            destination.rename(previous)
        try:
            staged.rename(destination)
        except Exception:
            if previous.exists():
                previous.rename(destination)
            raise
    verify_manifest(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=ROOT / "release_full_hk/content/tracks")
    parser.add_argument("--master", type=Path, default=MASTER)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--install-root", type=Path, help="Assetto Corsa root to install into")
    parser.add_argument("--official-buildings", type=Path,
                        help="Prepared building folder from build_official_buildings.py")
    parser.add_argument("--photographed-surfaces", action="store_true",
                        help="Use the downloaded Poly Haven asphalt and ground textures")
    parser.add_argument("--landsd-surfaces", type=Path,
                        help="Prepared photographed terrain and road collision from build_landsd_surfaces.py")
    parser.add_argument("--landsd-scenery", type=Path,
                        help="Prepared textured vegetation and roadside scenery from prepare_landsd_scenery.py")
    parser.add_argument("--argyle-flyover", "--flyover", dest="flyovers", action="append", type=Path,
                        help="Prepared survey-backed flyover candidate folder(s). Repeat for multiple bridges.")
    args = parser.parse_args()
    if args.install_root:
        if not (args.install_root / "acs.exe").is_file() or not (args.install_root / "content/tracks").is_dir():
            parser.error("The game folder needs acs.exe and content/tracks")
        running = subprocess.check_output(["tasklist", "/FO", "CSV", "/NH"], text=True)
        if '"acs.exe"' in running.lower() or '"acs_x86.exe"' in running.lower():
            parser.error("Close Assetto Corsa before installing")
    source = args.source_root.resolve()
    if source == args.output.resolve() or source in args.output.resolve().parents:
        parser.error("Output must be outside the source region directory")
    rows = regional_inputs(source)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent, prefix=".hong_kong_") as temporary:
        staged = Path(temporary) / TRACK
        summary = build(rows, staged, args.official_buildings, args.photographed_surfaces,
                        args.landsd_surfaces, args.landsd_scenery, args.flyovers, master=args.master)
        publish(staged, args.output)
    if args.install_root:
        publish(args.output, args.install_root / "content/tracks" / TRACK)
    print(json.dumps({key: value for key, value in summary.items() if key != "models"}, indent=2))


if __name__ == "__main__":
    main()
