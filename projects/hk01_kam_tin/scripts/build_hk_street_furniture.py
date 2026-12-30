"""Build lightweight HK roadside furniture: lampposts, overhead gantries & tropical trees.

Shared-texture budget (<3 MB GPU VRAM total across all of Hong Kong):
  - hk_steel.dds         (256x256 BC1 DDS, galvanized poles/trusses/guardrails)
  - hk_lamp_head.dds     (128x128 BC1 DDS, warm-white LED highway luminaire lens)
  - hk_gantry_sign.dds   (1024x256 BC1 DDS, HK dark-green bilingual overhead gantry board)
  - hk_tree_cutout.png   (512x512 RGBA cutout composited from Poly Haven island_tree_01)
"""
from __future__ import annotations

import math
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from shapely.geometry import LineString
from shapely.strtree import STRtree

from collect_build_data import ROOT
from kn5_test_writer import export_arrays
from prepare_route_scenery import dds_mips

FINISH_LIBRARY = ROOT / "source/finish_library"
CHUNK_M = 6000.0
LAMP_SPACING_M = 44.0
GANTRY_SPACING_M = 950.0
TREE_SPACING_MIN_M = 34.0
TREE_SPACING_MAX_M = 58.0


def _pick_font(size):
    for fp in (
        r"C:\Windows\Fonts\msjhbd.ttc",
        r"C:\Windows\Fonts\msjh.ttc",
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\arial.ttf",
    ):
        if Path(fp).is_file():
            try:
                return ImageFont.truetype(fp, size)
            except Exception:
                pass
    return ImageFont.load_default()


def make_furniture_textures(tex_dir):
    tex_dir.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(108)

    # 1. Galvanized steel
    st = np.clip(118 + rng.normal(0, 8, (256, 256, 1)), 88, 152).astype(np.uint8)
    steel_p = tex_dir / "hk_steel.dds"
    dds_mips(Image.fromarray(np.repeat(st, 3, axis=2)), steel_p)

    # 2. LED luminaire head (bright warm-white centre, dark housing rim)
    lh = np.full((128, 128, 3), (42, 46, 52), dtype=np.uint8)
    lh[20:108, 16:112] = (255, 244, 222)
    lamp_p = tex_dir / "hk_lamp_head.dds"
    dds_mips(Image.fromarray(lh), lamp_p)

    # 3. Authentic HK dark-green bilingual overhead expressway gantry signboard
    gw, gh = 1024, 256
    g_im = Image.new("RGB", (gw, gh), (0, 96, 58))
    gd = ImageDraw.Draw(g_im)
    gd.rounded_rectangle((12, 12, gw - 12, gh - 12), radius=14, outline=(242, 245, 242), width=7)
    gd.line((gw // 2, 28, gw // 2, gh - 28), fill=(235, 240, 235), width=4)
    f_zh = _pick_font(54)
    f_en = _pick_font(34)
    gd.text((48, 36), "九龍  /  沙田", fill=(248, 250, 248), font=f_zh)
    gd.text((48, 112), "Kowloon  /  Sha Tin", fill=(240, 245, 240), font=f_en)
    gd.text((gw // 2 + 38, 36), "荃灣  /  機場", fill=(248, 250, 248), font=f_zh)
    gd.text((gw // 2 + 38, 112), "Tsuen Wan  /  Airport", fill=(240, 245, 240), font=f_en)
    # Downward lane arrows
    for ax in (190, 340, gw // 2 + 170, gw // 2 + 340):
        gd.polygon([(ax, 224), (ax - 22, 186), (ax - 8, 186), (ax - 8, 162),
                    (ax + 8, 162), (ax + 8, 186), (ax + 22, 186)], fill=(248, 250, 248))
    sign_p = tex_dir / "hk_gantry_sign.dds"
    dds_mips(g_im, sign_p)

    # 4. Photographed subtropical tree cutout RGBA PNG (Poly Haven island_tree_01)
    leaf_d = FINISH_LIBRARY / "island_tree_01/island_tree_01_leaves_diff_1k.png"
    leaf_a = FINISH_LIBRARY / "island_tree_01/island_tree_01_leaves_alpha_1k.png"
    tree_p = tex_dir / "hk_tree_cutout.png"
    if leaf_d.is_file() and leaf_a.is_file():
        with Image.open(leaf_d) as im_d, Image.open(leaf_a) as im_a:
            rgb = np.asarray(im_d.convert("RGB").resize((256, 256), Image.Resampling.LANCZOS))
            alpha = np.asarray(im_a.convert("L").resize((256, 256), Image.Resampling.LANCZOS))
        # Build a lush, dense Hong Kong banyan/camphor crown on 512x512 RGBA
        canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
        cd = ImageDraw.Draw(canvas)
        # Tapered dark bark trunk & forked upper limbs hidden inside dense canopy
        cd.polygon([(232, 511), (280, 511), (268, 250), (244, 250)], fill=(66, 52, 38, 255))
        cd.polygon([(248, 300), (264, 300), (200, 195), (186, 205)], fill=(58, 46, 34, 255))
        cd.polygon([(248, 300), (264, 300), (326, 205), (312, 195)], fill=(58, 46, 34, 255))
        # Subtle deep-green interior shadow backing so canopy feels solid & natural
        rng_t = np.random.default_rng(303)
        for bx, by, br in ((256, 175, 118), (175, 205, 88), (336, 205, 88), (215, 128, 82), (298, 130, 82)):
            cd.ellipse((bx - br, by - int(br * 0.85), bx + br, by + int(br * 0.85)), fill=(28, 52, 22, 235))
        leaf_rgba = Image.fromarray(np.dstack([rgb, alpha]), "RGBA")
        # Stamp 36 dense overlapping rotated leaf clusters in natural rounded banyan silhouette
        for i in range(36):
            ang_p = float(rng_t.uniform(0.0, 2.0 * math.pi))
            rad = float(np.sqrt(rng_t.random())) * 138.0
            cx = 256.0 + math.cos(ang_p) * rad * 1.22
            cy = 186.0 + math.sin(ang_p) * rad * 0.86
            sc = float(rng_t.uniform(0.42, 0.62))
            sz = int(256 * sc)
            rot = float(rng_t.uniform(0.0, 360.0))
            # Darken lower/inner leaves slightly for rich 3D volume shading
            shade = float(np.clip(0.72 + (280.0 - cy) / 380.0, 0.62, 1.12))
            l_arr = np.asarray(leaf_rgba, dtype=np.float32).copy()
            l_arr[:, :, :3] = np.clip(l_arr[:, :, :3] * shade, 0, 255)
            cl = Image.fromarray(l_arr.astype(np.uint8), "RGBA").resize((sz, sz), Image.Resampling.BILINEAR).rotate(rot, expand=True)
            canvas.alpha_composite(cl, (int(cx - cl.width / 2), int(cy - cl.height / 2)))
        canvas.save(tree_p)
    else:
        # Fallback simple foliage silhouette
        canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
        cd = ImageDraw.Draw(canvas)
        cd.rectangle((236, 310, 276, 511), fill=(78, 60, 44, 255))
        cd.ellipse((90, 40, 422, 340), fill=(46, 98, 42, 255))
        canvas.save(tree_p)

    return {
        "hk_steel.dds": steel_p,
        "hk_lamp_head.dds": lamp_p,
        "hk_gantry_sign.dds": sign_p,
        "hk_tree_cutout.png": tree_p,
    }


def _add_prism(pos_list, face_list, voff, c, half_x, half_z, y0, y1, lx, fz):
    dx = lx * half_x
    dz = fz * half_z
    b0 = c - dx - dz + np.array([0.0, y0, 0.0])
    b1 = c + dx - dz + np.array([0.0, y0, 0.0])
    b2 = c + dx + dz + np.array([0.0, y0, 0.0])
    b3 = c - dx + dz + np.array([0.0, y0, 0.0])
    t0 = b0 + np.array([0.0, y1 - y0, 0.0])
    t1 = b1 + np.array([0.0, y1 - y0, 0.0])
    t2 = b2 + np.array([0.0, y1 - y0, 0.0])
    t3 = b3 + np.array([0.0, y1 - y0, 0.0])
    faces_q = [(b0, b1, t1, t0), (b1, b2, t2, t1), (b2, b3, t3, t2), (b3, b0, t0, t3), (t0, t1, t2, t3)]
    mid_c = np.array([c[0], 0.5 * (y0 + y1), c[2]])
    cur = voff
    for q0, q1, q2, q3 in faces_q:
        qc = 0.25 * (q0 + q1 + q2 + q3)
        out = qc - mid_c
        fn = np.cross(q1 - q0, q2 - q0)
        if np.dot(fn, out) < 0:
            q0, q1, q2, q3 = q0, q3, q2, q1
            fn = -fn
        nrm = fn / max(float(np.linalg.norm(fn)), 1e-8)
        verts = np.array([
            [*q0, *nrm, 0.0, 0.0],
            [*q1, *nrm, 1.0, 0.0],
            [*q2, *nrm, 1.0, 1.0],
            [*q3, *nrm, 0.0, 1.0],
        ], dtype="<f4")
        pos_list.append(verts)
        face_list.append(np.array([[cur, cur + 1, cur + 2], [cur, cur + 2, cur + 3]], dtype=np.int32))
        cur += 4
    return cur


class _FurnBatch:
    def __init__(self, prefix, mat, lodout):
        self.prefix = prefix
        self.mat = mat
        self.lodout = lodout
        self.chunks = []
        self._v, self._f = [], []
        self._vc = self._fc = 0

    def add_prism(self, c, hx, hz, y0, y1, lx, fz):
        if self._vc + 20 > 58000 or self._fc + 10 > 19000:
            self.flush()
        self._vc = _add_prism(self._v, self._f, self._vc, c, hx, hz, y0, y1, lx, fz)
        self._fc += 10

    def add_quad(self, p0, p1, p2, p3, u0=0.0, v0=0.0, u1=1.0, v1=1.0, both_sides=False):
        need_v = 8 if both_sides else 4
        need_f = 4 if both_sides else 2
        if self._vc + need_v > 58000 or self._fc + need_f > 19000:
            self.flush()
        fn = np.cross(p1 - p0, p2 - p0)
        ln = float(np.linalg.norm(fn))
        if ln < 1e-6:
            return
        nrm = fn / ln
        cur = self._vc
        # v0=top (y high -> p3,p2), v1=bottom (y low -> p0,p1)
        self._v.append(np.array([
            [*p0, *nrm, u0, v1],
            [*p1, *nrm, u1, v1],
            [*p2, *nrm, u1, v0],
            [*p3, *nrm, u0, v0],
        ], dtype="<f4"))
        self._f.append(np.array([[cur, cur + 1, cur + 2], [cur, cur + 2, cur + 3]], dtype=np.int32))
        self._vc += 4
        self._fc += 2
        if both_sides:
            cur = self._vc
            self._v.append(np.array([
                [*p0, *(-nrm), u0, v1],
                [*p3, *(-nrm), u0, v0],
                [*p2, *(-nrm), u1, v0],
                [*p1, *(-nrm), u1, v1],
            ], dtype="<f4"))
            self._f.append(np.array([[cur, cur + 1, cur + 2], [cur, cur + 2, cur + 3]], dtype=np.int32))
            self._vc += 4
            self._fc += 2

    def flush(self):
        if not self._v:
            return
        v = np.concatenate(self._v, axis=0).astype("<f4")
        f = np.concatenate(self._f, axis=0).astype(np.int32)
        self.chunks.append((f"{self.prefix}_{len(self.chunks)}", v, f, self.mat, False, True, self.lodout))
        self._v, self._f = [], []
        self._vc = self._fc = 0

    def finalize(self):
        self.flush()
        return self.chunks


def build_street_furniture(node_pieces, is_p1_flags, roads, node_y, origin, terrain, output, *, skip_lamp_boxes=None):
    """Export additive furniture_e{x}_n{y}.kn5 chunks (lampposts, gantries, trees)."""
    skip_lamp_boxes = skip_lamp_boxes or []
    road_clr_polys = []
    for idx, cls, pts, _ in node_pieces:
        if len(pts) < 2:
            continue
        hw = max(2.2, min(12.5, float(roads[idx]["width_m"]) * 0.5)) + 2.2
        road_clr_polys.append(LineString(pts).buffer(hw, cap_style=2, join_style=2))
    tree_clr = STRtree(road_clr_polys)

    rng = np.random.default_rng(77)
    chunks = {}

    def get_chunk(e, n):
        cx = int(math.floor(e / CHUNK_M) * CHUNK_M // 1000)
        cy = int(math.floor(n / CHUNK_M) * CHUNK_M // 1000)
        key = (cx, cy)
        if key not in chunks:
            chunks[key] = {
                "pole": _FurnBatch(f"POLE_{cx}_{cy}", "STEEL", 950.0),
                "lamp": _FurnBatch(f"LAMP_HEAD_{cx}_{cy}", "LAMP_HEAD", 1400.0),
                "gantry_steel": _FurnBatch(f"GANTRY_ST_{cx}_{cy}", "STEEL", 1600.0),
                "gantry_sign": _FurnBatch(f"GANTRY_SG_{cx}_{cy}", "GANTRY_SIGN", 1600.0),
                "tree": _FurnBatch(f"TREE_{cx}_{cy}", "TREE_AT", 1200.0),
            }
        return chunks[key]

    n_lamps = n_gantries = n_trees = 0
    gantry_accum = 0.0

    for (idx, cls, pts, refs), is_p1 in zip(node_pieces, is_p1_flags):
        if cls == "tunnel" or len(pts) < 2:
            continue
        r = roads[idx]
        w_m = float(r["width_m"])
        half_w = max(1.8, min(12.0, w_m * 0.5)) + 0.5
        pts_xyz = np.column_stack([pts, [node_y[nr] for nr in refs]])
        seg_l = np.linalg.norm(np.diff(pts_xyz[:, :2], axis=0), axis=1)
        s = np.r_[0.0, np.cumsum(seg_l)]
        total = float(s[-1])
        if total < 24.0:
            continue

        # 1. Highway curved-arm lampposts (all Route 1-10 expressways & bridges)
        if is_p1 and total >= 35.0:
            stations = np.arange(16.0, total - 10.0, LAMP_SPACING_M)
            for k, st in enumerate(stations):
                p = np.array([np.interp(st, s, pts_xyz[:, c]) for c in range(3)])
                p0 = np.array([np.interp(max(0.0, st - 1.5), s, pts_xyz[:, c]) for c in range(2)])
                p1 = np.array([np.interp(min(total, st + 1.5), s, pts_xyz[:, c]) for c in range(2)])
                tan = p1 - p0
                tn = float(np.linalg.norm(tan))
                if tn < 1e-4:
                    continue
                tan /= tn
                fwd_ac = np.array([tan[0], 0.0, -tan[1]])
                left_ac = np.array([fwd_ac[2], 0.0, -fwd_ac[0]])
                side = 1.0 if (k % 2 == 0) else -1.0
                base_e = p[0] - side * tan[1] * (half_w + 0.45)
                base_n = p[1] + side * tan[0] * (half_w + 0.45)
                if any(x0 <= base_e <= x1 and y0 <= base_n <= y1 for x0, y0, x1, y1 in skip_lamp_boxes):
                    continue
                cb = get_chunk(base_e, base_n)
                c_ac = np.array([base_e - origin[0], 0.0, origin[1] - base_n])
                y_bot = float(p[2]) - 0.15
                y_top = float(p[2]) + 9.2
                # Mast
                cb["pole"].add_prism(c_ac, 0.11, 0.11, y_bot, y_top, left_ac, fwd_ac)
                # Bracket arm pointing inward toward road
                arm_c = c_ac - side * left_ac * 1.15
                cb["pole"].add_prism(arm_c, 1.25, 0.08, y_top - 0.18, y_top + 0.04, left_ac, fwd_ac)
                # Luminaire head quad facing downward (-Y)
                head_c = c_ac - side * left_ac * 2.2 + np.array([0.0, y_top - 0.20, 0.0])
                hw_l, hw_f = left_ac * 0.42, fwd_ac * 0.26
                cb["lamp"].add_quad(
                    head_c - hw_l - hw_f, head_c + hw_l - hw_f,
                    head_c + hw_l + hw_f, head_c - hw_l + hw_f,
                    both_sides=False,
                )
                n_lamps += 1

        # 2. Overhead green HK expressway gantry signs (~every 950 m of wide Phase 1 road)
        if is_p1 and w_m >= 9.5 and total >= 120.0:
            gantry_accum += total
            if gantry_accum >= GANTRY_SPACING_M:
                gantry_accum = 0.0
                st = total * 0.5
                p = np.array([np.interp(st, s, pts_xyz[:, c]) for c in range(3)])
                p0 = np.array([np.interp(max(0.0, st - 4.0), s, pts_xyz[:, c]) for c in range(2)])
                p1 = np.array([np.interp(min(total, st + 4.0), s, pts_xyz[:, c]) for c in range(2)])
                tan = p1 - p0
                tn = float(np.linalg.norm(tan))
                if tn > 1e-4:
                    tan /= tn
                    fwd_ac = np.array([tan[0], 0.0, -tan[1]])
                    left_ac = np.array([fwd_ac[2], 0.0, -fwd_ac[0]])
                    c_ac = np.array([p[0] - origin[0], 0.0, origin[1] - p[1]])
                    cb = get_chunk(p[0], p[1])
                    y_base = float(p[2]) - 0.25
                    y_beam = float(p[2]) + 6.8
                    leg_off = half_w + 0.85
                    # Two steel vertical legs + overhead truss beam
                    cb["gantry_steel"].add_prism(c_ac + left_ac * leg_off, 0.28, 0.28, y_base, y_beam + 1.8, left_ac, fwd_ac)
                    cb["gantry_steel"].add_prism(c_ac - left_ac * leg_off, 0.28, 0.28, y_base, y_beam + 1.8, left_ac, fwd_ac)
                    cb["gantry_steel"].add_prism(c_ac, leg_off + 0.3, 0.22, y_beam, y_beam + 0.45, left_ac, fwd_ac)
                    # Bilingual green signboard (explicit front & back faces, both readable left-to-right)
                    sg_hw = min(half_w - 0.3, 5.2)
                    sb_y0, sb_y1 = y_beam - 0.15, y_beam + 2.35
                    s_off = fwd_ac * 0.28
                    # Front face (facing traffic driving +fwd_ac; +left_ac is screen-left)
                    cb["gantry_sign"].add_quad(
                        c_ac + left_ac * sg_hw - s_off + np.array([0.0, sb_y0, 0.0]),
                        c_ac - left_ac * sg_hw - s_off + np.array([0.0, sb_y0, 0.0]),
                        c_ac - left_ac * sg_hw - s_off + np.array([0.0, sb_y1, 0.0]),
                        c_ac + left_ac * sg_hw - s_off + np.array([0.0, sb_y1, 0.0]),
                        both_sides=False,
                    )
                    # Back face (facing traffic driving -fwd_ac; -left_ac is screen-left)
                    cb["gantry_sign"].add_quad(
                        c_ac - left_ac * sg_hw + s_off + np.array([0.0, sb_y0, 0.0]),
                        c_ac + left_ac * sg_hw + s_off + np.array([0.0, sb_y0, 0.0]),
                        c_ac + left_ac * sg_hw + s_off + np.array([0.0, sb_y1, 0.0]),
                        c_ac - left_ac * sg_hw + s_off + np.array([0.0, sb_y1, 0.0]),
                        both_sides=False,
                    )
                    n_gantries += 1

        # 3. Lush subtropical Poly Haven roadside trees (at-grade expressways & scenic main roads)
        if cls == "at_grade" and total >= 38.0:
            step = TREE_SPACING_MIN_M if is_p1 else TREE_SPACING_MAX_M
            stations = np.arange(14.0, total - 8.0, step)
            for st in stations:
                p = np.array([np.interp(st, s, pts_xyz[:, c]) for c in range(2)])
                p0 = np.array([np.interp(max(0.0, st - 2.0), s, pts_xyz[:, c]) for c in range(2)])
                p1 = np.array([np.interp(min(total, st + 2.0), s, pts_xyz[:, c]) for c in range(2)])
                tan = p1 - p0
                tn = float(np.linalg.norm(tan))
                if tn < 1e-4:
                    continue
                tan /= tn
                for side in (-1.0, 1.0):
                    if rng.random() > (0.62 if is_p1 else 0.42):
                        continue
                    lat = half_w + float(rng.uniform(4.8, 13.0))
                    te = p[0] - side * tan[1] * lat
                    tn_y = p[1] + side * tan[0] * lat
                    ty = float(terrain.height(np.array([te, tn_y]))[0])
                    if not math.isfinite(ty) or ty <= 1.2:
                        continue
                    from shapely.geometry import Point
                    if len(tree_clr.query(Point(te, tn_y), predicate="intersects")) > 0:
                        continue
                    cb = get_chunk(te, tn_y)
                    tree_h = float(rng.uniform(7.5, 14.5))
                    tree_hw = tree_h * 0.46
                    tc = np.array([te - origin[0], ty - 0.55, origin[1] - tn_y])
                    yaw0 = float(rng.uniform(0.0, math.pi))
                    for ang_off in (0.0, math.pi / 3.0, 2.0 * math.pi / 3.0):
                        ang = yaw0 + ang_off
                        ax = np.array([math.cos(ang), 0.0, math.sin(ang)]) * tree_hw
                        top = np.array([0.0, tree_h, 0.0])
                        cb["tree"].add_quad(
                            tc - ax, tc + ax, tc + ax + top, tc - ax + top,
                            both_sides=True,
                        )
                    n_trees += 1

    materials = [
        ("STEEL", "hk_steel.dds"),
        ("LAMP_HEAD", "hk_lamp_head.dds"),
        ("GANTRY_SIGN", "hk_gantry_sign.dds"),
        ("TREE_AT", "hk_tree_cutout.png"),
    ]
    mat_settings = {
        "STEEL": {"ambient": 0.45, "diffuse": 0.65, "specular": 0.25, "specular_exp": 32},
        "LAMP_HEAD": {"ambient": 0.9, "diffuse": 0.9, "specular": 0.0, "emissive": (1.8, 1.6, 1.3)},
        "GANTRY_SIGN": {"ambient": 0.55, "diffuse": 0.78, "specular": 0.12, "specular_exp": 24},
        "TREE_AT": {"shader": "ksPerPixelAT", "alpha_ref": 0.45, "ambient": 0.52, "diffuse": 0.72, "specular": 0.02},
    }
    files = []
    total_tris = 0
    with TemporaryDirectory(prefix="hk_furn_tex_") as tmp:
        tex_map = make_furniture_textures(Path(tmp))
        textures = [(nm, tex_map[nm]) for nm in (
            "hk_steel.dds", "hk_lamp_head.dds", "hk_gantry_sign.dds", "hk_tree_cutout.png",
        )]
        for (cx, cy) in sorted(chunks.keys()):
            cb = chunks[(cx, cy)]
            meshes = []
            for key in ("pole", "lamp", "gantry_steel", "gantry_sign", "tree"):
                meshes.extend(cb[key].finalize())
            if not meshes:
                continue
            kn5_path = output / f"furniture_e{cx}_n{cy}.kn5"
            res = export_arrays(kn5_path, meshes, materials, textures, [],
                                material_settings=mat_settings, root_name=f"FURN_E{cx}_N{cy}")
            total_tris += res["triangles"]
            files.append(kn5_path.name)

    return files, {
        "lampposts": n_lamps,
        "gantries": n_gantries,
        "trees": n_trees,
        "kn5s": len(files),
        "triangles": total_tris,
    }
