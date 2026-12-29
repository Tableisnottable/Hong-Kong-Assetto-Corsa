"""Overlay already-optimized real LandsD 3D-textured Hong Kong buildings onto hk_routes_1_to_10.

Reads the 11 optimized `official_hk_full_*.kn5` files from `hk_full_hong_kong` (v0.4.6-opt,
read-only), shifts vertex & bounding-sphere coordinates from [828000, 822000] to
hk_routes_1_to_10's origin [832000, 824000] (exact delta = (-4000, 0, +2000) m),
strips any unexpected physical prefix, and wires a 3rd selectable AC layout:
  `realworld` -> "Hong Kong 1:1 - Real-World 3D (LandsD Buildings + Main Roads)"
which swaps the 11 covered chunks from procedural shared-atlas buildings to
100% real photo-textured LandsD 3D buildings (IFC, Bank of China, TST, Wan Chai,
Causeway Bay, Kwai Chung, Tsuen Wan, Aberdeen, Quarry Bay, Sha Tin, Yuen Long...).

Keeps `express` and `main` layouts untouched and fast.
"""
from __future__ import annotations

import argparse
import configparser
import json
from pathlib import Path
import shutil
import subprocess
import sys

import numpy as np

from collect_build_data import ROOT, digest
from package_hong_kong_map import verify_manifest, write_models_ini
from research_quality_sources import save

sys.path.insert(0, str(ROOT.parents[1] / "tools"))
from kn5_tools import Kn5

DEFAULT_AC_ROOT = Path(r"A:\SteamLibrary\steamapps\common\assettocorsa")
SRC_TRACK = "hk_full_hong_kong"
DST_TRACK = "hk_routes_1_to_10"
SRC_ORIGIN = np.array([828000.0, 822000.0])
DST_ORIGIN = np.array([832000.0, 824000.0])
OFFSET_AC = np.array([SRC_ORIGIN[0] - DST_ORIGIN[0], 0.0, DST_ORIGIN[1] - SRC_ORIGIN[1]], dtype=np.float32)
# Verified: [-4000.0, 0.0, +2000.0]


def shift_kn5_read_only(src_kn5: Path, dst_kn5: Path, offset_ac=OFFSET_AC, *, max_lodout=2800.0):
    """Shift a visual-only official LandsD KN5 into DST_ORIGIN coordinates."""
    model = Kn5(src_kn5)
    phys_dropped = 0
    meshes = 0
    for _, node in model.root.walk():
        if node.kind == 1:
            if not node.children and len(node.payload) >= 64:
                mat = np.frombuffer(node.payload, dtype="<f4").reshape(4, 4)
                mat[3, :3] += offset_ac
        elif node.kind == 2:
            # Ensure zero physical collisions leak from the official visual-only overlay.
            if node.name[:1].isdigit():
                node.name = "REAL_" + node.name
                phys_dropped += 1
            node.vertices[:, :3] += offset_ac
            # Update bounding-sphere centre at tail of mesh payload (lodin, lodout, cx, cy, cz, radius, renderable = 25 bytes).
            centre = np.frombuffer(node.payload, dtype="<f4", count=3, offset=len(node.payload) - 17)
            centre += offset_ac
            lods = np.frombuffer(node.payload, dtype="<f4", count=2, offset=len(node.payload) - 25)
            if lods[1] <= 0 or lods[1] > max_lodout:
                lods[1] = max_lodout
            meshes += 1
    dst_kn5.parent.mkdir(parents=True, exist_ok=True)
    model.write(dst_kn5)
    return {"file": dst_kn5.name, "src_mb": round(src_kn5.stat().st_size / 1e6, 1),
            "dst_mb": round(dst_kn5.stat().st_size / 1e6, 1), "meshes": meshes, "phys_renamed": phys_dropped}


def apply_overlay(ac_root: Path = DEFAULT_AC_ROOT, *, dry_run=False, skip_e834_n816=False):
    src_dir = ac_root / "content/tracks" / SRC_TRACK
    dst_dir = ac_root / "content/tracks" / DST_TRACK
    if not src_dir.is_dir() or not dst_dir.is_dir():
        raise FileNotFoundError(f"Expected both {src_dir} and {dst_dir}")

    official_files = sorted(src_dir.glob("official_hk_full_e*.kn5"))
    if skip_e834_n816:
        official_files = [p for p in official_files if p.name != "official_hk_full_e834_n816.kn5"]
    if not official_files:
        raise FileNotFoundError(f"No official_hk_full_*.kn5 found in {src_dir}")

    # Map tile keys (e.g. "e828_n822") covered by real photo-textured LandsD buildings
    covered_keys = set()
    real_models = []
    stats = []
    for src_p in official_files:
        # official_hk_full_e828_n822.kn5 -> e828_n822
        tkey = src_p.stem.replace("official_hk_full_", "")
        covered_keys.add(tkey)
        out_name = f"real_bldg_{tkey}.kn5"
        real_models.append(out_name)
        dst_p = dst_dir / out_name
        if dry_run:
            stats.append({"file": out_name, "src_mb": round(src_p.stat().st_size / 1e6, 1), "status": "dry_run"})
            continue
        if dst_p.is_file() and dst_p.stat().st_size > 0:
            # Skip re-shifting if already converted and matching newer timestamp.
            if dst_p.stat().st_mtime >= src_p.stat().st_mtime:
                stats.append({"file": out_name, "dst_mb": round(dst_p.stat().st_size / 1e6, 1), "status": "cached"})
                continue
        print(f"Shifting {src_p.name} ({src_p.stat().st_size / 1e6:.1f} MB) -> {out_name}...")
        info = shift_kn5_read_only(src_p, dst_p)
        info["status"] = "shifted"
        stats.append(info)

    if dry_run:
        return {"covered_keys": sorted(covered_keys), "files": stats}

    # Build realworld model list from main layout, replacing procedural buildings_* in covered chunks.
    main_cfg = configparser.ConfigParser()
    main_cfg.read(dst_dir / "models_main.ini", encoding="utf-8")
    main_list = [main_cfg.get(s, "FILE") for s in main_cfg.sections()]
    filtered = []
    replaced = 0
    for fn in main_list:
        if fn.startswith("buildings_e"):
            bkey = fn.replace("buildings_", "").replace(".kn5", "")
            if bkey in covered_keys:
                replaced += 1
                continue
        filtered.append(fn)
    realworld_models = filtered + real_models

    # Wire AC multi-layout `realworld`
    for d in ("realworld/data", "realworld/ai", "ui/realworld"):
        (dst_dir / d).mkdir(parents=True, exist_ok=True)
    write_models_ini(dst_dir / "models_realworld.ini", realworld_models)
    for fn in ("surfaces.ini", "lighting.ini", "map.ini"):
        shutil.copy2(dst_dir / "main/data" / fn, dst_dir / "realworld/data" / fn)
    shutil.copy2(dst_dir / "main/map.png", dst_dir / "realworld/map.png")
    shutil.copy2(dst_dir / "ui/main/preview.png", dst_dir / "ui/realworld/preview.png")
    shutil.copy2(dst_dir / "ui/main/outline.png", dst_dir / "ui/realworld/outline.png")

    base_ui = json.loads((dst_dir / "ui/main/ui_track.json").read_text(encoding="utf-8"))
    tot_mb = sum((dst_dir / fn).stat().st_size for fn in realworld_models) / 1e6
    real_ui = {
        **base_ui,
        "name": "Hong Kong 1:1 - Real-World 3D (LandsD + Main Roads)",
        "tags": ["Hong Kong", "photoreal", "highway", "mainroads", "freeroam", "practice"],
        "version": base_ui.get("version", "0.4.0") + "-realworld",
        "description": (
            f"Combines the full 1,815 km HK highway & main-road network, LandsD Z14/Z15 satellite ground, "
            f"lampposts, green gantries, subtropical trees and harbour bridge towers with {len(real_models)} "
            f"REAL photo-textured official LandsD 3D building zones (Central, Wan Chai, TST, Causeway Bay, "
            f"Kwai Chung, Tsuen Wan, Aberdeen, Quarry Bay, Sha Tin, Yuen Long; replacing {replaced} procedural "
            f"building chunks). Total: {len(realworld_models)} KN5s, {tot_mb:.0f} MB on disk."
        ),
    }
    save(dst_dir / "ui/realworld/ui_track.json", real_ui)

    # Refresh manifest so verify_manifest remains 100% consistent.
    save(dst_dir / "hk_full_manifest.json", {"track": DST_TRACK, "files": {
        p.relative_to(dst_dir).as_posix(): digest(p) for p in sorted(dst_dir.rglob("*"))
        if p.is_file() and p.name != "hk_full_manifest.json"}})
    verify_manifest(dst_dir)
    return {
        "replaced_procedural_chunks": replaced,
        "real_bldg_chunks": len(real_models),
        "realworld_model_count": len(realworld_models),
        "realworld_total_mb": round(tot_mb, 1),
        "files": stats,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--ac-root", type=Path, default=DEFAULT_AC_ROOT)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--skip-e834-n816", action="store_true")
    args = p.parse_args()
    if not args.dry_run:
        running = subprocess.check_output(["tasklist", "/FO", "CSV", "/NH"], text=True)
        if '"acs.exe"' in running.lower() or '"acs_x86.exe"' in running.lower():
            p.error("Close Assetto Corsa before modifying the installed track")
    out = apply_overlay(args.ac_root, dry_run=args.dry_run, skip_e834_n816=args.skip_e834_n816)
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
