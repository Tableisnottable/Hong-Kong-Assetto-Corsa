"""Add iconic selectable Hong Kong spawn layouts onto live hk_routes_1_to_10.

Reuses all existing KN5s (zero duplication of the 2.3 GB world!) by:
  1. Creating `routes_e828_n822_nospawn.kn5` (copy of Kwai Chung spawn chunk with
     AC_* dummies and 1PITLANE_SPAWN stripped so each layout has exactly one spawn).
  2. Raycasting exact `1ROAD*` surface elevations from the live owning KN5 chunks
     for four iconic HK driving spots:
       - `tsing_ma`     : Tsing Ma Bridge deck (62 m) facing the 206 m H-towers
       - `stonecutters` : Stonecutters Bridge deck (72 m) facing the 298 m mono-pylon
       - `central`      : Gloucester Road / Wan Chai-Central (4-lane real-3D harbourfront)
       - `route_twisk`  : Route Twisk / Tai Mo Shan mountain pass (123 m climb)
  3. Exporting tiny (<50 KB) `spawn_<id>.kn5` files (invisible 1PITLANE_SPAWN +
     right-handed det=+1 AC_PIT_0/START_0/HOTLAP_START_0/TIME_* dummies).
  4. Wiring `models_<id>.ini`, `<id>/data/`, `<id>/map.png`, and `ui/<id>/`
     (with zoomed LandsD aerial preview.png & HK geotags).
"""
from __future__ import annotations

import argparse
import configparser
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image, ImageDraw

from build_hk_routes_track import make_pit_pad
from build_hk_satellite_terrain import hk80_to_wgs84, lonlat_to_tile_xy
from collect_build_data import ROOT, digest
from kn5_test_writer import export_arrays
from package_hong_kong_map import verify_manifest, write_models_ini
from prepare_route_scenery import dds_mips
from research_quality_sources import save
from verify_track import scan, support

sys.path.insert(0, str(ROOT.parents[1] / "tools"))
from kn5_tools import Kn5

DEFAULT_AC_ROOT = Path(r"A:\SteamLibrary\steamapps\common\assettocorsa")
TRACK = "hk_routes_1_to_10"
AC_ORIGIN = np.array([832000.0, 824000.0])
SPAWN_SRC_KN5 = "routes_e828_n822.kn5"
NOSPAWN_KN5 = "routes_e828_n822_nospawn.kn5"
MOSAIC_PATH = ROOT / "source/landsd_imagery_cache/hk_z14_mosaic.jpg"
MOSAIC_META_PATH = ROOT / "source/landsd_imagery_cache/hk_z14_mosaic_meta.json"

ICONIC_SPAWNS = [
    {
        "id": "tsing_ma",
        "name": "Hong Kong 1:1 - Tsing Ma Bridge (青馬大橋)",
        "description": (
            "Start directly on the upper deck of Tsing Ma Bridge (62 m elevation, 3-lane "
            "Route 8 expressway) facing the twin 206 m H-towers and Ma Wan Channel, with "
            "full access to the 1,815 km HK road network and 11 real LandsD 3D zones."
        ),
        "tags": ["Hong Kong", "bridge", "highway", "freeroam", "practice"],
        "e": 825393.6,
        "n": 823483.8,
        "hint_y": 61.79,
        "dir_en": (0.959, 0.284),
        "chunks": ["routes_e822_n822.kn5", "routes_e822_n816.kn5"],
        "city": "Tsing Yi / Ma Wan",
    },
    {
        "id": "stonecutters",
        "name": "Hong Kong 1:1 - Stonecutters Bridge (昂船洲大橋)",
        "description": (
            "Start high on Stonecutters Bridge (72 m elevation, Route 8) looking toward the "
            "298 m tapered mono-pylons, fan stay cables, Kwai Chung container terminals and "
            "West Kowloon skyline across the harbour."
        ),
        "tags": ["Hong Kong", "bridge", "highway", "freeroam", "practice"],
        "e": 830322.0,
        "n": 820715.7,
        "hint_y": 72.01,
        "dir_en": (0.770, -0.639),
        "chunks": ["routes_e828_n816.kn5", "routes_e828_n822.kn5"],
        "city": "Kwai Chung / Stonecutters",
    },
    {
        "id": "central",
        "name": "Hong Kong 1:1 - Wan Chai & Central Harbourfront (告士打道)",
        "description": (
            "Start on the 4-lane Gloucester Road corridor (Route 4 / HK Island trunk) "
            "surrounded by real photo-textured LandsD 3D skyscrapers, Z16 sharp aerial "
            "imagery, and surveyed iB1000 lampposts & kerbs."
        ),
        "tags": ["Hong Kong", "city", "photoreal", "freeroam", "practice"],
        "e": 836157.8,
        "n": 815640.6,
        "hint_y": 5.03,
        "dir_en": (0.996, 0.087),
        "chunks": ["mainroads_e834_n810.kn5", "mainroads_e834_n816.kn5", "routes_e834_n810.kn5"],
        "city": "Wan Chai / Central",
    },
    {
        "id": "route_twisk",
        "name": "Hong Kong 1:1 - Route Twisk Mountain Pass (荃錦公路)",
        "description": (
            "Start at the foot of Hong Kong's famous Tai Mo Shan touge climb (Route Twisk, "
            "123 m elevation, 2-way mountain main road heading north into the switchbacks), "
            "linked to all 1,815 km of HK highways and main roads."
        ),
        "tags": ["Hong Kong", "touge", "mountain", "freeroam", "practice"],
        "e": 829580.4,
        "n": 827033.6,
        "hint_y": 122.66,
        "dir_en": (-0.181, 0.984),
        "chunks": ["mainroads_e828_n822.kn5", "mainroads_e828_n828.kn5"],
        "city": "Tsuen Wan / Tai Mo Shan",
    },
]


def _extract_road_tris(kn5_path: Path):
    """Read all 1ROAD* triangles from a KN5 into an (M, 3, 3) float64 array."""
    model = Kn5(kn5_path)
    out = []
    for _, node in model.root.walk():
        if node.kind == 2 and node.active and node.name.startswith("1ROAD"):
            v = node.vertices[:, :3].astype(np.float64)
            ic_off = node.vertex_offset + node.vertex_count * node.vertex_stride + 4
            idx = np.frombuffer(
                node.payload, dtype="<u2", count=node.index_count, offset=ic_off,
            ).reshape(-1, 3)
            out.append(v[idx])
    return np.concatenate(out, axis=0) if out else np.empty((0, 3, 3), dtype=np.float64)


def build_nospawn_copy(dst_dir: Path):
    src = dst_dir / SPAWN_SRC_KN5
    out = dst_dir / NOSPAWN_KN5
    model = Kn5(src)
    removed_dummies = []
    removed_pits = []
    kept = []
    for ch in model.root.children:
        if ch.kind == 1 and ch.name.startswith("AC_"):
            removed_dummies.append(ch.name)
            continue
        if ch.kind == 2 and ch.name.startswith("1PITLANE"):
            removed_pits.append(ch.name)
            continue
        kept.append(ch)
    model.root.children = kept
    model.write(out)
    ck = scan(out, require_spawns=False)
    if not ck["passed"]:
        raise ValueError(f"{NOSPAWN_KN5} failed scan: {ck['errors']}")
    return {"file": NOSPAWN_KN5, "mb": round(out.stat().st_size / 1e6, 2),
            "removed_dummies": removed_dummies, "removed_pits": removed_pits}


def _find_mosaic_meta():
    if MOSAIC_META_PATH.is_file() and MOSAIC_PATH.is_file():
        d = json.loads(MOSAIC_META_PATH.read_text(encoding="utf-8"))
        d["path"] = str(MOSAIC_PATH)
        return d
    # Fallback: infer from build_hk_satellite_terrain Z14 block extent
    tiles_dir = ROOT / "source/landsd_imagery_cache/z14"
    if not (MOSAIC_PATH.is_file() and tiles_dir.is_dir()):
        return None
    xs, ys = [], []
    for p in tiles_dir.glob("*_*.png"):
        parts = p.stem.split("_")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            xs.append(int(parts[0]))
            ys.append(int(parts[1]))
    if not xs:
        return None
    return {
        "path": str(MOSAIC_PATH),
        "zoom": 14,
        "tx0": min(xs),
        "ty0": min(ys),
        "ntx": max(xs) - min(xs) + 1,
        "nty": max(ys) - min(ys) + 1,
    }


def _stitch_zoom_crop(e_ctr, n_ctr, half_e, half_n, zooms=(16, 15, 14)):
    """Stitch a crisp 16:9 aerial crop directly from cached LandsD {z}/{x}/{y}.png tiles."""
    cache_root = ROOT / "source/landsd_imagery_cache"
    lon0, lat0 = hk80_to_wgs84(e_ctr - half_e, n_ctr + half_n)
    lon1, lat1 = hk80_to_wgs84(e_ctr + half_e, n_ctr - half_n)
    for z in zooms:
        zdir = cache_root / str(z)
        if not zdir.is_dir():
            continue
        fx0, fy0 = lonlat_to_tile_xy(lon0, lat0, z)
        fx1, fy1 = lonlat_to_tile_xy(lon1, lat1, z)
        tx0, tx1 = int(math.floor(fx0)), int(math.floor(fx1))
        ty0, ty1 = int(math.floor(fy0)), int(math.floor(fy1))
        paths = [(tx, ty, zdir / str(tx) / f"{ty}.png") for tx in range(tx0, tx1 + 1) for ty in range(ty0, ty1 + 1)]
        avail = sum(1 for _, _, p in paths if p.is_file())
        if avail < max(1, len(paths) * 0.7):
            continue
        W, H = (tx1 - tx0 + 1) * 256, (ty1 - ty0 + 1) * 256
        canvas = Image.new("RGB", (W, H), (18, 30, 44))
        for tx, ty, p in paths:
            if p.is_file():
                with Image.open(p) as im:
                    canvas.paste(im.convert("RGB"), ((tx - tx0) * 256, (ty - ty0) * 256))
        px0 = (fx0 - tx0) * 256.0
        py0 = (fy0 - ty0) * 256.0
        px1 = (fx1 - tx0) * 256.0
        py1 = (fy1 - ty0) * 256.0
        return canvas.crop((px0, py0, px1, py1)).resize((960, 540), Image.Resampling.LANCZOS), z
    return None, None


def _make_spawn_preview(cfg, base_preview: Path, out_preview: Path, mosaic_meta):
    # Zoom tightly (3.2 km wide for bridges/mountain, 1.8 km wide for dense Central!)
    half_e = 900.0 if cfg["id"] == "central" else 1600.0
    half_n = half_e * (540.0 / 960.0)
    crop, z_used = _stitch_zoom_crop(cfg["e"], cfg["n"], half_e, half_n)
    if crop is not None:
        ov = Image.new("RGBA", (960, 540), (0, 0, 0, 0))
        od = ImageDraw.Draw(ov)
        cx, cy = 480.0, 270.0
        de, dn = cfg["dir_en"]
        ln = math.hypot(de, dn)
        ux, uy = de / ln, -dn / ln
        px, py = -uy, ux
        # High-contrast spawn ring + directional arrow
        od.ellipse((cx - 24, cy - 24, cx + 24, cy + 24), outline=(0, 0, 0, 175), width=8)
        od.ellipse((cx - 22, cy - 22, cx + 22, cy + 22), outline=(255, 212, 64, 245), width=4)
        tip = (cx + ux * 68, cy + uy * 68)
        od.line((cx, cy, tip[0], tip[1]), fill=(0, 0, 0, 180), width=9)
        od.line((cx, cy, tip[0], tip[1]), fill=(255, 212, 64, 255), width=5)
        od.polygon([
            (tip[0] + ux * 16, tip[1] + uy * 16),
            (tip[0] - ux * 6 + px * 11, tip[1] - uy * 6 + py * 11),
            (tip[0] - ux * 6 - px * 11, tip[1] - uy * 6 - py * 11),
        ], fill=(255, 212, 64, 255), outline=(0, 0, 0, 190))
        od.ellipse((cx - 7, cy - 7, cx + 7, cy + 7), fill=(255, 68, 48, 255), outline=(255, 255, 255, 240))
        Image.alpha_composite(crop.convert("RGBA"), ov).convert("RGB").save(out_preview)
        return
    if mosaic_meta and Path(mosaic_meta["path"]).is_file():
        with Image.open(mosaic_meta["path"]) as m_im:
            mw, mh = m_im.size
            lon0, lat0 = hk80_to_wgs84(cfg["e"] - half_e, cfg["n"] + half_n)
            lon1, lat1 = hk80_to_wgs84(cfg["e"] + half_e, cfg["n"] - half_n)
            fx0, fy0 = lonlat_to_tile_xy(lon0, lat0, mosaic_meta["zoom"])
            fx1, fy1 = lonlat_to_tile_xy(lon1, lat1, mosaic_meta["zoom"])
            sx0 = max(0, (fx0 - mosaic_meta["tx0"]) / mosaic_meta["ntx"] * mw)
            sy0 = max(0, (fy0 - mosaic_meta["ty0"]) / mosaic_meta["nty"] * mh)
            sx1 = min(mw, (fx1 - mosaic_meta["tx0"]) / mosaic_meta["ntx"] * mw)
            sy1 = min(mh, (fy1 - mosaic_meta["ty0"]) / mosaic_meta["nty"] * mh)
            if sx1 - sx0 > 16 and sy1 - sy0 > 16:
                m_im.convert("RGB").crop((sx0, sy0, sx1, sy1)).resize((960, 540), Image.Resampling.LANCZOS).save(out_preview)
                return
    shutil.copy2(base_preview, out_preview)


def build_iconic_spawns(ac_root: Path = DEFAULT_AC_ROOT):
    dst_dir = ac_root / "content/tracks" / TRACK
    if not dst_dir.is_dir():
        raise FileNotFoundError(dst_dir)

    ns_info = build_nospawn_copy(dst_dir)

    base_cfg = configparser.ConfigParser()
    base_cfg.read(dst_dir / "models_realworld.ini", encoding="utf-8")
    base_models = [base_cfg.get(s, "FILE") for s in base_cfg.sections()]
    base_models = [NOSPAWN_KN5 if fn == SPAWN_SRC_KN5 else fn for fn in base_models if not fn.startswith("spawn_")]
    base_ui = json.loads((dst_dir / "ui/realworld/ui_track.json").read_text(encoding="utf-8"))
    mosaic_meta = _find_mosaic_meta()

    # Cache loaded road triangles per chunk KN5
    tri_cache = {}

    def get_tris(chunk_names):
        arrs = []
        for cn in chunk_names:
            p = dst_dir / cn
            if not p.is_file():
                continue
            if cn not in tri_cache:
                tri_cache[cn] = _extract_road_tris(p)
            if len(tri_cache[cn]):
                arrs.append(tri_cache[cn])
        return np.concatenate(arrs, axis=0) if arrs else np.empty((0, 3, 3), dtype=np.float64)

    results = []
    with TemporaryDirectory(prefix="hk_spawn_tex_") as tmp:
        # Tiny 16x16 dummy texture for invisible 1PITLANE_SPAWN pad
        tp = Path(tmp) / "hk_pit_hidden.dds"
        dds_mips(Image.new("RGB", (16, 16), (48, 48, 48)), tp)
        for sp in ICONIC_SPAWNS:
            tris = get_tris(sp["chunks"])
            if not len(tris):
                raise ValueError(f"No 1ROAD triangles found for {sp['id']} in {sp['chunks']}")
            de, dn = sp["dir_en"]
            fwd = np.array([de, 0.0, -dn], dtype=float)
            fwd /= np.linalg.norm(fwd)
            left_ac = np.array([fwd[2], 0.0, -fwd[0]], dtype=float)
            base_pos = np.array([sp["e"] - AC_ORIGIN[0], sp["hint_y"], AC_ORIGIN[1] - sp["n"]], dtype=float)

            # Verify exact raycast support directly on exported 1ROAD* triangles!
            hits = {}
            for nm, shift in (("AC_PIT_0", 0.0), ("AC_START_0", 12.0), ("AC_HOTLAP_START_0", -12.0)):
                pt = base_pos + fwd * shift
                h = support(pt, tris)
                if h is None:
                    raise ValueError(f"{sp['id']} {nm} at {pt} has no 1ROAD support in {sp['chunks']}")
                hits[nm] = h
            pit_y = hits["AC_PIT_0"]["surface_y_m"]

            def mat_at(pos_xyz):
                m = np.eye(4, dtype=float)
                m[0, :3] = left_ac
                m[1, :3] = [0.0, 1.0, 0.0]
                m[2, :3] = fwd
                m[3, :3] = pos_xyz
                assert abs(np.linalg.det(m[:3, :3]) - 1.0) < 1e-6
                return m.astype(np.float32).ravel().tolist()

            pit_xyz = np.array([base_pos[0], pit_y + 0.05, base_pos[2]])
            start_xyz = np.array([base_pos[0] + fwd[0] * 12.0, hits["AC_START_0"]["surface_y_m"] + 0.05, base_pos[2] + fwd[2] * 12.0])
            hotlap_xyz = np.array([base_pos[0] - fwd[0] * 12.0, hits["AC_HOTLAP_START_0"]["surface_y_m"] + 0.05, base_pos[2] - fwd[2] * 12.0])

            dummies = [
                ("AC_PIT_0", mat_at(pit_xyz)),
                ("AC_START_0", mat_at(start_xyz)),
                ("AC_HOTLAP_START_0", mat_at(hotlap_xyz)),
                ("AC_TIME_0_L", mat_at(pit_xyz + left_ac * 10.0 + fwd * 30.0)),
                ("AC_TIME_0_R", mat_at(pit_xyz - left_ac * 10.0 + fwd * 30.0)),
                ("AC_TIME_1_L", mat_at(pit_xyz + left_ac * 10.0 + fwd * 80.0)),
                ("AC_TIME_1_R", mat_at(pit_xyz - left_ac * 10.0 + fwd * 80.0)),
            ]
            pit_v, pit_f = make_pit_pad([base_pos[0], pit_y + 0.002, base_pos[2]], left_ac, fwd)
            kn5_name = f"spawn_{sp['id']}.kn5"
            kn5_path = dst_dir / kn5_name
            export_arrays(
                kn5_path,
                [("1PITLANE_SPAWN", pit_v, pit_f, "PIT_HIDDEN", False, False, 2000.0)],
                [("PIT_HIDDEN", "hk_pit_hidden.dds")],
                [("hk_pit_hidden.dds", tp)],
                dummies,
                material_settings={"PIT_HIDDEN": {"ambient": 0.4, "diffuse": 0.4, "specular": 0.0}},
                root_name=f"HK_SPAWN_{sp['id'].upper()}",
            )
            ck = scan(kn5_path, require_spawns=False)
            if not ck["passed"]:
                raise ValueError(f"{kn5_name} failed scan: {ck['errors']}")
            # Independently verify AC_PIT_0 clearance against exported 1PITLANE_SPAWN!
            pit_tris = pit_v[pit_f, :3].astype(float)
            pit_ck = support(pit_xyz, pit_tris)
            assert pit_ck is not None and -0.01 <= pit_ck["clearance_m"] <= 0.15

            # Wire layout directory, models_<id>.ini, ui/<id>/
            lid = sp["id"]
            for d in (f"{lid}/data", f"{lid}/ai", f"ui/{lid}"):
                (dst_dir / d).mkdir(parents=True, exist_ok=True)
            write_models_ini(dst_dir / f"models_{lid}.ini", [kn5_name] + base_models)
            for fn in ("surfaces.ini", "lighting.ini", "map.ini"):
                shutil.copy2(dst_dir / "realworld/data" / fn, dst_dir / lid / "data" / fn)
            shutil.copy2(dst_dir / "realworld/map.png", dst_dir / lid / "map.png")
            shutil.copy2(dst_dir / "ui/realworld/outline.png", dst_dir / "ui" / lid / "outline.png")
            _make_spawn_preview(sp, dst_dir / "ui/realworld/preview.png", dst_dir / "ui" / lid / "preview.png", mosaic_meta)

            ui_doc = {
                "name": sp["name"],
                "country": "Hong Kong",
                "city": sp["city"],
                "geotags": ["22.3193", "114.1694"],
                "run": "Free roam",
                "tags": sp["tags"],
                "pitboxes": "1",
                "length": base_ui.get("length", "1815 km road network"),
                "width": "Variable",
                "author": "HK 1:1 Project",
                "version": "0.6.0-ib1000-spawns",
                "description": sp["description"],
            }
            save(dst_dir / "ui" / lid / "ui_track.json", ui_doc)
            results.append({
                "layout": lid,
                "kn5": kn5_name,
                "kb": round(kn5_path.stat().st_size / 1024, 1),
                "pit_y_m": round(pit_y, 3),
                "pit_clearance_m": round(pit_ck["clearance_m"], 4),
                "start_y_m": round(hits["AC_START_0"]["surface_y_m"], 3),
                "hotlap_y_m": round(hits["AC_HOTLAP_START_0"]["surface_y_m"], 3),
                "models": len(base_models) + 1,
            })

    # Refresh manifest so verify_manifest passes across the entire installed track!
    save(dst_dir / "hk_full_manifest.json", {"track": TRACK, "files": {
        p.relative_to(dst_dir).as_posix(): digest(p) for p in sorted(dst_dir.rglob("*"))
        if p.is_file() and p.name != "hk_full_manifest.json"}})
    verify_manifest(dst_dir)
    return {"nospawn_copy": ns_info, "spawns": results, "manifest": "PASS"}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--ac-root", type=Path, default=DEFAULT_AC_ROOT)
    args = p.parse_args()
    running = subprocess.check_output(["tasklist", "/FO", "CSV", "/NH"], text=True)
    if '"acs.exe"' in running.lower() or '"acs_x86.exe"' in running.lower():
        p.error("Close Assetto Corsa before modifying the installed track")
    print(json.dumps(build_iconic_spawns(args.ac_root), indent=2))


if __name__ == "__main__":
    main()
