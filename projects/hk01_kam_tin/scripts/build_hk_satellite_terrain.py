"""Build compressed whole-Hong-Kong LandsD aerial orthophoto terrain KN5s.

Uses official free Hong Kong Government Lands Department aerial imagery XYZ tiles
(https://mapapi.geodata.gov.hk/gs/api/v1.0.0/xyz/imagery/WGS84/{z}/{x}/{y}.png),
cached locally and packed into 2048x2048 BC1 DDS mipmapped tiles (8x8 XYZ tiles per
DDS block for zero-blur 1:1 fidelity, staying within the 2048 px verifier cap).

Outputs:
  - sat_terrain_hk.kn5    (Zoom 14 whole-territory drape, ~8.9 m/px, outside urban core)
  - sat_terrain_core.kn5  (Zoom 15 urban-core drape, ~4.45 m/px: HK Island / Kowloon /
                           Tsuen Wan / Tsing Yi / Kwai Chung / Sha Tin / TKO)
  - source/landsd_imagery_cache/hk_z14_mosaic.jpg (clean overview mosaic for previews)
"""
from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import io
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import urllib.error
import urllib.request

import numpy as np
from PIL import Image
from scipy.ndimage import binary_dilation

from collect_build_data import ROOT
from kn5_test_writer import export_arrays
from prepare_route_scenery import dds_mips

CACHE_DIR = ROOT / "source/landsd_imagery_cache"
TILE_URL = "https://mapapi.geodata.gov.hk/gs/api/v1.0.0/xyz/imagery/WGS84/{z}/{x}/{y}.png"
BLOCK_TILES = 8  # 8 * 256 = 2048 px exact BC1 DDS block
TILE_PX = 256
TERRAIN_STEP_M = 60.0
TERRAIN_CORRIDOR_M = 2400.0  # generous Google-Earth-like hill & coastal coverage
CORE_BBOX_Z15_BLOCKS = (53540 // 8, 53540 // 8 + 2, 28584 // 8, 28584 // 8 + 1)
# Verified below by block bounds: exact 3x2 Z15 blocks (24x16 tiles ≈ 27x18 km) over urban HK.

# Degree-2 HK1980 Grid (EPSG:2326) -> WGS84 (EPSG:4326) polynomial fit calibrated
# against 16 official LandsD geodetic.gov.hk/transform/v2/ control points
# (max residual 0.083 m east, 0.069 m north across HK).
_C_LON = np.array([
    -0.03398201583440692, 0.09709074560113316, -3.921416383928988e-05,
    1.4255555469411263e-07, 6.259847981869961e-05, -1.4249278261491138e-07,
])
_C_LAT = np.array([
    0.0441442224350002, 3.646484433096316e-05, 0.09030503490982841,
    -2.9130499999931257e-05, 2.3151201815464577e-07, -5.020715224597107e-07,
])
_C_E = np.array([
    3499.1560741461108, 10302.881109484373, 1.9616641400771186,
    -0.009770319369636127, -7.353760023462769, 0.013567523734309361,
])
_C_N = np.array([
    -4889.339710774616, -1.8245501872245313, 11073.498082074324,
    3.421510719523212, -0.02099921917510983, 0.06807783585077232,
])


def hk80_to_wgs84(e, n):
    """Vectorized EPSG:2326 (east, north) -> (lon, lat) in degrees."""
    x = (np.asarray(e, dtype=float) - 830000.0) / 1e4
    y = (np.asarray(n, dtype=float) - 825000.0) / 1e4
    lon = 114.15 + (_C_LON[0] + _C_LON[1] * x + _C_LON[2] * y
                    + _C_LON[3] * x * x + _C_LON[4] * x * y + _C_LON[5] * y * y)
    lat = 22.32 + (_C_LAT[0] + _C_LAT[1] * x + _C_LAT[2] * y
                   + _C_LAT[3] * x * x + _C_LAT[4] * x * y + _C_LAT[5] * y * y)
    return lon, lat


def wgs84_to_hk80(lon, lat):
    """Vectorized (lon, lat) -> EPSG:2326 (east, north) in metres."""
    x = (np.asarray(lon, dtype=float) - 114.15) * 10.0
    y = (np.asarray(lat, dtype=float) - 22.32) * 10.0
    e = 830000.0 + (_C_E[0] + _C_E[1] * x + _C_E[2] * y
                    + _C_E[3] * x * x + _C_E[4] * x * y + _C_E[5] * y * y)
    n = 825000.0 + (_C_N[0] + _C_N[1] * x + _C_N[2] * y
                    + _C_N[3] * x * x + _C_N[4] * x * y + _C_N[5] * y * y)
    return e, n


def lonlat_to_tile_xy(lon, lat, z):
    n = float(1 << z)
    fx = (np.asarray(lon, dtype=float) + 180.0) / 360.0 * n
    lat_r = np.radians(np.asarray(lat, dtype=float))
    fy = (1.0 - np.arcsinh(np.tan(lat_r)) / math.pi) / 2.0 * n
    return fx, fy


def tile_xy_to_lonlat(fx, fy, z):
    n = float(1 << z)
    lon = np.asarray(fx, dtype=float) / n * 360.0 - 180.0
    lat = np.degrees(np.arctan(np.sinh(math.pi * (1.0 - 2.0 * np.asarray(fy, dtype=float) / n))))
    return lon, lat


def urban_core_z15_blocks():
    """Compute exact 3x2 Z15 block range covering Tsing Yi..TKO & HK Island..Sha Tin."""
    w, n = hk80_to_wgs84(822500.0, 829500.0)
    e, s = hk80_to_wgs84(846500.0, 811500.0)
    fx0, fy0 = lonlat_to_tile_xy(w, n, 15)
    fx1, fy1 = lonlat_to_tile_xy(e, s, 15)
    return (
        int(math.floor(fx0 / BLOCK_TILES)),
        int(math.floor(fx1 / BLOCK_TILES)),
        int(math.floor(fy0 / BLOCK_TILES)),
        int(math.floor(fy1 / BLOCK_TILES)),
    )


def _fetch_one_tile(z, x, y, cache_dir=CACHE_DIR):
    path = cache_dir / str(z) / str(x) / f"{y}.png"
    if path.is_file() and path.stat().st_size > 0:
        return path, True
    path.parent.mkdir(parents=True, exist_ok=True)
    url = TILE_URL.format(z=z, x=x, y=y)
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "HK-1to1-AC-Track/1.0 (LandsD open data)"})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = r.read()
            if data[:8] == b"\x89PNG\r\n\x1a\n":
                path.write_bytes(data)
                return path, True
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None, False
        except Exception:
            if attempt == 2:
                return None, False
    return None, False


def fetch_blocks(z, blocks, cache_dir=CACHE_DIR, workers=12):
    """Fetch all XYZ tiles belonging to the given list of (bx, by) 8x8 blocks."""
    coords = []
    for bx, by in sorted(set(blocks)):
        for dx in range(BLOCK_TILES):
            for dy in range(BLOCK_TILES):
                coords.append((z, bx * BLOCK_TILES + dx, by * BLOCK_TILES + dy))
    missing = [c for c in coords if not (cache_dir / str(c[0]) / str(c[1]) / f"{c[2]}.png").is_file()]
    if missing:
        print(f"Fetching {len(missing)} LandsD Z{z} imagery tiles ({len(set(blocks))} blocks)...")
        ok = 0
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_fetch_one_tile, z, x, y, cache_dir) for z, x, y in missing]
            for fut in as_completed(futs):
                _, good = fut.result()
                if good:
                    ok += 1
        print(f"  Fetched {ok}/{len(missing)} Z{z} tiles (cached under {cache_dir}).")
    return coords


def stitch_block_dds(z, bx, by, out_dds, cache_dir=CACHE_DIR):
    """Stitch an 8x8 tile block into a crisp 2048x2048 BC1 DDS texture."""
    canvas = Image.new("RGB", (BLOCK_TILES * TILE_PX, BLOCK_TILES * TILE_PX), (22, 52, 68))
    any_tile = False
    for dx in range(BLOCK_TILES):
        for dy in range(BLOCK_TILES):
            p = cache_dir / str(z) / str(bx * BLOCK_TILES + dx) / f"{by * BLOCK_TILES + dy}.png"
            if p.is_file():
                try:
                    with Image.open(p) as im:
                        canvas.paste(im.convert("RGB"), (dx * TILE_PX, dy * TILE_PX))
                        any_tile = True
                except Exception:
                    pass
    if any_tile:
        dds_mips(canvas, out_dds)
    return canvas if any_tile else None


def save_overview_mosaic(z, blocks, out_jpg, cache_dir=CACHE_DIR, scale_px=128):
    """Save a compact overview JPEG of Z14 blocks for Content Manager previews."""
    bxs = [b[0] for b in blocks]
    bys = [b[1] for b in blocks]
    bx0, bx1, by0, by1 = min(bxs), max(bxs), min(bys), max(bys)
    w = (bx1 - bx0 + 1) * BLOCK_TILES * scale_px
    h = (by1 - by0 + 1) * BLOCK_TILES * scale_px
    mosaic = Image.new("RGB", (w, h), (18, 42, 58))
    for bx, by in sorted(set(blocks)):
        for dx in range(BLOCK_TILES):
            for dy in range(BLOCK_TILES):
                p = cache_dir / str(z) / str(bx * BLOCK_TILES + dx) / f"{by * BLOCK_TILES + dy}.png"
                if p.is_file():
                    with Image.open(p) as im:
                        tile = im.convert("RGB").resize((scale_px, scale_px), Image.Resampling.BILINEAR)
                        mosaic.paste(tile, (((bx - bx0) * BLOCK_TILES + dx) * scale_px,
                                            ((by - by0) * BLOCK_TILES + dy) * scale_px))
    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    mosaic.save(out_jpg, quality=88)
    return {
        "zoom": z,
        "tx0": bx0 * BLOCK_TILES,
        "ty0": by0 * BLOCK_TILES,
        "ntx": (bx1 - bx0 + 1) * BLOCK_TILES,
        "nty": (by1 - by0 + 1) * BLOCK_TILES,
        "path": str(out_jpg),
    }


def _pack_terrain_kn5(cells_by_block, xx, yy, zz, z_zoom, origin, output, *,
                      kn5_name, prefix, root_name, tex_tmp):
    """Export grouped satellite terrain blocks into one KN5 with <=2048 px BC1 DDS."""
    meshes = []
    materials = []
    textures = []
    mat_settings = {}
    used_blocks = sorted(cells_by_block.keys())
    if not used_blocks:
        return None, 0

    fetch_blocks(z_zoom, used_blocks)
    for bx, by in used_blocks:
        tex_name = f"sat_z{z_zoom}_{bx}_{by}.dds"
        mat_name = f"SAT_Z{z_zoom}_{bx}_{by}"
        dds_path = tex_tmp / tex_name
        ok = stitch_block_dds(z_zoom, bx, by, dds_path)
        if ok is None:
            continue
        materials.append((mat_name, tex_name))
        textures.append((tex_name, dds_path))
        mat_settings[mat_name] = {"ambient": 0.50, "diffuse": 0.72, "specular": 0.02}

        ci, cj = cells_by_block[(bx, by)]
        tx0, ty0 = bx * BLOCK_TILES, by * BLOCK_TILES
        chunk_idx = 0
        for start in range(0, len(ci), 6000):
            ri, rj = ci[start:start + 6000], cj[start:start + 6000]
            # Per-quad unique vertices (4 per quad) so UVs stay crisp across block edges.
            e_q = np.stack([xx[ri, rj], xx[ri, rj + 1], xx[ri + 1, rj + 1], xx[ri + 1, rj]], axis=1)
            n_q = np.stack([yy[ri, rj], yy[ri, rj + 1], yy[ri + 1, rj + 1], yy[ri + 1, rj]], axis=1)
            z_q = np.stack([zz[ri, rj], zz[ri, rj + 1], zz[ri + 1, rj + 1], zz[ri + 1, rj]], axis=1)
            lon_q, lat_q = hk80_to_wgs84(e_q, n_q)
            fx_q, fy_q = lonlat_to_tile_xy(lon_q, lat_q, z_zoom)
            uv = np.stack([(fx_q - tx0) / BLOCK_TILES, (fy_q - ty0) / BLOCK_TILES], axis=2).reshape(-1, 2)
            # Clamp slightly inside [0, 1] to prevent seam wrap bleed on edges.
            uv = np.clip(uv, 0.0005, 0.9995)

            pos = np.stack([
                e_q - origin[0],
                z_q,
                origin[1] - n_q,
            ], axis=2).reshape(-1, 3)

            base = np.arange(len(ri), dtype=np.int32) * 4
            faces = np.stack([
                np.stack([base, base + 1, base + 2], axis=1),
                np.stack([base, base + 2, base + 3], axis=1),
            ], axis=1).reshape(-1, 3)
            # Ensure triangle normals face +Y
            tri0 = pos[faces[0]]
            if np.cross(tri0[1] - tri0[0], tri0[2] - tri0[0])[1] < 0:
                faces = faces[:, [0, 2, 1]]

            tri = pos[faces]
            tfn = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
            normals = np.zeros_like(pos)
            np.add.at(normals, faces[:, 0], tfn)
            np.add.at(normals, faces[:, 1], tfn)
            np.add.at(normals, faces[:, 2], tfn)
            normals /= np.maximum(np.linalg.norm(normals, axis=1), 1e-8)[:, None]

            verts = np.hstack([pos, normals, uv]).astype("<f4")
            xyz_t = verts[faces, :3].astype(float)
            valid = np.linalg.norm(np.cross(xyz_t[:, 1] - xyz_t[:, 0], xyz_t[:, 2] - xyz_t[:, 0]), axis=1) > 1e-6
            faces = faces[valid]
            if len(faces):
                meshes.append((f"{prefix}_{bx}_{by}_{chunk_idx}", verts, faces, mat_name, False, True, 30000.0))
                chunk_idx += 1

    if not meshes:
        return None, 0
    kn5_path = output / kn5_name
    export_arrays(kn5_path, meshes, materials, textures, [],
                  material_settings=mat_settings, root_name=root_name)
    return kn5_path, len(textures)


def build_satellite_terrains(node_pieces, origin, terrain, output):
    """Build whole-HK Z14 + urban-core Z15 LandsD aerial satellite terrain KN5s."""
    all_pts = np.concatenate([pts for _, _, pts, _ in node_pieces], axis=0)
    minx, miny = all_pts.min(axis=0) - TERRAIN_CORRIDOR_M
    maxx, maxy = all_pts.max(axis=0) + TERRAIN_CORRIDOR_M
    gx0 = math.floor(minx / TERRAIN_STEP_M) * TERRAIN_STEP_M
    gy0 = math.floor(miny / TERRAIN_STEP_M) * TERRAIN_STEP_M
    nx = int(math.ceil((maxx - gx0) / TERRAIN_STEP_M))
    ny = int(math.ceil((maxy - gy0) / TERRAIN_STEP_M))

    road_mask = np.zeros((ny, nx), dtype=bool)
    at_grade_mask = np.zeros((ny, nx), dtype=bool)
    for _, cls, pts, _ in node_pieces:
        for k in range(len(pts) - 1):
            a, b = pts[k], pts[k + 1]
            d = float(np.linalg.norm(b - a))
            steps = max(1, int(math.ceil(d / (TERRAIN_STEP_M * 0.5))))
            t = np.linspace(0.0, 1.0, steps + 1)[:, None]
            sp = a + (b - a) * t
            ix = np.clip(((sp[:, 0] - gx0) / TERRAIN_STEP_M).astype(int), 0, nx - 1)
            iy = np.clip(((sp[:, 1] - gy0) / TERRAIN_STEP_M).astype(int), 0, ny - 1)
            road_mask[iy, ix] = True
            if cls == "at_grade":
                at_grade_mask[iy, ix] = True

    dil_r = int(round(TERRAIN_CORRIDOR_M / TERRAIN_STEP_M))
    keep_cell = binary_dilation(road_mask, iterations=dil_r)
    depress = binary_dilation(at_grade_mask, iterations=1)

    xs = gx0 + np.arange(nx + 1) * TERRAIN_STEP_M
    ys = gy0 + np.arange(ny + 1) * TERRAIN_STEP_M
    xx, yy = np.meshgrid(xs, ys)
    zz = terrain.height(np.column_stack([xx.ravel(), yy.ravel()])).reshape(xx.shape)
    zz = np.where(np.isfinite(zz), zz, -2.0)

    # Also keep ALL Hong Kong land cells above +2.0 m inside the road envelope
    # so mountain silhouettes (Tai Mo Shan, Lantau Peak, Ma On Shan, Peak) look whole.
    land_cell = (zz[:-1, :-1] > 2.0) | (zz[:-1, 1:] > 2.0) | (zz[1:, :-1] > 2.0) | (zz[1:, 1:] > 2.0)
    keep_cell |= land_cell

    # Depress vertices near at-grade roads so hillsides never poke through tarmac.
    dep_v = np.zeros_like(zz, dtype=bool)
    dep_v[:-1, :-1] |= depress
    dep_v[:-1, 1:] |= depress
    dep_v[1:, :-1] |= depress
    dep_v[1:, 1:] |= depress
    zz = np.where(dep_v & (zz > 0.0), zz - 2.8, zz)

    ci, cj = np.nonzero(keep_cell)
    above = (zz[ci, cj] > -0.5) | (zz[ci, cj + 1] > -0.5) | (zz[ci + 1, cj] > -0.5) | (zz[ci + 1, cj + 1] > -0.5)
    ci, cj = ci[above], cj[above]

    # Cell centres in WGS84 -> assign Z15 inside urban core blocks, Z14 outside.
    ce = 0.5 * (xx[ci, cj] + xx[ci + 1, cj + 1])
    cn = 0.5 * (yy[ci, cj] + yy[ci + 1, cj + 1])
    clon, clat = hk80_to_wgs84(ce, cn)
    fx15, fy15 = lonlat_to_tile_xy(clon, clat, 15)
    bx15 = np.floor(fx15 / BLOCK_TILES).astype(int)
    by15 = np.floor(fy15 / BLOCK_TILES).astype(int)
    cbx0, cbx1, cby0, cby1 = urban_core_z15_blocks()
    in_core = (bx15 >= cbx0) & (bx15 <= cbx1) & (by15 >= cby0) & (by15 <= cby1)

    fx14, fy14 = lonlat_to_tile_xy(clon, clat, 14)
    bx14 = np.floor(fx14 / BLOCK_TILES).astype(int)
    by14 = np.floor(fy14 / BLOCK_TILES).astype(int)

    z14_groups = defaultdict(list)
    z15_groups = defaultdict(list)
    for k in range(len(ci)):
        if in_core[k]:
            z15_groups[(int(bx15[k]), int(by15[k]))].append((int(ci[k]), int(cj[k])))
        else:
            z14_groups[(int(bx14[k]), int(by14[k]))].append((int(ci[k]), int(cj[k])))

    z14_arrays = {b: (np.array([p[0] for p in lst]), np.array([p[1] for p in lst])) for b, lst in z14_groups.items()}
    z15_arrays = {b: (np.array([p[0] for p in lst]), np.array([p[1] for p in lst])) for b, lst in z15_groups.items()}

    # Ensure overview mosaic covers full HK Z14 footprint too.
    all_z14_blocks = sorted(set(z14_arrays.keys()) | {(int(b14x), int(b14y)) for b14x, b14y in zip(bx14, by14)})

    with TemporaryDirectory(prefix="hk_sat_dds_") as tmp:
        tex_tmp = Path(tmp)
        kn5_hk, n14 = _pack_terrain_kn5(
            z14_arrays, xx, yy, zz, 14, origin, output,
            kn5_name="sat_terrain_hk.kn5", prefix="SAT_HK", root_name="HK_SAT_TERRAIN_Z14", tex_tmp=tex_tmp,
        )
        kn5_core, n15 = _pack_terrain_kn5(
            z15_arrays, xx, yy, zz, 15, origin, output,
            kn5_name="sat_terrain_core.kn5", prefix="SAT_CORE", root_name="HK_SAT_TERRAIN_Z15", tex_tmp=tex_tmp,
        )

    # Save overview mosaic for Content Manager Google-Maps-style previews.
    fetch_blocks(14, all_z14_blocks)
    mosaic_meta = save_overview_mosaic(14, all_z14_blocks, CACHE_DIR / "hk_z14_mosaic.jpg", scale_px=64)
    return {
        "sat_terrain_hk": kn5_hk,
        "sat_terrain_core": kn5_core,
        "z14_textures": n14,
        "z15_textures": n15,
        "water_bounds": (gx0, gy0, nx, ny),
        "mosaic": mosaic_meta,
    }
