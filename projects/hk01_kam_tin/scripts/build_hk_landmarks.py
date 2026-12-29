"""Build iconic Hong Kong harbour bridge pylons & suspension/stay cables.

Coordinates sourced directly from gis/hong_kong_master/regions/*/roads_grid.json:
  - Tsing Ma Bridge (青馬大橋):     206 m H-towers + catenary suspension cables + suspenders
  - Stonecutters Bridge (昂船洲大橋): 298 m tapered mono-pylons + fan stay cables
  - Ting Kau Bridge (汀九橋):        3 single-leg pylons (170/194/158 m) + splayed fan stays
  - Kap Shui Mun Bridge (汲水門大橋): 150 m twin A/H-frame pylons + fan stay cables
"""
from __future__ import annotations

import math
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image

from kn5_test_writer import export_arrays
from prepare_route_scenery import dds_mips


def _tube_quads(verts, faces, voff, a, b, radius, sides=4):
    """Build a lightweight square/octagonal structural cable or column between 3D points a & b."""
    d = b - a
    length = float(np.linalg.norm(d))
    if length < 0.2:
        return voff
    axis = d / length
    ref = np.array([0.0, 1.0, 0.0]) if abs(axis[1]) < 0.9 else np.array([1.0, 0.0, 0.0])
    u = np.cross(axis, ref)
    u /= max(float(np.linalg.norm(u)), 1e-8)
    v = np.cross(axis, u)
    angles = np.linspace(0.0, 2.0 * math.pi, sides, endpoint=False)
    ring_a = [a + radius * (math.cos(t) * u + math.sin(t) * v) for t in angles]
    ring_b = [b + radius * (math.cos(t) * u + math.sin(t) * v) for t in angles]
    cur = voff
    for i in range(sides):
        j = (i + 1) % sides
        p0, p1, p2, p3 = ring_a[i], ring_a[j], ring_b[j], ring_b[i]
        out_dir = 0.5 * (p0 + p1) - a
        nrm = out_dir / max(float(np.linalg.norm(out_dir)), 1e-8)
        fn = np.cross(p1 - p0, p2 - p0)
        f = np.array([[cur, cur + 1, cur + 2], [cur, cur + 2, cur + 3]], dtype=np.int32)
        if np.dot(fn, out_dir) < 0:
            f = f[:, [0, 2, 1]]
        verts.append(np.array([
            [*p0, *nrm, 0.0, 0.0],
            [*p1, *nrm, 1.0, 0.0],
            [*p2, *nrm, 1.0, length / 10.0],
            [*p3, *nrm, 0.0, length / 10.0],
        ], dtype="<f4"))
        faces.append(f)
        cur += 4
    return cur


def _to_ac(e, n, y, origin):
    return np.array([e - origin[0], y, origin[1] - n], dtype=float)


def _add_h_tower(v, f, voff, centre_en, left_en, tower_h, half_span, leg_r=3.2, origin=(0, 0)):
    """Build an iconic Hong Kong H-frame suspension/cable-stayed bridge tower."""
    cx, cy = centre_en
    p_l = cx + left_en[0] * half_span, cy + left_en[1] * half_span
    p_r = cx - left_en[0] * half_span, cy - left_en[1] * half_span
    # Two vertical concrete legs from sea bed (-6 m) to tower_h
    voff = _tube_quads(v, f, voff, _to_ac(*p_l, -6.0, origin), _to_ac(*p_l, tower_h, origin), leg_r, sides=4)
    voff = _tube_quads(v, f, voff, _to_ac(*p_r, -6.0, origin), _to_ac(*p_r, tower_h, origin), leg_r, sides=4)
    # 3 horizontal cross-beams (below deck, mid, top portal)
    for frac in (0.28, 0.62, 0.94):
        yb = tower_h * frac
        voff = _tube_quads(v, f, voff, _to_ac(*p_l, yb, origin), _to_ac(*p_r, yb, origin), leg_r * 0.72, sides=4)
    return voff


def _build_tsing_ma(vt, ft, voff_t, vc, fc, voff_c, origin):
    # Surveyed span endpoints from roads_grid.json (E 824521,N 823226 -> E 826266,N 823743)
    p0 = np.array([824521.0, 823226.0])
    p1 = np.array([826266.0, 823743.0])
    d = p1 - p0
    L = float(np.linalg.norm(d))
    fwd = d / L
    left = np.array([-fwd[1], fwd[0]])
    # Twin 206 m towers spaced ~1,377 m across Ma Wan Channel
    t0 = p0 + fwd * ((L - 1377.0) * 0.5)
    t1 = t0 + fwd * 1377.0
    tower_h = 206.0
    deck_y = 62.0
    half_w = 20.5
    voff_t = _add_h_tower(vt, ft, voff_t, t0, left, tower_h, half_w, leg_r=3.6, origin=origin)
    voff_t = _add_h_tower(vt, ft, voff_t, t1, left, tower_h, half_w, leg_r=3.6, origin=origin)
    # Parabolic main suspension cables + vertical suspenders on both sides
    for side in (-1.0, 1.0):
        off = left * (side * half_w)
        # Main span (24 segments)
        ts = np.linspace(0.0, 1.0, 25)
        pts_main = []
        for u in ts:
            en = t0 + fwd * (1377.0 * u) + off
            sag = 4.0 * u * (1.0 - u)
            y = tower_h - sag * (tower_h - deck_y - 10.0)
            pts_main.append(_to_ac(en[0], en[1], y, origin))
        for k in range(len(pts_main) - 1):
            voff_c = _tube_quads(vc, fc, voff_c, pts_main[k], pts_main[k + 1], 0.95, sides=4)
            if k > 0:
                bot = np.array([pts_main[k][0], deck_y, pts_main[k][2]])
                voff_c = _tube_quads(vc, fc, voff_c, bot, pts_main[k], 0.25, sides=4)
        # Back spans anchoring to Tsing Yi & Ma Wan abutments
        for anc, tw in ((p0 + off, t0 + off), (p1 + off, t1 + off)):
            voff_c = _tube_quads(vc, fc, voff_c, _to_ac(*anc, deck_y - 8.0, origin),
                                 _to_ac(*tw, tower_h, origin), 0.9, sides=4)
    return voff_t, voff_c


def _build_cable_stayed_mono(vt, ft, voff_t, vc, fc, voff_c, p0, p1, tower_h, deck_y, half_w, origin):
    d = p1 - p0
    L = float(np.linalg.norm(d))
    fwd = d / L
    left = np.array([-fwd[1], fwd[0]])
    t0 = p0 + fwd * (L * 0.14)
    t1 = p0 + fwd * (L * 0.86)
    span = float(np.linalg.norm(t1 - t0))
    for tw in (t0, t1):
        # Tapered concrete-and-steel mono-pylon (lower concrete + slender upper steel mast)
        voff_t = _tube_quads(vt, ft, voff_t, _to_ac(*tw, -6.0, origin), _to_ac(*tw, tower_h * 0.62, origin), 4.2, sides=6)
        voff_t = _tube_quads(vt, ft, voff_t, _to_ac(*tw, tower_h * 0.62, origin), _to_ac(*tw, tower_h, origin), 2.8, sides=6)
        for k in range(1, 13):
            frac = k / 13.0
            anc_y = tower_h * (0.58 + 0.39 * frac)
            top = _to_ac(*tw, anc_y, origin)
            dist = span * 0.48 * frac
            for side in (-1.0, 1.0):
                for sgn_f in (-1.0, 1.0):
                    if (tw is t0 and sgn_f < 0 and dist > L * 0.14) or (tw is t1 and sgn_f > 0 and dist > L * 0.14):
                        continue
                    de = tw + fwd * (sgn_f * dist) + left * (side * half_w)
                    voff_c = _tube_quads(vc, fc, voff_c, _to_ac(de[0], de[1], deck_y, origin), top, 0.24, sides=4)
    return voff_t, voff_c


def _build_ting_kau(vt, ft, voff_t, vc, fc, voff_c, origin):
    # Surveyed span along E 826479,N 824544 -> E 826117,N 825272
    p0 = np.array([826479.0, 824544.0])
    p1 = np.array([826117.0, 825272.0])
    d = p1 - p0
    L = float(np.linalg.norm(d))
    fwd = d / L
    left = np.array([-fwd[1], fwd[0]])
    deck_y = 58.0
    half_w = 18.0
    for frac, th in ((0.18, 170.0), (0.50, 194.0), (0.82, 158.0)):
        tw = p0 + fwd * (L * frac)
        voff_t = _tube_quads(vt, ft, voff_t, _to_ac(*tw, -6.0, origin), _to_ac(*tw, th, origin), 3.0, sides=4)
        # Signature stabilizing horizontal cross-arms near mid-upper height
        voff_t = _tube_quads(vt, ft, voff_t, _to_ac(*(tw - left * 14.0), th * 0.72, origin),
                             _to_ac(*(tw + left * 14.0), th * 0.72, origin), 1.0, sides=4)
        for k in range(1, 9):
            f_c = k / 9.0
            top = _to_ac(*tw, th * (0.62 + 0.35 * f_c), origin)
            dist = 240.0 * f_c
            for side in (-1.0, 1.0):
                for sgn_f in (-1.0, 1.0):
                    de = tw + fwd * (sgn_f * dist) + left * (side * half_w)
                    voff_c = _tube_quads(vc, fc, voff_c, _to_ac(de[0], de[1], deck_y, origin), top, 0.22, sides=4)
    return voff_t, voff_c


def _build_kap_shui_mun(vt, ft, voff_t, vc, fc, voff_c, origin):
    p0 = np.array([823451.0, 822583.0])
    p1 = np.array([824069.0, 823015.0])
    d = p1 - p0
    L = float(np.linalg.norm(d))
    fwd = d / L
    left = np.array([-fwd[1], fwd[0]])
    t0 = p0 + fwd * (L * 0.22)
    t1 = p0 + fwd * (L * 0.78)
    tower_h = 150.0
    deck_y = 48.0
    half_w = 17.0
    for tw in (t0, t1):
        voff_t = _add_h_tower(vt, ft, voff_t, tw, left, tower_h, half_w, leg_r=2.8, origin=origin)
        for k in range(1, 9):
            f_c = k / 9.0
            anc_y = tower_h * (0.58 + 0.37 * f_c)
            dist = 200.0 * f_c
            for side in (-1.0, 1.0):
                top = _to_ac(*(tw + left * (side * half_w)), anc_y, origin)
                for sgn_f in (-1.0, 1.0):
                    de = tw + fwd * (sgn_f * dist) + left * (side * half_w)
                    voff_c = _tube_quads(vc, fc, voff_c, _to_ac(de[0], de[1], deck_y, origin), top, 0.22, sides=4)
    return voff_t, voff_c


def build_bridge_landmarks(origin, output):
    """Export iconic HK suspension/cable-stayed bridge towers & cables as one tiny KN5."""
    vt, ft, vc, fc = [], [], [], []
    voff_t = voff_c = 0
    voff_t, voff_c = _build_tsing_ma(vt, ft, voff_t, vc, fc, voff_c, origin)
    voff_t, voff_c = _build_cable_stayed_mono(
        vt, ft, voff_t, vc, fc, voff_c,
        np.array([830774.0, 820303.0]), np.array([829813.0, 821102.0]),
        298.0, 72.0, 26.0, origin,
    )
    voff_t, voff_c = _build_ting_kau(vt, ft, voff_t, vc, fc, voff_c, origin)
    voff_t, voff_c = _build_kap_shui_mun(vt, ft, voff_t, vc, fc, voff_c, origin)

    meshes = [
        ("LANDMARK_TOWERS", np.concatenate(vt, axis=0), np.concatenate(ft, axis=0), "BRIDGE_TOWER", False, True, 20000.0),
        ("LANDMARK_CABLES", np.concatenate(vc, axis=0), np.concatenate(fc, axis=0), "BRIDGE_CABLE", False, True, 16000.0),
    ]
    materials = [
        ("BRIDGE_TOWER", "hk_tower_conc.dds"),
        ("BRIDGE_CABLE", "hk_cable_steel.dds"),
    ]
    mat_settings = {
        "BRIDGE_TOWER": {"ambient": 0.50, "diffuse": 0.78, "specular": 0.08},
        "BRIDGE_CABLE": {"ambient": 0.48, "diffuse": 0.72, "specular": 0.35, "specular_exp": 48},
    }
    kn5_path = output / "landmarks_bridges.kn5"
    with TemporaryDirectory(prefix="hk_lm_tex_") as tmp:
        rng = np.random.default_rng(55)
        t_img = Image.fromarray(np.repeat(np.clip(204 + rng.normal(0, 6, (128, 128, 1)), 175, 228).astype(np.uint8), 3, axis=2))
        c_img = Image.fromarray(np.repeat(np.clip(158 + rng.normal(0, 8, (128, 128, 1)), 120, 196).astype(np.uint8), 3, axis=2))
        tp, cp = Path(tmp) / "hk_tower_conc.dds", Path(tmp) / "hk_cable_steel.dds"
        dds_mips(t_img, tp)
        dds_mips(c_img, cp)
        res = export_arrays(kn5_path, meshes, materials,
                            [("hk_tower_conc.dds", tp), ("hk_cable_steel.dds", cp)],
                            [], material_settings=mat_settings, root_name="HK_BRIDGE_LANDMARKS")
    return kn5_path, res["triangles"]
