"""Fetch, parse, and fuse official LandsD iB1000 GML sheets for HK's core driving hubs.

Downloads 132 official 1:1000 sheets (cached permanently under source/ib1000_core_cache/):
  - Kwai Chung / Tsuen Wan / Tsing Yi (82 sheets: E 826000..832000, N 821000..826000)
  - Central / Wan Chai / Causeway Bay / TST / Hung Hom (50 sheets: E 833000..837500, N 814500..819000)

Outputs:
  1. gis/ib1000_core_3d/ib1000_spot_heights.npz  (surveyed SHG/SHE HKPD elevation points)
  2. gis/ib1000_core_3d/dxf/ib1000_<hub>.dxf     (translated X-835000, Y-819000, Z 3D DXF for Blender)
  3. ib1000_core_detail.kn5                      (additive AC visual layer: real LPO lampposts,
                                                  real TE/OVT trees, real RM/NB kerb strips)
"""
from __future__ import annotations

import argparse
import configparser
from concurrent.futures import ThreadPoolExecutor, as_completed
import io
import json
import math
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

import numpy as np
from PIL import Image
from scipy.spatial import cKDTree
from shapely.geometry import LineString, Point
from shapely.strtree import STRtree

from build_hong_kong_tracks import MASTER, Terrain
from build_hk_routes_track import load_combined_network
from build_hk_street_furniture import _FurnBatch, make_furniture_textures
from collect_build_data import ROOT, digest
from hk_road_elevation import compute_hk_road_spec, road_class_of
from kn5_test_writer import export_arrays
from package_hong_kong_map import verify_manifest, write_models_ini
from prepare_route_scenery import dds_mips
from research_quality_sources import save
from split_hk_road_tiles import write_dxf_r12
from verify_track import scan

INDEX_PATH = ROOT / "source/hong_kong_master/index/ib1000_features.json"
CACHE_DIR = ROOT / "source/ib1000_core_cache"
OUT_GIS = ROOT / "gis/ib1000_core_3d"
AC_ROOT = Path(r"A:\SteamLibrary\steamapps\common\assettocorsa")
TRACK = "hk_routes_1_to_10"
AC_ORIGIN = np.array([832000.0, 824000.0])
DXF_ORIGIN = np.array([835000.0, 819000.0])

HUBS = {
    "kc_tw_ty": (826000.0, 821000.0, 832000.0, 826000.0),   # 82 sheets around spawn
    "harbour": (833000.0, 814500.0, 837500.0, 819000.0),    # 50 sheets Central/Wan Chai/TST/Hung Hom
}
KEEP_TRANS_TYPES = frozenset({"RM", "FY", "NB"})


def _to_en(a, b):
    """Detect HK1980 (N, E) vs (E, N) axis order inside iB1000 GML coordinates."""
    # In Hong Kong: E ∈ [795000, 865000], N ∈ [795000, 855000]. For both hubs:
    # kc_tw_ty: E~826..832k, N~821..826k; harbour: E~833..838k, N~814..819k.
    # LandsD GML EPSG:2326 always stores (Northing, Easting[, Z])!
    return float(b), float(a)


def select_hub_sheets():
    idx = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    selected = {}
    for f in idx["features"]:
        rings = f.get("geometry", {}).get("rings", [])
        if not rings:
            continue
        xs = [p[0] for p in rings[0]]
        ys = [p[1] for p in rings[0]]
        for hub, (x0, y0, x1, y1) in HUBS.items():
            if max(xs) >= x0 and min(xs) <= x1 and max(ys) >= y0 and min(ys) <= y1:
                attrs = f["attributes"]
                selected[attrs["SHEETNO"]] = {
                    "sheet": attrs["SHEETNO"],
                    "hub": hub,
                    "gml_url": attrs["GML"],
                }
    return sorted(selected.values(), key=lambda r: (r["hub"], r["sheet"]))


def _download_sheet(row, cache_dir=CACHE_DIR):
    zp = cache_dir / f"ib1000_{row['sheet']}.zip"
    if zp.is_file() and zp.stat().st_size > 1000:
        return row, zp, True
    zp.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(3):
        try:
            req = urllib.request.Request(row["gml_url"], headers={"User-Agent": "HK-1to1-AC-Track/1.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read()
            if data[:2] == b"PK" and len(data) > 1000:
                zp.write_bytes(data)
                return row, zp, True
        except Exception:
            if attempt == 2:
                return row, None, False
    return row, None, False


def _parse_pos_list(text):
    nums = [float(x) for x in text.split()]
    # Determine stride (2 or 3) from element context; LandsD GML uses srsDimension="3" or "2".
    if len(nums) % 3 == 0 and len(nums) >= 6:
        # Check if every 3rd value looks like an elevation (< 1200)
        if all(abs(nums[i]) < 1500.0 for i in range(2, len(nums), 3)):
            return [_to_en(nums[i], nums[i + 1]) for i in range(0, len(nums), 3)]
    return [_to_en(nums[i], nums[i + 1]) for i in range(0, len(nums) - 1, 2)]


def _parse_point(text):
    nums = [float(x) for x in text.split()]
    if len(nums) < 2:
        return None
    return _to_en(nums[0], nums[1])


def parse_sheet_zip(zp: Path):
    """Extract CartoTransLine (RM/FY/NB), StreetCentreLines, SpotHeight, UtilityPoint (LPO), Tree."""
    kerbs = []
    centrelines = []
    spots = []
    lamps = []
    trees = []
    with zipfile.ZipFile(zp) as z:
        names = set(z.namelist())
        def find_member(suffix):
            for n in names:
                if n.endswith(suffix):
                    return n
            return None

        # 1. SpotHeight (SHG ground + SHE elevated deck)
        m = find_member("/SpotHeight.gml")
        if m:
            root = ET.fromstring(z.read(m))
            for fm in root:
                if not fm.tag.endswith("featureMember"):
                    continue
                feat = list(fm)[0]
                ftype = hval = pt = None
                for el in feat.iter():
                    tg = el.tag.split("}")[-1]
                    if tg == "FEATURETYPE" and el.text:
                        ftype = el.text.strip()
                    elif tg == "HEIGHTVALUE" and el.text:
                        try:
                            hval = float(el.text.strip())
                        except Exception:
                            hval = None
                    elif tg == "pos" and el.text:
                        pt = _parse_point(el.text)
                if pt is not None and hval is not None and -50.0 <= hval <= 1050.0:
                    spots.append((pt[0], pt[1], hval, 1 if ftype == "SHE" else 0))

        # 2. UtilityPoint (LPO = lamppost)
        m = find_member("/UtilityPoint.gml")
        if m:
            root = ET.fromstring(z.read(m))
            for fm in root:
                if not fm.tag.endswith("featureMember"):
                    continue
                feat = list(fm)[0]
                utype = pt = None
                for el in feat.iter():
                    tg = el.tag.split("}")[-1]
                    if tg == "UTILITYPOINTTYPE" and el.text:
                        utype = el.text.strip()
                    elif tg == "pos" and el.text:
                        pt = _parse_point(el.text)
                if utype == "LPO" and pt is not None:
                    lamps.append(pt)

        # 3. Tree (TE / OVT = real surveyed HK trees)
        m = find_member("/Tree.gml")
        if m:
            root = ET.fromstring(z.read(m))
            for fm in root:
                if not fm.tag.endswith("featureMember"):
                    continue
                feat = list(fm)[0]
                pt = None
                for el in feat.iter():
                    if el.tag.split("}")[-1] == "pos" and el.text:
                        pt = _parse_point(el.text)
                if pt is not None:
                    trees.append(pt)

        # 4. CartoTransLine (RM road kerb, FY flyover edge, NB island/divider)
        m = find_member("/CartoTransLine.gml")
        if m:
            root = ET.fromstring(z.read(m))
            for fm in root:
                if not fm.tag.endswith("featureMember"):
                    continue
                feat = list(fm)[0]
                ttype = None
                coords = None
                for el in feat.iter():
                    tg = el.tag.split("}")[-1]
                    if tg == "TRANSPORTATIONLINETYPE" and el.text:
                        ttype = el.text.strip()
                    elif tg == "posList" and el.text:
                        coords = _parse_pos_list(el.text)
                if ttype in KEEP_TRANS_TYPES and coords and len(coords) >= 2:
                    kerbs.append((ttype, coords))

        # 5. StreetCentreLines
        m = find_member("/StreetCentreLines.gml")
        if m:
            root = ET.fromstring(z.read(m))
            for fm in root:
                if not fm.tag.endswith("featureMember"):
                    continue
                feat = list(fm)[0]
                coords = None
                for el in feat.iter():
                    if el.tag.split("}")[-1] == "posList" and el.text:
                        coords = _parse_pos_list(el.text)
                if coords and len(coords) >= 2:
                    centrelines.append(coords)

    return kerbs, centrelines, spots, lamps, trees


def build_ib1000_core(*, install_live=True, cached_only=False):
    sheets = select_hub_sheets()
    zips = []
    if cached_only:
        for r in sheets:
            zp = CACHE_DIR / f"ib1000_{r['sheet']}.zip"
            if zp.is_file() and zp.stat().st_size > 1000:
                zips.append((r, zp))
        print(f"Using cached LandsD iB1000 zips: {len(zips)}/{len(sheets)}", flush=True)
    else:
        print(f"Downloading/reading {len(sheets)} official LandsD iB1000 GML sheets (KC/TW/TY + Harbour)...", flush=True)
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = [ex.submit(_download_sheet, r) for r in sheets]
            for fut in as_completed(futs):
                row, zp, ok = fut.result()
                if ok:
                    zips.append((row, zp))
        print(f"  Available iB1000 zips: {len(zips)}/{len(sheets)}", flush=True)

    hub_kerbs = {"kc_tw_ty": [], "harbour": []}
    hub_centres = {"kc_tw_ty": [], "harbour": []}
    all_spots = []
    all_lamps = []
    all_trees = []
    for row, zp in sorted(zips, key=lambda x: x[0]["sheet"]):
        kerbs, centres, spots, lamps, trees = parse_sheet_zip(zp)
        hub_kerbs[row["hub"]].extend(kerbs)
        hub_centres[row["hub"]].extend(centres)
        all_spots.extend(spots)
        all_lamps.extend(lamps)
        all_trees.extend(trees)

    # Deduplicate overlapping sheet-edge lampposts & trees (1 m rounding).
    lamps_u = list({(round(e), round(n)): (e, n) for e, n in all_lamps}.values())
    trees_u = list({(round(e), round(n)): (e, n) for e, n in all_trees}.values())
    spots_arr = np.asarray(all_spots, dtype=np.float64)
    OUT_GIS.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        OUT_GIS / "ib1000_spot_heights.npz",
        e=spots_arr[:, 0], n=spots_arr[:, 1], z=spots_arr[:, 2], is_elevated=spots_arr[:, 3].astype(np.uint8),
    )
    print(f"  Parsed iB1000: spots={len(spots_arr):,}, LPO_lamps={len(lamps_u):,}, trees={len(trees_u):,}, "
          f"kerbs={sum(len(v) for v in hub_kerbs.values()):,}, centrelines={sum(len(v) for v in hub_centres.values()):,}")

    # Build fast KD-tree of ground SpotHeights (SHG) for exact 3D Z on DXF & AC furniture!
    shg = spots_arr[spots_arr[:, 3] == 0]
    shg_tree = cKDTree(shg[:, :2])
    terrain = Terrain(MASTER / "hk_terrain_5m.npz")

    def ground_y(pts_en):
        arr = np.atleast_2d(pts_en)
        d, idx = shg_tree.query(arr, k=1)
        ter = terrain.height(arr)
        ter = np.where(np.isfinite(ter), ter, 2.0)
        return np.where(d <= 35.0, shg[idx, 2], ter)

    # Export translated 3D iB1000 DXF files (origin = 835000, 819000) for Blender/QGIS!
    dxf_dir = OUT_GIS / "dxf"
    dxf_dir.mkdir(parents=True, exist_ok=True)
    for hub in ("kc_tw_ty", "harbour"):
        feats = []
        for ttype, coords in hub_kerbs[hub]:
            zs = ground_y(coords)
            feats.append({
                "layer": "BRIDGE" if ttype == "FY" else "LOCAL",
                "coords": [(c[0] - DXF_ORIGIN[0], c[1] - DXF_ORIGIN[1], float(z)) for c, z in zip(coords, zs)],
            })
        for coords in hub_centres[hub]:
            zs = ground_y(coords)
            feats.append({
                "layer": "PRIMARY",
                "coords": [(c[0] - DXF_ORIGIN[0], c[1] - DXF_ORIGIN[1], float(z)) for c, z in zip(coords, zs)],
            })
        write_dxf_r12(dxf_dir / f"ib1000_{hub}.dxf", feats)
    print(f"  Exported 3D iB1000 DXFs to {dxf_dir}")

    # Build additive AC KN5: surveyed LPO lampposts, TE/OVT trees & RM/NB concrete kerb edge strips!
    roads, _ = load_combined_network(MASTER, include_mainroads=True)
    road_clr = []
    road_int = []
    for r in roads:
        pts = np.asarray(r.get("xy", []), dtype=float)
        if len(pts) < 2:
            continue
        spec = compute_hk_road_spec(r)
        line = LineString(pts)
        road_clr.append(line.buffer(spec["half_w"] + 0.6, cap_style=2, join_style=2))
        if road_class_of(r) == "at_grade":
            road_int.append(line.buffer(max(1.2, spec["half_w"] - 0.55), cap_style=2, join_style=2))
    clr_tree = STRtree(road_clr)
    int_tree = STRtree(road_int)

    pole_b = _FurnBatch("IB_POLE", "STEEL", 950.0)
    lamp_b = _FurnBatch("IB_LAMP_HEAD", "LAMP_HEAD", 1300.0)
    tree_b = _FurnBatch("IB_TREE", "TREE_AT", 1100.0)
    kerb_b = _FurnBatch("IB_KERB", "CONCRETE", 650.0)

    # Real surveyed lampposts (skip any overlapping a road carriageway)
    lamp_arr = np.asarray(lamps_u, dtype=float)
    lamp_ys = ground_y(lamp_arr)
    kept_lamps = 0
    fwd_d = np.array([0.0, 0.0, 1.0])
    lft_d = np.array([1.0, 0.0, 0.0])
    for (e, n), ly in zip(lamp_arr, lamp_ys):
        if len(clr_tree.query(Point(e, n), predicate="intersects")) > 0:
            continue
        c_ac = np.array([e - AC_ORIGIN[0], 0.0, AC_ORIGIN[1] - n])
        y0, y1 = float(ly) - 0.15, float(ly) + 7.6
        pole_b.add_prism(c_ac, 0.09, 0.09, y0, y1, lft_d, fwd_d)
        hc = c_ac + np.array([0.0, y1 - 0.05, 0.0])
        lamp_b.add_quad(
            hc - np.array([0.28, 0.0, 0.28]), hc + np.array([0.28, 0.0, -0.28]),
            hc + np.array([0.28, 0.0, 0.28]), hc - np.array([0.28, 0.0, -0.28]),
        )
        kept_lamps += 1

    # Real surveyed iB1000 trees (lush Poly Haven cutout!)
    rng = np.random.default_rng(1000)
    tree_arr = np.asarray(trees_u, dtype=float)
    tree_ys = ground_y(tree_arr)
    kept_trees = 0
    for (e, n), ty in zip(tree_arr, tree_ys):
        if ty <= 0.8 or len(clr_tree.query(Point(e, n), predicate="intersects")) > 0:
            continue
        th = float(rng.uniform(7.0, 13.5))
        thw = th * 0.45
        tc = np.array([e - AC_ORIGIN[0], float(ty) - 0.4, AC_ORIGIN[1] - n])
        yaw0 = float(rng.uniform(0.0, math.pi))
        for ang_off in (0.0, math.pi / 3.0, 2.0 * math.pi / 3.0):
            ang = yaw0 + ang_off
            ax = np.array([math.cos(ang), 0.0, math.sin(ang)]) * thw
            top = np.array([0.0, th, 0.0])
            tree_b.add_quad(tc - ax, tc + ax, tc + ax + top, tc - ax + top, both_sides=True)
        kept_trees += 1

    # Real surveyed RM/NB kerb edge strips (0.24 m tall subtle concrete edge defining roundabouts & islands!)
    # Filter out any kerb segment sitting inside v0.5.0+ at-grade road interiors (half_w - 0.55 m).
    kerb_segs = 0
    kerb_dropped = 0
    for hub in ("kc_tw_ty", "harbour"):
        for ttype, coords in hub_kerbs[hub]:
            if ttype not in ("RM", "NB") or len(coords) < 2:
                continue
            ca = np.asarray(coords, dtype=float)
            zs = ground_y(ca)
            for k in range(len(ca) - 1):
                a, b = ca[k], ca[k + 1]
                d = b - a
                sl = float(np.linalg.norm(d))
                if sl < 0.8 or sl > 120.0:
                    continue
                mid_en = 0.5 * (a + b)
                mid_y = 0.5 * (float(zs[k]) + float(zs[k + 1]))
                if mid_y <= 0.5:
                    continue
                # Reject segments whose centre or quarter-points lie inside any at-grade carriageway.
                q1_en = 0.75 * a + 0.25 * b
                q3_en = 0.25 * a + 0.75 * b
                if (
                    len(int_tree.query(Point(mid_en[0], mid_en[1]), predicate="intersects")) > 0
                    or len(int_tree.query(Point(q1_en[0], q1_en[1]), predicate="intersects")) > 0
                    or len(int_tree.query(Point(q3_en[0], q3_en[1]), predicate="intersects")) > 0
                ):
                    kerb_dropped += 1
                    continue
                tan = d / sl
                fwd_ac = np.array([tan[0], 0.0, -tan[1]])
                left_ac = np.array([fwd_ac[2], 0.0, -fwd_ac[0]])
                c_ac = np.array([mid_en[0] - AC_ORIGIN[0], 0.0, AC_ORIGIN[1] - mid_en[1]])
                kerb_b.add_prism(c_ac, 0.14, sl * 0.5, mid_y - 0.15, mid_y + 0.24, left_ac, fwd_ac)
                kerb_segs += 1
                if kerb_segs >= 45000:
                    break
            if kerb_segs >= 45000:
                break

    meshes = pole_b.finalize() + lamp_b.finalize() + tree_b.finalize() + kerb_b.finalize()
    materials = [
        ("STEEL", "hk_steel.dds"),
        ("LAMP_HEAD", "hk_lamp_head.dds"),
        ("CONCRETE", "hk_concrete.dds"),
        ("TREE_AT", "hk_tree_cutout.png"),
    ]
    mat_settings = {
        "STEEL": {"ambient": 0.45, "diffuse": 0.65, "specular": 0.25, "specular_exp": 32},
        "LAMP_HEAD": {"ambient": 0.9, "diffuse": 0.9, "specular": 0.0, "emissive": (1.8, 1.6, 1.3)},
        "CONCRETE": {"ambient": 0.50, "diffuse": 0.74, "specular": 0.03},
        "TREE_AT": {"shader": "ksPerPixelAT", "alpha_ref": 0.45, "ambient": 0.52, "diffuse": 0.72, "specular": 0.02},
    }

    kn5_out = (AC_ROOT / "content/tracks" / TRACK / "ib1000_core_detail.kn5") if install_live else (OUT_GIS / "ib1000_core_detail.kn5")
    with TemporaryDirectory(prefix="hk_ib1000_tex_") as tmp:
        tmap = make_furniture_textures(Path(tmp))
        rng_c = np.random.default_rng(42)
        cp = Path(tmp) / "hk_concrete.dds"
        dds_mips(Image.fromarray(np.repeat(np.clip(174 + rng_c.normal(0, 8, (256, 256, 1)), 140, 212).astype(np.uint8), 3, axis=2)), cp)
        tmap["hk_concrete.dds"] = cp
        textures = [(nm, tmap[nm]) for nm in ("hk_steel.dds", "hk_lamp_head.dds", "hk_concrete.dds", "hk_tree_cutout.png")]
        res = export_arrays(kn5_out, meshes, materials, textures, [],
                            material_settings=mat_settings, root_name="HK_IB1000_CORE")

    ck = scan(kn5_out, require_spawns=False)
    if not ck["passed"]:
        raise ValueError(f"ib1000_core_detail.kn5 failed scan: {ck['errors']}")

    if install_live:
        dst = AC_ROOT / "content/tracks" / TRACK
        for ini_name in ("models.ini", "models_main.ini", "models_realworld.ini"):
            ip = dst / ini_name
            if not ip.is_file():
                continue
            cfg = configparser.ConfigParser()
            cfg.read(ip, encoding="utf-8")
            files = [cfg.get(s, "FILE") for s in cfg.sections()]
            if "ib1000_core_detail.kn5" not in files:
                files.append("ib1000_core_detail.kn5")
                write_models_ini(ip, files)
        # Update CSP ext_config so IB_LAMP_HEAD_? also emits real warm-white night light pools!
        ext_p = dst / "extension/ext_config.ini"
        if ext_p.is_file():
            txt = ext_p.read_text(encoding="utf-8")
            if "IB_LAMP_HEAD" not in txt:
                txt += """
[LIGHT_SERIES_2]
ACTIVE = 1
DESCRIPTION = Surveyed LandsD iB1000 real lamppost lights
MESHES = IB_LAMP_HEAD_?
OFFSET = 0, -0.35, 0
CLUSTER_THRESHOLD = 32
RANGE = 22
RANGE_GRADIENT_OFFSET = 0.35
FADE_AT = 550
FADE_SMOOTH = 100
SPOT = 140
SPOT_SHARPNESS = 0.5
DIRECTION = 0, -1, 0
COLOR = 255, 228, 192, 0.88
SPECULAR_MULT = 0.65
CONDITION = NIGHT_SMOOTH
"""
                ext_p.write_text(txt, encoding="utf-8")
        save(dst / "hk_full_manifest.json", {"track": TRACK, "files": {
            p.relative_to(dst).as_posix(): digest(p) for p in sorted(dst.rglob("*"))
            if p.is_file() and p.name != "hk_full_manifest.json"}})
        verify_manifest(dst)

    return {
        "sheets_loaded": len(zips),
        "spot_heights": len(spots_arr),
        "surveyed_lamps_kept": kept_lamps,
        "surveyed_trees_kept": kept_trees,
        "surveyed_kerb_segments": kerb_segs,
        "kerbs_dropped_inside_road": kerb_dropped,
        "kn5_mb": round(kn5_out.stat().st_size / 1e6, 2),
        "triangles": res["triangles"],
        "gpu_vram_mb": round(ck["texture_gpu_payload_bytes"] / (1024 * 1024), 2),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--no-install", action="store_true")
    p.add_argument("--cached-only", action="store_true")
    args = p.parse_args()
    if not args.no_install:
        running = subprocess.check_output(["tasklist", "/FO", "CSV", "/NH"], text=True)
        if '"acs.exe"' in running.lower() or '"acs_x86.exe"' in running.lower():
            p.error("Close Assetto Corsa before installing")
    print(json.dumps(build_ib1000_core(install_live=not args.no_install, cached_only=args.cached_only), indent=2))


if __name__ == "__main__":
    main()
