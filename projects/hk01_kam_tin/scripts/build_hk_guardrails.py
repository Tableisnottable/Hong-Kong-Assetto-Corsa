"""Build galvanized W-beam steel guardrails along HK Routes 1-10 at-grade carriageways.

Visual-only additive KN5 (`guardrails_hk.kn5`, single shared 256x256 BC1 DDS texture
= ~0.04 MB GPU VRAM). Bridges already carry concrete Jersey barriers and tunnels have
enclosed walls, so guardrails only line open at-grade expressway outer edges while
checking STRtree clearance against all connecting main roads / slip roads so no
merge, diverge, or intersection is ever blocked.
"""
from __future__ import annotations

import argparse
import configparser
import json
import math
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image
from shapely.geometry import LineString, Point
from shapely.strtree import STRtree

from build_hong_kong_tracks import MASTER, Terrain
from build_hk_routes_track import load_combined_network
from build_hk_street_furniture import _FurnBatch
from collect_build_data import ROOT, digest
from hk_road_elevation import (
    compute_hk_road_spec,
    resample_and_smooth_polyline,
    road_class_of,
    solve_smooth_elevations,
)
from kn5_test_writer import export_arrays
from package_hong_kong_map import verify_manifest, write_models_ini
from prepare_route_scenery import dds_mips
from research_quality_sources import save
from verify_track import scan

AC_ROOT = Path(r"A:\SteamLibrary\steamapps\common\assettocorsa")
TRACK = "hk_routes_1_to_10"
AC_ORIGIN = np.array([832000.0, 824000.0])
POST_SPACING_M = 8.0
MAX_SEG_M = 24.0


def build_guardrails(*, install_live=True):
    roads, is_p1_flags = load_combined_network(MASTER, include_mainroads=True)
    for r in roads:
        sp = compute_hk_road_spec(r)
        r["width_m"] = sp["width_m"]
        r["hk_spec"] = sp
    terrain = Terrain(MASTER / "hk_terrain_5m.npz")
    node_pieces, node_y, _, _ = solve_smooth_elevations(roads, terrain)

    # Clearance polygons for ALL at-grade roads so slip roads/merges stay completely open.
    atg_polys = []
    atg_piece_idx = []
    for i, (idx, cls, pts, _) in enumerate(node_pieces):
        if cls != "at_grade" or len(pts) < 2:
            continue
        hw = float(roads[idx]["hk_spec"]["half_w"]) + 0.15
        atg_polys.append(LineString(pts).buffer(hw, cap_style=2, join_style=2))
        atg_piece_idx.append(idx)
    clr_tree = STRtree(atg_polys)

    rail_b = _FurnBatch("GR_RAIL", "GUARDRAIL_STEEL", 680.0)
    post_b = _FurnBatch("GR_POST", "GUARDRAIL_STEEL", 450.0)
    n_runs = 0
    n_posts = 0
    skipped_junc = 0

    for (idx, cls, pts, refs), is_p1 in zip(node_pieces, is_p1_flags):
        if not is_p1 or cls != "at_grade" or len(pts) < 2:
            continue
        r = roads[idx]
        hw = float(r["hk_spec"]["half_w"])
        p3 = resample_and_smooth_polyline(
            np.column_stack([pts, [node_y[nr] for nr in refs]]),
            max_step=MAX_SEG_M, xy_iters=2, z_iters=4,
        )
        if len(p3) < 2:
            continue
        en = p3[:, :2]
        elev = p3[:, 2]
        segs = np.diff(en, axis=0)
        lens = np.linalg.norm(segs, axis=1)
        s = np.r_[0.0, np.cumsum(lens)]
        if s[-1] < 20.0:
            continue

        # Only guard outer edges on segments clear of other at-grade roads.
        for k in range(len(en) - 1):
            sl = float(lens[k])
            if sl < 4.0:
                continue
            a_en, b_en = en[k], en[k + 1]
            tan = (b_en - a_en) / sl
            fwd_ac = np.array([tan[0], 0.0, -tan[1]])
            left_ac = np.array([fwd_ac[2], 0.0, -fwd_ac[0]])
            ya, yb = float(elev[k]), float(elev[k + 1])
            ym = 0.5 * (ya + yb)
            # Only guard elevated/embanked edges or fast main carriageways (> 1 m above water).
            if ym < 1.0:
                continue
            for side in (-1.0, 1.0):
                off_en = np.array([-tan[1], tan[0]]) * (side * (hw + 0.35))
                mid_en = 0.5 * (a_en + b_en) + off_en
                # Check if this outer-edge rail point falls inside ANY other at-grade road.
                hits = clr_tree.query(Point(mid_en[0], mid_en[1]), predicate="intersects")
                blocked = any(atg_piece_idx[int(h)] != idx for h in hits)
                if blocked:
                    skipped_junc += 1
                    continue
                c_ac = np.array([mid_en[0] - AC_ORIGIN[0], 0.0, AC_ORIGIN[1] - mid_en[1]])
                # W-beam horizontal ribbon (0.46 m -> 0.78 m above edge asphalt)
                rail_b.add_prism(c_ac, 0.06, sl * 0.5, ym + 0.46, ym + 0.78, left_ac, fwd_ac)
                n_runs += 1
                # Galvanized vertical support posts along the rail
                n_p = max(1, int(round(sl / POST_SPACING_M)))
                for j in range(n_p):
                    t_p = (j + 0.5) / n_p
                    p_en = a_en + (b_en - a_en) * t_p + off_en
                    py = ya + (yb - ya) * t_p
                    pc_ac = np.array([p_en[0] - AC_ORIGIN[0], 0.0, AC_ORIGIN[1] - p_en[1]])
                    post_b.add_prism(pc_ac, 0.05, 0.05, py - 0.15, py + 0.76, left_ac, fwd_ac)
                    n_posts += 1

    meshes = rail_b.finalize() + post_b.finalize()
    materials = [("GUARDRAIL_STEEL", "hk_guardrail_steel.dds")]
    mat_settings = {
        "GUARDRAIL_STEEL": {"ambient": 0.48, "diffuse": 0.70, "specular": 0.34, "specular_exp": 42},
    }
    dst_dir = AC_ROOT / "content/tracks" / TRACK
    kn5_out = dst_dir / "guardrails_hk.kn5" if install_live else (ROOT / "gis/guardrails_hk.kn5")
    with TemporaryDirectory(prefix="hk_gr_tex_") as tmp:
        rng = np.random.default_rng(707)
        arr = np.repeat(np.clip(168 + rng.normal(0, 10, (256, 256, 1)), 125, 212).astype(np.uint8), 3, axis=2)
        # Subtle horizontal corrugated W-beam shading bands
        ys = np.arange(256, dtype=np.float32)[:, None]
        wave = 1.0 + 0.14 * np.sin(ys / 256.0 * 4.0 * math.pi)
        arr = np.clip(arr.astype(np.float32) * wave[:, :, None], 0, 255).astype(np.uint8)
        tp = Path(tmp) / "hk_guardrail_steel.dds"
        dds_mips(Image.fromarray(arr), tp)
        res = export_arrays(
            kn5_out, meshes, materials, [("hk_guardrail_steel.dds", tp)], [],
            material_settings=mat_settings, root_name="HK_GUARDRAILS",
        )

    ck = scan(kn5_out, require_spawns=False)
    if not ck["passed"]:
        raise ValueError(f"guardrails_hk.kn5 failed scan: {ck['errors']}")

    if install_live:
        for ip in sorted(dst_dir.glob("models*.ini")):
            cfg = configparser.ConfigParser()
            cfg.read(ip, encoding="utf-8")
            files = [cfg.get(s, "FILE") for s in cfg.sections()]
            if "guardrails_hk.kn5" not in files:
                files.append("guardrails_hk.kn5")
                write_models_ini(ip, files)
        save(dst_dir / "hk_full_manifest.json", {"track": TRACK, "files": {
            p.relative_to(dst_dir).as_posix(): digest(p) for p in sorted(dst_dir.rglob("*"))
            if p.is_file() and p.name != "hk_full_manifest.json"}})
        verify_manifest(dst_dir)

    return {
        "rail_segments": n_runs,
        "posts": n_posts,
        "skipped_at_junctions": skipped_junc,
        "triangles": res["triangles"],
        "kn5_mb": round(kn5_out.stat().st_size / 1e6, 2),
        "gpu_vram_mb": round(ck["texture_gpu_payload_bytes"] / (1024 * 1024), 3),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--no-install", action="store_true")
    args = p.parse_args()
    if not args.no_install:
        running = subprocess.check_output(["tasklist", "/FO", "CSV", "/NH"], text=True)
        if '"acs.exe"' in running.lower() or '"acs_x86.exe"' in running.lower():
            p.error("Close Assetto Corsa before installing")
    print(json.dumps(build_guardrails(install_live=not args.no_install), indent=2))


if __name__ == "__main__":
    main()
