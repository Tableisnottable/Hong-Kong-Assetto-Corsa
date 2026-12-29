"""Build lightweight shared-atlas 3D Hong Kong corridor buildings.

Reads existing OSM footprints/heights from gis/hong_kong_master/regions/*/
building_footprints_grid.json, filters to buildings within 420 m of Phase 1/2
roads (excluding any footprint intersecting road corridors), and extrudes
low-poly box-UV'd architecture using ONLY 4 shared 1024x1024 BC1 DDS atlases
(~2.8 MB GPU VRAM total across all of Hong Kong, vs 8.39 GB in v0.4.6).
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image, ImageDraw
import shapely as geo
from shapely.geometry import LineString, Polygon, shape
from shapely.strtree import STRtree

from build_hong_kong_tracks import MASTER
from kn5_test_writer import export_arrays
from prepare_route_scenery import dds_mips

CORRIDOR_M = 420.0
ROAD_CLEAR_M = 2.0
CHUNK_M = 6000.0
SIMPLIFY_M = 1.0
MAX_BUILDINGS_PER_CHUNK = 4500


def make_building_atlases(tex_dir):
    """Create 4 crisp shared HK façade & rooftop 1024x1024 BC1 DDS atlases (~2.8 MB VRAM)."""
    tex_dir.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(2026)

    def _finish(img, name):
        p = tex_dir / name
        dds_mips(img, p)
        return p

    # 1. Commercial glass curtain wall (Central / ICC / West Kowloon / Kwun Tong)
    s = 512
    base = np.full((s, s, 3), (46, 66, 86), dtype=np.int16)
    base += rng.integers(-6, 7, (s, s, 1))
    im_g = Image.fromarray(np.clip(base, 0, 255).astype(np.uint8), "RGB")
    dr = ImageDraw.Draw(im_g)
    for y in range(0, s, 32):
        # Spandrel band
        dr.rectangle((0, y, s - 1, y + 7), fill=(32, 44, 58))
        for x in range(0, s, 16):
            tint = int(rng.integers(-12, 24))
            lit = rng.random() < 0.14
            if lit:
                col = (195 + int(rng.integers(-15, 25)), 205 + int(rng.integers(-15, 20)), 180 + int(rng.integers(-20, 25)))
            else:
                col = (max(20, 62 + tint), max(30, 92 + tint), max(40, 118 + tint))
            dr.rectangle((x + 1, y + 8, x + 14, y + 30), fill=col)
            # Subtle vertical mullion highlight
            dr.line((x, y, x, y + 31), fill=(95, 112, 128), width=1)
    glass = _finish(im_g, "hk_bldg_glass.dds")

    # 2. HK Residential tower estate (light concrete + recessed windows + AC units)
    base = np.full((s, s, 3), (186, 178, 164), dtype=np.int16)
    base += rng.integers(-10, 10, (s, s, 1))
    im_r = Image.fromarray(np.clip(base, 0, 255).astype(np.uint8), "RGB")
    dr = ImageDraw.Draw(im_r)
    for y in range(0, s, 32):
        dr.line((0, y, s - 1, y), fill=(138, 130, 118), width=2)
        dr.line((0, y + 30, s - 1, y + 30), fill=(210, 202, 188), width=1)
        for x in range(4, s, 32):
            lit = rng.random() < 0.16
            if lit:
                wcol = (232, 206, 146)
            else:
                sh = int(rng.integers(32, 62))
                wcol = (sh, sh + 8, sh + 16)
            dr.rectangle((x, y + 7, x + 18, y + 23), fill=wcol, outline=(96, 92, 86))
            # AC unit box beside window
            if rng.random() < 0.72:
                dr.rectangle((x + 20, y + 15, x + 26, y + 22), fill=(154, 152, 148), outline=(92, 92, 90))
    resi = _finish(im_r, "hk_bldg_resi.dds")

    # 3. HK mixed / tong lau / industrial concrete grid
    base = np.full((s, s, 3), (154, 148, 136), dtype=np.int16)
    base += rng.integers(-12, 12, (s, s, 1))
    im_m = Image.fromarray(np.clip(base, 0, 255).astype(np.uint8), "RGB")
    dr = ImageDraw.Draw(im_m)
    for y in range(0, s, 32):
        dr.rectangle((0, y, s - 1, y + 4), fill=(112, 108, 100))
        for x in range(4, s, 24):
            lit = rng.random() < 0.12
            if lit:
                wcol = (218, 198, 144)
            else:
                sh = int(rng.integers(30, 58))
                wcol = (sh + 4, sh + 6, sh + 10)
            dr.rectangle((x, y + 7, x + 14, y + 25), fill=wcol, outline=(84, 82, 78))
    mix = _finish(im_m, "hk_bldg_mix.dds")

    # 4. Flat concrete rooftop
    base = np.full((256, 256, 3), (132, 130, 124), dtype=np.int16)
    base += rng.integers(-14, 14, (256, 256, 1))
    im_t = Image.fromarray(np.clip(base, 0, 255).astype(np.uint8), "RGB")
    dr = ImageDraw.Draw(im_t)
    dr.rectangle((0, 0, 255, 255), outline=(92, 90, 86), width=6)
    for _ in range(10):
        rx, ry = int(rng.integers(24, 210)), int(rng.integers(24, 210))
        dr.rectangle((rx, ry, rx + 22, ry + 16), fill=(158, 158, 154), outline=(88, 88, 84))
    roof = _finish(im_t, "hk_bldg_roof.dds")

    return {
        "hk_bldg_glass.dds": glass,
        "hk_bldg_resi.dds": resi,
        "hk_bldg_mix.dds": mix,
        "hk_bldg_roof.dds": roof,
    }


def estimate_height_and_style(tags):
    """Estimate HK building height (metres) and façade material class."""
    btype = (tags.get("building") or "").lower()
    h = None
    raw_h = tags.get("height", "")
    if raw_h:
        try:
            h = float(str(raw_h).lower().replace("m", "").strip().split()[0])
        except Exception:
            h = None
    if h is None and tags.get("building:levels"):
        try:
            h = float(str(tags["building:levels"]).strip().split(";")[0]) * 3.4
        except Exception:
            h = None
    if h is None:
        if btype in ("commercial", "office", "hotel"):
            h = 38.0
        elif btype in ("apartments", "residential"):
            h = 30.0
        elif btype in ("industrial", "warehouse"):
            h = 16.0
        elif btype in ("retail", "supermarket", "school", "hospital"):
            h = 14.0
        elif btype in ("house", "detached", "village", "bungalow"):
            h = 9.0
        else:
            h = 15.0
    h = max(4.5, min(420.0, h))
    if btype in ("commercial", "office", "hotel") or h >= 95.0:
        style = "GLASS"
    elif btype in ("apartments", "residential", "dormitory") or (btype == "yes" and h >= 28.0):
        style = "RESI"
    else:
        style = "MIX"
    return h, style


def extrude_building_to_ac(ring_en, base_y, top_y, origin):
    """Extrude a 2D closed EPSG:2326 ring into AC wall + flat roof (verts, faces)."""
    pts = np.asarray(ring_en[:-1], dtype=float)
    if len(pts) < 3:
        return None
    # Compute signed area in (E, N): positive = CCW -> outward edge normal is (dy, -dx).
    area2 = float(np.sum(pts[:, 0] * np.roll(pts[:, 1], -1) - np.roll(pts[:, 0], -1) * pts[:, 1]))
    if abs(area2) < 12.0:
        return None
    if area2 < 0:
        pts = pts[::-1]

    n = len(pts)
    wall_verts = []
    wall_faces = []
    voff = 0
    tile_m = 24.0
    for i in range(n):
        a = pts[i]
        b = pts[(i + 1) % n]
        d = b - a
        seg_l = float(np.linalg.norm(d))
        if seg_l < 0.5:
            continue
        # Outward normal in (E, N) for CCW polygon is (dy, -dx)/len -> AC (nx, 0, -ny)
        nx_en, ny_en = d[1] / seg_l, -d[0] / seg_l
        n_ac = np.array([nx_en, 0.0, -ny_en])
        p0 = np.array([a[0] - origin[0], base_y, origin[1] - a[1]])
        p1 = np.array([b[0] - origin[0], base_y, origin[1] - b[1]])
        p2 = np.array([b[0] - origin[0], top_y, origin[1] - b[1]])
        p3 = np.array([a[0] - origin[0], top_y, origin[1] - a[1]])
        u1 = seg_l / tile_m
        v_top = (top_y - base_y) / tile_m
        quad = np.array([
            [*p0, *n_ac, 0.0, v_top],
            [*p1, *n_ac, u1, v_top],
            [*p2, *n_ac, u1, 0.0],
            [*p3, *n_ac, 0.0, 0.0],
        ], dtype="<f4")
        f = np.array([[voff, voff + 1, voff + 2], [voff, voff + 2, voff + 3]], dtype=np.int32)
        fn = np.cross(quad[1, :3] - quad[0, :3], quad[2, :3] - quad[0, :3])
        if np.dot(fn, n_ac) < 0:
            f = f[:, [0, 2, 1]]
        wall_verts.append(quad)
        wall_faces.append(f)
        voff += 4
    if not wall_verts:
        return None

    # Simple fan triangulation via Shapely ear-clip (safe for concave HK podiums/H-blocks).
    roof_verts = []
    roof_faces = []
    try:
        poly = Polygon(pts)
        if not poly.is_valid:
            poly = poly.buffer(0)
        tris = geo.constrained_delaunay_triangles(poly)
        r_off = 0
        for g in getattr(tris, "geoms", []):
            if not poly.covers(g.representative_point()):
                continue
            rc = np.asarray(g.exterior.coords[:3], dtype=float)
            pos = np.column_stack([rc[:, 0] - origin[0], np.full(3, top_y), origin[1] - rc[:, 1]])
            fn = np.cross(pos[1] - pos[0], pos[2] - pos[0])
            order = [0, 1, 2] if fn[1] >= 0 else [0, 2, 1]
            pos = pos[order]
            uv = pos[:, [0, 2]] / 20.0
            nrm = np.tile([0.0, 1.0, 0.0], (3, 1))
            roof_verts.append(np.hstack([pos, nrm, uv]).astype("<f4"))
            roof_faces.append(np.array([[r_off, r_off + 1, r_off + 2]], dtype=np.int32))
            r_off += 3
    except Exception:
        pass

    wv = np.concatenate(wall_verts, axis=0)
    wf = np.concatenate(wall_faces, axis=0)
    rv = np.concatenate(roof_verts, axis=0) if roof_verts else None
    rf = np.concatenate(roof_faces, axis=0) if roof_faces else None
    return wv, wf, rv, rf


class _BuildingBatch:
    def __init__(self, prefix, material, lodout):
        self.prefix = prefix
        self.material = material
        self.lodout = lodout
        self.chunks = []
        self._v, self._f = [], []
        self._vc = self._fc = 0

    def add(self, v, f):
        if v is None or f is None or not len(f):
            return
        xyz = v[f, :3].astype(float)
        ok = np.linalg.norm(np.cross(xyz[:, 1] - xyz[:, 0], xyz[:, 2] - xyz[:, 0]), axis=1) > 1e-6
        f = f[ok]
        if not len(f):
            return
        if self._vc + len(v) > 58000 or self._fc + len(f) > 19000:
            self.flush()
        self._v.append(v)
        self._f.append(f + self._vc)
        self._vc += len(v)
        self._fc += len(f)

    def flush(self):
        if not self._v:
            return
        v = np.concatenate(self._v, axis=0).astype("<f4")
        f = np.concatenate(self._f, axis=0).astype(np.int32)
        self.chunks.append((f"{self.prefix}_{len(self.chunks)}", v, f, self.material, False, True, self.lodout))
        self._v, self._f = [], []
        self._vc = self._fc = 0

    def finalize(self):
        self.flush()
        return self.chunks


def build_corridor_buildings(node_pieces, roads, origin, terrain, output, master=MASTER):
    """Export additive corridor-only 3D HK building KN5s sharing 4 tiny atlases."""
    # Spatial index of all Phase 1/2 road lines for fast 420 m corridor & 2 m clearance checks.
    road_lines = []
    road_clear_polys = []
    for idx, cls, pts, _ in node_pieces:
        if len(pts) < 2:
            continue
        ls = LineString(pts)
        road_lines.append(ls)
        hw = max(2.2, min(12.5, float(roads[idx]["width_m"]) * 0.5)) + ROAD_CLEAR_M
        road_clear_polys.append(ls.buffer(hw, cap_style=2, join_style=2))
    tree_near = STRtree(road_lines)
    tree_clr = STRtree(road_clear_polys)

    # Deduplicate OSM building IDs across overlapping 6x6 km regional tiles.
    seen_ids = set()
    kept_by_chunk = {}
    for bp in sorted((master / "regions").glob("*/building_footprints_grid.json")):
        data = json.loads(bp.read_text(encoding="utf-8"))
        for b in data.get("buildings", []):
            oid = (b.get("osm_type", "way"), b.get("osm_id"))
            if oid in seen_ids:
                continue
            g = b.get("geometry")
            if not g or g.get("type") not in ("Polygon", "MultiPolygon"):
                continue
            try:
                poly = shape(g)
            except Exception:
                continue
            if poly.is_empty:
                continue
            c = poly.centroid
            # Fast corridor check: any road line within CORRIDOR_M.
            if len(tree_near.query(c.buffer(CORRIDOR_M), predicate="intersects")) == 0:
                continue
            # Skip footprints encroaching onto any road ribbon.
            if len(tree_clr.query(poly, predicate="intersects")) > 0:
                continue
            seen_ids.add(oid)
            h, style = estimate_height_and_style(b.get("tags", {}))
            cx = int(math.floor(c.x / CHUNK_M) * CHUNK_M // 1000)
            cy = int(math.floor(c.y / CHUNK_M) * CHUNK_M // 1000)
            kept_by_chunk.setdefault((cx, cy), []).append((h, style, poly, (c.x, c.y)))

    total_buildings = 0
    total_tris = 0
    files = []
    materials = [
        ("BLDG_GLASS", "hk_bldg_glass.dds"),
        ("BLDG_RESI", "hk_bldg_resi.dds"),
        ("BLDG_MIX", "hk_bldg_mix.dds"),
        ("BLDG_ROOF", "hk_bldg_roof.dds"),
    ]
    mat_settings = {
        "BLDG_GLASS": {"ambient": 0.42, "diffuse": 0.65, "specular": 0.28, "specular_exp": 48},
        "BLDG_RESI": {"ambient": 0.45, "diffuse": 0.72, "specular": 0.04},
        "BLDG_MIX": {"ambient": 0.44, "diffuse": 0.70, "specular": 0.03},
        "BLDG_ROOF": {"ambient": 0.42, "diffuse": 0.62, "specular": 0.02},
    }

    with TemporaryDirectory(prefix="hk_bldg_tex_") as tmp:
        atlases = make_building_atlases(Path(tmp))
        textures = [(nm, atlases[nm]) for nm in ("hk_bldg_glass.dds", "hk_bldg_resi.dds", "hk_bldg_mix.dds", "hk_bldg_roof.dds")]

        for (cx, cy) in sorted(kept_by_chunk.keys()):
            items = kept_by_chunk[(cx, cy)]
            # Keep tallest landmark buildings first if a super-dense chunk exceeds budget.
            if len(items) > MAX_BUILDINGS_PER_CHUNK:
                items.sort(key=lambda x: -x[0])
                items = items[:MAX_BUILDINGS_PER_CHUNK]

            centres = np.asarray([it[3] for it in items], dtype=float)
            grounds = terrain.height(centres)
            grounds = np.where(np.isfinite(grounds), grounds, 2.0)

            batches = {
                ("HIGH", "BLDG_GLASS"): _BuildingBatch(f"BLDG_H_GL_{cx}_{cy}", "BLDG_GLASS", 3800.0),
                ("HIGH", "BLDG_RESI"): _BuildingBatch(f"BLDG_H_RS_{cx}_{cy}", "BLDG_RESI", 3600.0),
                ("HIGH", "BLDG_MIX"): _BuildingBatch(f"BLDG_H_MX_{cx}_{cy}", "BLDG_MIX", 3400.0),
                ("MID", "BLDG_GLASS"): _BuildingBatch(f"BLDG_M_GL_{cx}_{cy}", "BLDG_GLASS", 1700.0),
                ("MID", "BLDG_RESI"): _BuildingBatch(f"BLDG_M_RS_{cx}_{cy}", "BLDG_RESI", 1500.0),
                ("MID", "BLDG_MIX"): _BuildingBatch(f"BLDG_M_MX_{cx}_{cy}", "BLDG_MIX", 1400.0),
                ("LOW", "BLDG_GLASS"): _BuildingBatch(f"BLDG_L_GL_{cx}_{cy}", "BLDG_GLASS", 800.0),
                ("LOW", "BLDG_RESI"): _BuildingBatch(f"BLDG_L_RS_{cx}_{cy}", "BLDG_RESI", 750.0),
                ("LOW", "BLDG_MIX"): _BuildingBatch(f"BLDG_L_MX_{cx}_{cy}", "BLDG_MIX", 700.0),
                ("ROOF", "BLDG_ROOF"): _BuildingBatch(f"BLDG_RF_{cx}_{cy}", "BLDG_ROOF", 2500.0),
            }

            for (h, style, poly, _), g_y in zip(items, grounds):
                base_y = max(-2.0, float(g_y) - 3.0)
                top_y = float(g_y) + h
                tier = "HIGH" if h >= 55.0 else ("MID" if h >= 20.0 else "LOW")
                mat = f"BLDG_{style}"
                polys = [poly] if poly.geom_type == "Polygon" else list(poly.geoms)
                for p in polys:
                    sp = p.simplify(SIMPLIFY_M, preserve_topology=True)
                    if sp.is_empty or sp.geom_type != "Polygon":
                        continue
                    ext = extrude_building_to_ac(list(sp.exterior.coords), base_y, top_y, origin)
                    if ext is None:
                        continue
                    wv, wf, rv, rf = ext
                    batches[(tier, mat)].add(wv, wf)
                    if rv is not None and rf is not None:
                        batches[("ROOF", "BLDG_ROOF")].add(rv, rf)
                    total_buildings += 1

            meshes = []
            for bt in batches.values():
                meshes.extend(bt.finalize())
            if not meshes:
                continue
            kn5_path = output / f"buildings_e{cx}_n{cy}.kn5"
            res = export_arrays(kn5_path, meshes, materials, textures, [],
                                material_settings=mat_settings, root_name=f"BLDG_E{cx}_N{cy}")
            total_tris += res["triangles"]
            files.append(kn5_path.name)

    return files, total_buildings, total_tris
