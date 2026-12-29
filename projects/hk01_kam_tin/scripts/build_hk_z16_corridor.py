"""Build ultra-sharp LandsD Z16 (~2.2 m/px) aerial imagery drape for HK core hubs.

Covers Kwai Chung/Tsuen Wan/Tsing Yi & Central/Wan Chai/TST/Hung Hom with 4x sharper
official LandsD aerial orthophotos than Z15 (~4.45 m/px), staying under ~25 MB VRAM.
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
from scipy.ndimage import binary_dilation

from build_hong_kong_tracks import MASTER, Terrain
from build_hk_routes_track import load_combined_network
from build_hk_satellite_terrain import (
    BLOCK_TILES,
    fetch_blocks,
    hk80_to_wgs84,
    lonlat_to_tile_xy,
    stitch_block_dds,
)
from collect_build_data import ROOT, digest
from kn5_test_writer import export_arrays
from package_hong_kong_map import verify_manifest, write_models_ini
from research_quality_sources import save
from verify_track import scan

AC_ROOT = Path(r"A:\SteamLibrary\steamapps\common\assettocorsa")
TRACK = "hk_routes_1_to_10"
AC_ORIGIN = np.array([832000.0, 824000.0])
STEP_M = 40.0
Z16_BOXES = [
    (826500.0, 821000.0, 832000.0, 826000.0),  # Kwai Chung / Tsuen Wan / Tsing Yi
    (833000.0, 814500.0, 837500.0, 819000.0),  # Central / Wan Chai / TST / Hung Hom
]


def build_z16_overlay(*, install_live=True):
    terrain = Terrain(MASTER / "hk_terrain_5m.npz")
    roads, _ = load_combined_network(MASTER, include_mainroads=True)

    # Collect unique Z16 8x8 blocks intersecting both hubs.
    z16_blocks = set()
    for x0, y0, x1, y1 in Z16_BOXES:
        w, n = hk80_to_wgs84(x0, y1)
        e, s = hk80_to_wgs84(x1, y0)
        fx0, fy0 = lonlat_to_tile_xy(w, n, 16)
        fx1, fy1 = lonlat_to_tile_xy(e, s, 16)
        for bx in range(int(math.floor(fx0 / BLOCK_TILES)), int(math.floor(fx1 / BLOCK_TILES)) + 1):
            for by in range(int(math.floor(fy0 / BLOCK_TILES)), int(math.floor(fy1 / BLOCK_TILES)) + 1):
                z16_blocks.add((bx, by))
    z16_blocks = sorted(z16_blocks)
    fetch_blocks(16, z16_blocks)

    meshes, materials, textures = [], [], []
    mat_settings = {}
    with TemporaryDirectory(prefix="hk_z16_dds_") as tmp:
        tex_tmp = Path(tmp)
        for bx, by in z16_blocks:
            tex_name = f"sat_z16_{bx}_{by}.dds"
            mat_name = f"SAT_Z16_{bx}_{by}"
            dds_path = tex_tmp / tex_name
            if stitch_block_dds(16, bx, by, dds_path) is None:
                continue
            # Determine HK80 bbox of this 8x8 Z16 block
            from build_hk_satellite_terrain import tile_xy_to_lonlat, wgs84_to_hk80
            lon0, lat0 = tile_xy_to_lonlat(bx * BLOCK_TILES, (by + 1) * BLOCK_TILES, 16)
            lon1, lat1 = tile_xy_to_lonlat((bx + 1) * BLOCK_TILES, by * BLOCK_TILES, 16)
            ex0, ey0 = wgs84_to_hk80(lon0, lat0)
            ex1, ey1 = wgs84_to_hk80(lon1, lat1)
            gx0 = math.floor(ex0 / STEP_M) * STEP_M
            gy0 = math.floor(ey0 / STEP_M) * STEP_M
            nx = int(math.ceil((ex1 - gx0) / STEP_M))
            ny = int(math.ceil((ey1 - gy0) / STEP_M))
            xs = gx0 + np.arange(nx + 1) * STEP_M
            ys = gy0 + np.arange(ny + 1) * STEP_M
            xx, yy = np.meshgrid(xs, ys)
            zz = terrain.height(np.column_stack([xx.ravel(), yy.ravel()])).reshape(xx.shape)
            zz = np.where(np.isfinite(zz), zz, -2.0)

            # Depress beneath at-grade roads so tarmac never z-fights with Z16 ground.
            at_g = np.zeros((ny, nx), dtype=bool)
            for r in roads:
                t = r.get("tags", {})
                if (t.get("tunnel") and t["tunnel"] not in ("no", "building_passage")) or (t.get("bridge") and t["bridge"] != "no"):
                    continue
                pts = np.asarray(r["xy"], dtype=float)
                if pts[:, 0].max() < gx0 or pts[:, 0].min() > gx0 + nx * STEP_M:
                    continue
                if pts[:, 1].max() < gy0 or pts[:, 1].min() > gy0 + ny * STEP_M:
                    continue
                for k in range(len(pts) - 1):
                    a, b = pts[k], pts[k + 1]
                    steps = max(1, int(math.ceil(np.linalg.norm(b - a) / (STEP_M * 0.5))))
                    sp = a + (b - a) * np.linspace(0.0, 1.0, steps + 1)[:, None]
                    ix = np.clip(((sp[:, 0] - gx0) / STEP_M).astype(int), 0, nx - 1)
                    iy = np.clip(((sp[:, 1] - gy0) / STEP_M).astype(int), 0, ny - 1)
                    at_g[iy, ix] = True
            dep = binary_dilation(at_g, iterations=1)
            dep_v = np.zeros_like(zz, dtype=bool)
            dep_v[:-1, :-1] |= dep; dep_v[:-1, 1:] |= dep; dep_v[1:, :-1] |= dep; dep_v[1:, 1:] |= dep
            zz = np.where(dep_v & (zz > 0.0), zz - 2.6, zz + 0.14)  # +0.14 m cleanly above Z15 drape

            ci, cj = np.nonzero((zz[:-1, :-1] > -0.2) | (zz[:-1, 1:] > -0.2) | (zz[1:, :-1] > -0.2) | (zz[1:, 1:] > -0.2))
            if not len(ci):
                continue
            materials.append((mat_name, tex_name))
            textures.append((tex_name, dds_path))
            mat_settings[mat_name] = {"ambient": 0.50, "diffuse": 0.72, "specular": 0.02}

            tx0, ty0 = bx * BLOCK_TILES, by * BLOCK_TILES
            e_q = np.stack([xx[ci, cj], xx[ci, cj + 1], xx[ci + 1, cj + 1], xx[ci + 1, cj]], axis=1)
            n_q = np.stack([yy[ci, cj], yy[ci, cj + 1], yy[ci + 1, cj + 1], yy[ci + 1, cj]], axis=1)
            z_q = np.stack([zz[ci, cj], zz[ci, cj + 1], zz[ci + 1, cj + 1], zz[ci + 1, cj]], axis=1)
            lon_q, lat_q = hk80_to_wgs84(e_q, n_q)
            fx_q, fy_q = lonlat_to_tile_xy(lon_q, lat_q, 16)
            uv = np.clip(np.stack([(fx_q - tx0) / BLOCK_TILES, (fy_q - ty0) / BLOCK_TILES], axis=2).reshape(-1, 2), 0.0005, 0.9995)
            pos = np.stack([e_q - AC_ORIGIN[0], z_q, AC_ORIGIN[1] - n_q], axis=2).reshape(-1, 3)
            base = np.arange(len(ci), dtype=np.int32) * 4
            faces = np.stack([np.stack([base, base + 1, base + 2], axis=1), np.stack([base, base + 2, base + 3], axis=1)], axis=1).reshape(-1, 3)
            tri0 = pos[faces[0]]
            if np.cross(tri0[1] - tri0[0], tri0[2] - tri0[0])[1] < 0:
                faces = faces[:, [0, 2, 1]]
            tri = pos[faces]
            tfn = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
            nrm = np.zeros_like(pos)
            np.add.at(nrm, faces[:, 0], tfn); np.add.at(nrm, faces[:, 1], tfn); np.add.at(nrm, faces[:, 2], tfn)
            nrm /= np.maximum(np.linalg.norm(nrm, axis=1), 1e-8)[:, None]
            verts = np.hstack([pos, nrm, uv]).astype("<f4")
            xyz_t = verts[faces, :3].astype(float)
            valid = np.linalg.norm(np.cross(xyz_t[:, 1] - xyz_t[:, 0], xyz_t[:, 2] - xyz_t[:, 0]), axis=1) > 1e-6
            faces = faces[valid]
            if len(faces):
                meshes.append((f"SAT_Z16_{bx}_{by}", verts, faces, mat_name, False, True, 9000.0))

        dst_dir = AC_ROOT / "content/tracks" / TRACK
        kn5_out = dst_dir / "sat_terrain_z16_core.kn5" if install_live else (ROOT / "gis/sat_terrain_z16_core.kn5")
        export_arrays(kn5_out, meshes, materials, textures, [], material_settings=mat_settings, root_name="HK_SAT_Z16_CORE")

    ck = scan(kn5_out, require_spawns=False)
    if not ck["passed"]:
        raise ValueError(f"sat_terrain_z16_core.kn5 failed scan: {ck['errors']}")

    if install_live:
        for ini_name in ("models.ini", "models_express.ini", "models_main.ini", "models_realworld.ini"):
            ip = dst_dir / ini_name
            if not ip.is_file():
                continue
            cfg = configparser.ConfigParser()
            cfg.read(ip, encoding="utf-8")
            files = [cfg.get(s, "FILE") for s in cfg.sections()]
            if "sat_terrain_z16_core.kn5" not in files:
                files.append("sat_terrain_z16_core.kn5")
                write_models_ini(ip, files)
        save(dst_dir / "hk_full_manifest.json", {"track": TRACK, "files": {
            p.relative_to(dst_dir).as_posix(): digest(p) for p in sorted(dst_dir.rglob("*"))
            if p.is_file() and p.name != "hk_full_manifest.json"}})
        verify_manifest(dst_dir)

    return {
        "z16_blocks": len(textures),
        "triangles": ck["triangles"],
        "kn5_mb": round(kn5_out.stat().st_size / 1e6, 2),
        "gpu_vram_mb": round(ck["texture_gpu_payload_bytes"] / (1024 * 1024), 2),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--no-install", action="store_true")
    args = p.parse_args()
    if not args.no_install:
        running = subprocess.check_output(["tasklist", "/FO", "CSV", "/NH"], text=True)
        if '"acs.exe"' in running.lower() or '"acs_x86.exe"' in running.lower():
            p.error("Close Assetto Corsa before installing")
    print(json.dumps(build_z16_overlay(install_live=not args.no_install), indent=2))


if __name__ == "__main__":
    main()
