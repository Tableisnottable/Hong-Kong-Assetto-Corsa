"""Build a lightweight, playable 1:1 Hong Kong Strategic Routes 1-10 AC track.

Designed as Phase 1 of a 4-layer modular free-roam architecture:
  Phase 1 (this track): Routes 1-10 + connecting motorway/trunk links (~578 km),
                        shared textures (<20 MB VRAM), grade-separated bridges
                        with jersey barriers, enclosed lit tunnels, corridor terrain
                        skirt, sea plane, and 4K minimap.
  Phase 2 (additive):   primary/secondary main roads (separate KN5 layer).
  Phase 3 (additive):   shared-atlas corridor buildings & landmark bridges.
  Phase 4 (additive):   per-district small roads (tertiary/residential/service).

Installs to a separate track id (`hk_routes_1_to_10`) so `hk_full_hong_kong` stays intact.
"""
import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image, ImageDraw
from scipy.ndimage import binary_dilation
import shapely as geo
from shapely.geometry import LineString, MultiLineString

from build_hong_kong_tracks import MASTER, Terrain
from collect_build_data import ROOT, digest
from kn5_test_writer import export_arrays
from package_hong_kong_map import FINISH_LIBRARY, publish, verify_manifest, write_models_ini
from prepare_route_scenery import dds_mips
from research_quality_sources import save
from verify_track import scan, support


TRACK = "hk_routes_1_to_10"
OUTPUT = ROOT / "release_hk_routes/content/tracks" / TRACK
VALID_ROUTES = frozenset(str(i) for i in range(1, 11))
MAINROAD_HIGHWAYS = frozenset({
    "motorway", "trunk", "primary", "secondary",
    "motorway_link", "trunk_link", "primary_link", "secondary_link",
})
MAX_GRADE = 0.085  # ~8.5% max grade for bridge/tunnel ramps
MAX_GRADE_TERRAIN = 0.16  # allow steep HK hill roads (Route Twisk / Peak Rd) to hug 5 m DTM
CHUNK_M = 6000.0
MINIMAP_SIZE = 4096
SEA_Y = 0.0
BRIDGE_CLEAR_LAND_M = 8.0
BRIDGE_CLEAR_SEA_M = 12.0
TUNNEL_DEPTH_UNDER_SEA_M = -14.0
TUNNEL_HEIGHT_M = 5.8
BARRIER_HEIGHT_M = 1.0
BARRIER_THICK_M = 0.35
SOFFIT_THICK_M = 1.1
TERRAIN_STEP_M = 60.0
TERRAIN_CORRIDOR_M = 900.0
MAX_MESH_TRIS = 6500  # stay well under u16 index limit (65535 verts)
VERSION_P2 = "0.4.0-realworld-pass1"


def is_closed_permanent(row):
    t = row["tags"]
    if t.get("construction") or t.get("proposed"):
        return True
    if t.get("highway") in ("construction", "proposed", "footway", "cycleway", "path", "steps", "track"):
        return True
    return False


def is_route_1_10(row):
    ref = row["tags"].get("ref", "")
    if not ref:
        return False
    return any(tok.strip() in VALID_ROUTES for tok in ref.split(";"))


def road_class(row):
    t = row["tags"]
    if t.get("tunnel") and t["tunnel"] not in ("no", "building_passage"):
        return "tunnel"
    if t.get("bridge") and t["bridge"] not in ("no",):
        return "bridge"
    return "at_grade"


def _load_all_roads(master=MASTER):
    all_roads = []
    seen = set()
    for rp in sorted((master / "regions").glob("*/roads_grid.json")):
        for r in json.loads(rp.read_text(encoding="utf-8"))["roads"]:
            key = (r["osm_id"], r.get("part", 0), r.get("regional_part", 0))
            if key in seen or is_closed_permanent(r):
                continue
            seen.add(key)
            all_roads.append(r)
    return all_roads


def _select_phase1_indices(all_roads):
    base = {i for i, r in enumerate(all_roads) if is_route_1_10(r)}
    node_to_conn = defaultdict(list)
    allowed_conn = {"motorway", "trunk", "motorway_link", "trunk_link"}
    for i, r in enumerate(all_roads):
        if r["tags"].get("highway", "") in allowed_conn:
            for nr in (r["node_refs"][0], r["node_refs"][-1]):
                node_to_conn[nr].append(i)
    selected = set(base)
    frontier = {nr for i in base for nr in (all_roads[i]["node_refs"][0], all_roads[i]["node_refs"][-1])}
    for _ in range(3):
        next_frontier = set()
        for nr in frontier:
            for j in node_to_conn[nr]:
                if j in selected:
                    continue
                r = all_roads[j]
                hw = r["tags"].get("highway", "")
                if hw in ("motorway_link", "trunk_link") or (
                        hw in ("motorway", "trunk") and not r["tags"].get("ref")):
                    selected.add(j)
                    next_frontier.add(r["node_refs"][0])
                    next_frontier.add(r["node_refs"][-1])
        frontier = next_frontier
    return selected


def is_mainroad_candidate(row):
    return is_route_1_10(row) or row["tags"].get("highway", "") in MAINROAD_HIGHWAYS


def load_routes_network(master=MASTER, include_mainroads=False):
    """Collect Routes 1-10 plus connecting links (or full HK main-road network)."""
    roads, _ = load_combined_network(master, include_mainroads=include_mainroads)
    return roads


def load_combined_network(master=MASTER, include_mainroads=True):
    """Return (roads, is_phase1_flags) so Phase 1 and Phase 2 share one elevation solve."""
    all_roads = _load_all_roads(master)
    p1 = _select_phase1_indices(all_roads)
    if include_mainroads:
        chosen = sorted(i for i, r in enumerate(all_roads) if i in p1 or r["tags"].get("highway", "") in MAINROAD_HIGHWAYS)
    else:
        chosen = sorted(p1)
    return [all_roads[i] for i in chosen], [i in p1 for i in chosen]


def solve_elevations(roads, terrain):
    """Compute smooth, junction-consistent elevations across at-grade, bridge, and tunnel pieces."""
    # Map every OSM node_ref to its XY and incident road classes.
    node_xy = {}
    node_classes = defaultdict(set)
    adj = defaultdict(list)
    node_pieces = []

    for idx, r in enumerate(roads):
        pts = np.asarray(r["xy"], dtype=float)
        raw_refs = r["node_refs"]
        if len(pts) < 2 or len(pts) != len(raw_refs):
            continue
        # Regional boundary clip points have node_ref=None; key them by rounded XY
        # so adjacent 6x6 km tiles stitch seamlessly at the exact same elevation.
        refs = [
            (0, int(nr)) if nr is not None else (1, int(round(p[0] * 100)), int(round(p[1] * 100)))
            for p, nr in zip(pts, raw_refs)
        ]
        cls = road_class(r)
        node_pieces.append((idx, cls, pts, refs))
        for p, nr in zip(pts, refs):
            node_xy.setdefault(nr, p)
            node_classes[nr].add(cls)
        for k in range(len(pts) - 1):
            a, b = refs[k], refs[k + 1]
            if a == b:
                continue
            ds = float(np.linalg.norm(pts[k + 1] - pts[k]))
            if ds > 1e-4:
                adj[a].append((b, ds))
                adj[b].append((a, ds))

    nids = list(node_xy.keys())
    all_xy = np.asarray([node_xy[n] for n in nids], dtype=float)
    raw_ter = terrain.height(all_xy)
    raw_ter = np.where(np.isfinite(raw_ter), raw_ter, SEA_Y)
    ter_map = dict(zip(nids, raw_ter.tolist()))

    # Determine initial target elevations per node.
    y = {}
    pinned = set()  # at-grade / portal anchor nodes
    is_tunnel_interior = set()
    is_bridge_interior = set()
    for n in nids:
        classes = node_classes[n]
        t = ter_map[n]
        if "at_grade" in classes:
            # Keep coastal at-grade roads slightly above sea level.
            y[n] = max(t, 1.8)
            pinned.add(n)
        elif "bridge" in classes and "tunnel" in classes:
            # Direct bridge-to-tunnel transition (rare portal): keep above sea.
            y[n] = max(t, 2.5)
            pinned.add(n)
        elif "bridge" in classes:
            clear = BRIDGE_CLEAR_SEA_M if t <= 0.8 else (t + BRIDGE_CLEAR_LAND_M)
            y[n] = max(clear, BRIDGE_CLEAR_SEA_M if t <= 0.8 else t + BRIDGE_CLEAR_LAND_M)
            is_bridge_interior.add(n)
        else:
            # Tunnel interior node: initialized to portal interpolation below.
            y[n] = None
            is_tunnel_interior.add(n)

    # Multi-source BFS over tunnel interiors to linearly blend portal elevations.
    portal_nodes = [n for n in nids if n not in is_tunnel_interior]
    # Use harmonic relaxation for tunnel interiors so mountains & harbour tunnels interpolate smoothly.
    for n in is_tunnel_interior:
        t = ter_map[n]
        y[n] = TUNNEL_DEPTH_UNDER_SEA_M if t <= 1.0 else max(4.0, min(t - 18.0, 45.0))

    # Relax tunnel interiors directly to linear grade between portals (preserving under-sea depth).
    tunnel_list = list(is_tunnel_interior)
    for _ in range(180):
        max_chg = 0.0
        for n in tunnel_list:
            nbs = adj[n]
            if not nbs:
                continue
            wsum = sum(1.0 / ds for _, ds in nbs)
            target = sum(y[nb] / ds for nb, ds in nbs) / wsum
            if ter_map[n] <= 0.8:
                target = min(target, TUNNEL_DEPTH_UNDER_SEA_M)
            chg = abs(target - y[n])
            if chg > max_chg:
                max_chg = chg
            y[n] = target
        if max_chg < 0.01:
            break

    # Relax bridge interiors smoothly while staying above terrain / sea floor clearance.
    bridge_list = list(is_bridge_interior)
    for _ in range(120):
        max_chg = 0.0
        for n in bridge_list:
            nbs = adj[n]
            if not nbs:
                continue
            wsum = sum(1.0 / ds for _, ds in nbs)
            target = sum(y[nb] / ds for nb, ds in nbs) / wsum
            t = ter_map[n]
            floor_y = (BRIDGE_CLEAR_SEA_M if t <= 0.8 else t + 4.5)
            # Also cap excessive climbing over gentle hills.
            val = max(target, floor_y)
            chg = abs(val - y[n])
            if chg > max_chg:
                max_chg = chg
            y[n] = val
        if max_chg < 0.02:
            break

    # Edge-wise grade clamping: strict 8.5% on bridge/tunnel ramps, 16% ceiling on steep mountain roads.
    edges = []
    seen_e = set()
    grade_sensitive = is_bridge_interior | is_tunnel_interior
    for a, nbs in adj.items():
        for b, ds in nbs:
            e = (a, b) if a < b else (b, a)
            if e not in seen_e:
                seen_e.add(e)
                cap = MAX_GRADE if (a in grade_sensitive or b in grade_sensitive) else MAX_GRADE_TERRAIN
                edges.append((a, b, ds, cap))
    for _ in range(10):
        changed = 0
        for a, b, ds, cap in edges:
            max_dy = ds * cap
            diff = y[b] - y[a]
            if abs(diff) > max_dy:
                adj_step = 0.5 * (abs(diff) - max_dy)
                sgn = 1.0 if diff > 0 else -1.0
                y[a] += sgn * adj_step
                y[b] -= sgn * adj_step
                changed += 1
        if changed == 0:
            break

    # Re-enforce minimum harbour clearance for bridges and underwater depth for subsea tunnels.
    for n in bridge_list:
        t = ter_map[n]
        if t <= 0.8:
            y[n] = max(y[n], BRIDGE_CLEAR_SEA_M - 4.0)
    for n in tunnel_list:
        t = ter_map[n]
        if t <= 0.8:
            y[n] = min(y[n], TUNNEL_DEPTH_UNDER_SEA_M)

    return node_pieces, y, ter_map, node_xy


def resample_polyline(pts_xyz, max_step=18.0):
    """Subdivide long straight segments so curves/grades and barriers stay crisp."""
    out = [pts_xyz[0]]
    for k in range(len(pts_xyz) - 1):
        a, b = pts_xyz[k], pts_xyz[k + 1]
        d = float(np.linalg.norm(b[:2] - a[:2]))
        if d > max_step:
            n = int(math.ceil(d / max_step))
            for s in range(1, n + 1):
                t = s / n
                out.append(a + (b - a) * t)
        else:
            out.append(b)
    return np.asarray(out, dtype=float)


def build_ribbon_geometry(pts_xyz, width_m, origin, *, cls, has_start_junc, has_end_junc):
    """Build road surface, optional bridge soffit/parapets, and tunnel walls/ceiling/lights."""
    # Convert EPSG:2326 (east, north, up) -> AC (x, y, z) = (e - oe, up, on - n)
    n = len(pts_xyz)
    if n < 2:
        return {}
    en = pts_xyz[:, :2]
    elev = pts_xyz[:, 2]
    seg = np.diff(en, axis=0)
    seg_len = np.linalg.norm(seg, axis=1)
    keep = np.r_[True, seg_len > 0.05]
    if keep.sum() < 2:
        return {}
    en = en[keep]
    elev = elev[keep]
    n = len(en)

    tangents = np.zeros_like(en)
    tangents[0] = en[1] - en[0]
    tangents[-1] = en[-1] - en[-2]
    if n > 2:
        tangents[1:-1] = en[2:] - en[:-2]
    tnorm = np.maximum(np.linalg.norm(tangents, axis=1), 1e-8)
    tangents /= tnorm[:, None]
    # Left-hand lateral vector in (E, N)
    left = np.stack([-tangents[:, 1], tangents[:, 0]], axis=1)

    s = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(en, axis=0), axis=1))]
    half_w = max(1.8, min(12.0, width_m * 0.5)) + 0.5  # include 0.5 m hard shoulder each side

    def to_ac(xy, yy):
        return np.stack([xy[:, 0] - origin[0], yy, origin[1] - xy[:, 1]], axis=1)

    def quad_strip(p_l, p_r, u_l, u_r, v_arr, target_normal):
        """Return (verts_Nx8, faces_Mx3) oriented so normals match target_normal."""
        m = len(p_l)
        idx = np.arange(m - 1)
        f_base = np.stack([
            np.stack([2 * idx, 2 * idx + 1, 2 * idx + 3], axis=1),
            np.stack([2 * idx, 2 * idx + 3, 2 * idx + 2], axis=1),
        ], axis=1).reshape(-1, 3)
        pos = np.empty((2 * m, 3), dtype=float)
        pos[0::2] = p_l
        pos[1::2] = p_r
        uv = np.empty((2 * m, 2), dtype=float)
        uv[0::2, 0] = u_l
        uv[1::2, 0] = u_r
        uv[0::2, 1] = v_arr
        uv[1::2, 1] = v_arr
        # Flip any quad whose cross-product faces opposite target_normal (prevents backface culling).
        tri = pos[f_base]
        fn = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
        tgt = np.asarray(target_normal, dtype=float)
        if tgt.ndim == 1:
            tgt = np.broadcast_to(tgt, (m - 1, 3))
        tgt_tri = np.repeat(tgt, 2, axis=0)
        flip = np.sum(fn * tgt_tri, axis=1) < 0.0
        faces = f_base.copy()
        faces[flip] = faces[flip][:, [0, 2, 1]]
        # Accumulate smooth outward normals after orientation correction.
        tri = pos[faces]
        fn = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
        normals = np.zeros_like(pos)
        np.add.at(normals, faces[:, 0], fn)
        np.add.at(normals, faces[:, 1], fn)
        np.add.at(normals, faces[:, 2], fn)
        nl = np.maximum(np.linalg.norm(normals, axis=1), 1e-8)
        normals /= nl[:, None]
        return np.hstack([pos, normals, uv]).astype("<f4"), faces.astype(np.int32)

    out = {}
    left_xy = en + left * half_w
    right_xy = en - left * half_w
    # Left vector in AC XZ coordinates: (e - oe, y, on - n) -> (-tN, 0, -tE)
    left_ac = np.stack([left[:, 0], np.zeros(n), -left[:, 1]], axis=1)
    seg_left = 0.5 * (left_ac[:-1] + left_ac[1:])
    up_vec = np.array([0.0, 1.0, 0.0])
    down_vec = np.array([0.0, -1.0, 0.0])
    road_l = to_ac(left_xy, elev)
    road_r = to_ac(right_xy, elev)
    out["road"] = quad_strip(road_l, road_r, 0.0, 1.0, s / 18.0, up_vec)

    if cls == "bridge":
        # Concrete deck soffit (underside visual slab + outward vertical deck edges)
        sof_l = to_ac(left_xy, elev - SOFFIT_THICK_M)
        sof_r = to_ac(right_xy, elev - SOFFIT_THICK_M)
        out["bridge_concrete"] = [
            quad_strip(sof_l, sof_r, 0.0, (2.0 * half_w) / 4.0, s / 4.0, down_vec),
            quad_strip(sof_l, road_l, 0.0, 0.3, s / 4.0, seg_left),
            quad_strip(road_r, sof_r, 0.0, 0.3, s / 4.0, -seg_left),
        ]
        # Side concrete Jersey barriers (only omit the very ends when branching into junctions)
        s0 = 1 if (has_start_junc and n > 3) else 0
        s1 = n - 1 if (has_end_junc and n > 3) else n
        if s1 - s0 >= 2:
            bar_w = []
            seg_left_sub = 0.5 * (left_ac[s0:s1 - 1] + left_ac[s0 + 1:s1])
            for side_sign, edge_xy in ((1.0, left_xy[s0:s1]), (-1.0, right_xy[s0:s1])):
                inner_xy = edge_xy
                outer_xy = edge_xy + side_sign * left[s0:s1] * BARRIER_THICK_M
                e_sub = elev[s0:s1]
                s_sub = s[s0:s1]
                bi_b = to_ac(inner_xy, e_sub - 0.15)
                bi_t = to_ac(inner_xy, e_sub + BARRIER_HEIGHT_M)
                bo_t = to_ac(outer_xy, e_sub + BARRIER_HEIGHT_M)
                bo_b = to_ac(outer_xy, e_sub - SOFFIT_THICK_M)
                # Inner face faces toward road centre; outer face faces away.
                in_dir = -side_sign * seg_left_sub
                bar_w.append(quad_strip(bi_b, bi_t, 0.0, 0.4, s_sub / 4.0, in_dir))
                bar_w.append(quad_strip(bi_t, bo_t, 0.0, 0.2, s_sub / 4.0, up_vec))
                bar_w.append(quad_strip(bo_t, bo_b, 0.0, 0.4, s_sub / 4.0, -in_dir))
            out["barrier_wall"] = bar_w

    elif cls == "tunnel":
        # Full enclosed concrete tunnel tube (inward-facing walls & ceiling) + ceiling light strip.
        w_l_b = to_ac(left_xy, elev - 0.2)
        w_l_t = to_ac(left_xy, elev + TUNNEL_HEIGHT_M)
        w_r_b = to_ac(right_xy, elev - 0.2)
        w_r_t = to_ac(right_xy, elev + TUNNEL_HEIGHT_M)
        out["tunnel_wall"] = [
            quad_strip(w_l_b, w_l_t, 0.0, TUNNEL_HEIGHT_M / 4.0, s / 4.0, -seg_left),
            quad_strip(w_r_t, w_r_b, 0.0, TUNNEL_HEIGHT_M / 4.0, s / 4.0, seg_left),
        ]
        out["tunnel_roof"] = [
            quad_strip(w_l_t, w_r_t, 0.0, (2.0 * half_w) / 4.0, s / 4.0, down_vec),
        ]
        # Emissive ceiling light strip (narrow central band just below ceiling, facing down)
        l_strip_l = to_ac(en + left * 0.35, elev + TUNNEL_HEIGHT_M - 0.08)
        l_strip_r = to_ac(en - left * 0.35, elev + TUNNEL_HEIGHT_M - 0.08)
        out["tunnel_lights"] = [
            quad_strip(l_strip_l, l_strip_r, 0.0, 1.0, s / 16.0, down_vec),
        ]
    return out


class MeshBatcher:
    """Packs multiple (verts, faces) strips into KN5-safe chunks (<60k verts each)."""

    def __init__(self, prefix, material, *, physical=True, visible=True, lodout=10000.0):
        self.prefix = prefix
        self.material = material
        self.physical = physical
        self.visible = visible
        self.lodout = lodout
        self.chunks = []
        self._verts = []
        self._faces = []
        self._vcount = 0
        self._fcount = 0

    def add(self, verts, faces):
        if len(verts) == 0 or len(faces) == 0:
            return
        # Drop degenerate zero-area triangles so AC/CSP bounding-sphere calc never warns.
        xyz = verts[faces, :3].astype(float)
        valid = np.linalg.norm(np.cross(xyz[:, 1] - xyz[:, 0], xyz[:, 2] - xyz[:, 0]), axis=1) > 1e-6
        faces = faces[valid]
        if len(faces) == 0:
            return
        if self._vcount + len(verts) > 60000 or self._fcount + len(faces) > 20000:
            self.flush()
        self._verts.append(verts)
        self._faces.append(faces + self._vcount)
        self._vcount += len(verts)
        self._fcount += len(faces)

    def flush(self):
        if not self._verts:
            return
        v = np.concatenate(self._verts, axis=0).astype("<f4")
        f = np.concatenate(self._faces, axis=0).astype(np.int32)
        name = f"{self.prefix}_{len(self.chunks)}"
        self.chunks.append((name, v, f, self.material, False, self.visible, self.lodout))
        self._verts, self._faces = [], []
        self._vcount = self._fcount = 0

    def finalize(self):
        self.flush()
        return self.chunks


def _box_mesh(centre_xyz, half_x, half_z, y_bot, y_top, dir_x_ac, dir_z_ac):
    """Build an outward-facing textured concrete box (4 vertical walls + underside skipped)."""
    cx, _, cz = centre_xyz
    dx = dir_x_ac * half_x
    dz = dir_z_ac * half_z
    c0 = np.array([cx - dx[0] - dz[0], y_bot, cz - dx[2] - dz[2]])
    c1 = np.array([cx + dx[0] - dz[0], y_bot, cz + dx[2] - dz[2]])
    c2 = np.array([cx + dx[0] + dz[0], y_bot, cz + dx[2] + dz[2]])
    c3 = np.array([cx - dx[0] + dz[0], y_bot, cz - dx[2] + dz[2]])
    corners = [(c0, c1), (c1, c2), (c2, c3), (c3, c0)]
    verts, faces = [], []
    h = max(0.2, y_top - y_bot)
    voff = 0
    for a, b in corners:
        p0 = a
        p1 = b
        p2 = np.array([b[0], y_top, b[2]])
        p3 = np.array([a[0], y_top, a[2]])
        w = max(0.2, float(np.linalg.norm(b - a)))
        mid = 0.5 * (p0 + p1)
        out_dir = np.array([mid[0] - cx, 0.0, mid[2] - cz])
        nrm = out_dir / max(float(np.linalg.norm(out_dir)), 1e-8)
        f = np.array([[voff, voff + 1, voff + 2], [voff, voff + 2, voff + 3]], dtype=np.int32)
        fn = np.cross(p1 - p0, p2 - p0)
        if np.dot(fn, out_dir) < 0:
            f = f[:, [0, 2, 1]]
        q = np.array([
            [*p0, *nrm, 0.0, h / 6.0],
            [*p1, *nrm, w / 4.0, h / 6.0],
            [*p2, *nrm, w / 4.0, 0.0],
            [*p3, *nrm, 0.0, 0.0],
        ], dtype="<f4")
        verts.append(q)
        faces.append(f)
        voff += 4
    return np.concatenate(verts, axis=0), np.concatenate(faces, axis=0)


def build_bridge_piers(pts_xyz, width_m, origin, terrain, spacing=48.0):
    """Spawn tapered concrete piers + cap beams under elevated viaducts over land or sea."""
    if len(pts_xyz) < 2:
        return []
    seg_len = np.linalg.norm(np.diff(pts_xyz[:, :2], axis=0), axis=1)
    s = np.r_[0.0, np.cumsum(seg_len)]
    total = float(s[-1])
    if total < 28.0:
        return []
    stations = np.arange(spacing * 0.5, total - 10.0, spacing)
    if not len(stations):
        stations = np.array([total * 0.5])
    out = []
    half_w = max(2.2, min(12.0, width_m * 0.5)) + 0.35
    col_hw = max(0.8, min(1.8, width_m * 0.18))
    for st in stations:
        p = np.array([np.interp(st, s, pts_xyz[:, c]) for c in range(3)])
        t_y = float(terrain.height(p[:2])[0])
        if not math.isfinite(t_y):
            t_y = SEA_Y
        support_y = max(t_y, SEA_Y)
        deck_bot = float(p[2]) - SOFFIT_THICK_M
        if deck_bot - support_y < 3.5:
            continue
        p0 = np.array([np.interp(max(0.0, st - 2.0), s, pts_xyz[:, c]) for c in range(2)])
        p1 = np.array([np.interp(min(total, st + 2.0), s, pts_xyz[:, c]) for c in range(2)])
        tan = p1 - p0
        tn = float(np.linalg.norm(tan))
        if tn < 1e-4:
            continue
        tan /= tn
        fwd_ac = np.array([tan[0], 0.0, -tan[1]])
        left_ac = np.array([fwd_ac[2], 0.0, -fwd_ac[0]])
        c_ac = np.array([p[0] - origin[0], 0.0, origin[1] - p[1]])
        pier_bot = min(t_y, SEA_Y) - 4.0
        cap_bot = deck_bot - 0.85
        # Column + full-width crosshead cap beam
        out.append(_box_mesh(c_ac, col_hw, 0.85, pier_bot, cap_bot + 0.05, left_ac, fwd_ac))
        out.append(_box_mesh(c_ac, half_w, 0.95, cap_bot, deck_bot + 0.12, left_ac, fwd_ac))
    return out


def _make_normal_map_from_rgb(img_rgb, strength=2.6):
    """Derive a tangent-space RGB normal map via central differences on luminance."""
    arr = np.asarray(img_rgb.convert("L"), dtype=np.float32) / 255.0
    dx = np.roll(arr, -1, axis=1) - np.roll(arr, 1, axis=1)
    dy = np.roll(arr, -1, axis=0) - np.roll(arr, 1, axis=0)
    nx = -dx * strength
    ny = dy * strength
    nz = np.ones_like(arr)
    inv = 1.0 / np.maximum(np.sqrt(nx * nx + ny * ny + nz * nz), 1e-6)
    rgb = np.stack([
        np.clip((nx * inv * 0.5 + 0.5) * 255.0, 0, 255),
        np.clip((ny * inv * 0.5 + 0.5) * 255.0, 0, 255),
        np.clip((nz * inv * 0.5 + 0.5) * 255.0, 0, 255),
    ], axis=2).astype(np.uint8)
    return Image.fromarray(rgb, "RGB")


def _paint_road_markings(base_arr, *, kind):
    """Overlay crisp Hong Kong lane markings, shoulders, kerbs & tire tracks on asphalt."""
    arr = base_arr.astype(np.float32).copy()
    h, w, _ = arr.shape
    xs = np.linspace(0.0, 1.0, w, dtype=np.float32)
    # Darken slightly to realistic weathered HK charcoal tarmac
    arr *= 0.78

    if kind == "express":
        # 3-lane expressway: shoulder lines + 2 dashed white lane dividers + tire wear
        lane_centres = (0.22, 0.50, 0.78)
        for lc in lane_centres:
            wear = np.exp(-((xs - (lc - 0.055)) / 0.032) ** 2) + np.exp(-((xs - (lc + 0.055)) / 0.032) ** 2)
            arr *= (1.0 - 0.14 * wear[None, :, None])
        # Subtle shoulder texture outside U=0.06..0.94
        sh = (xs < 0.06) | (xs > 0.94)
        arr[:, sh, :] *= 0.88
        # Solid white outer edge lines
        for edge in (0.075, 0.925):
            m = np.abs(xs - edge) < 0.0085
            arr[:, m, :] = (232, 232, 226)
        # Dashed white lane dividers (2 HK dashes per 18 m tile: 4 m paint, 5 m gap) + cat's-eye studs
        dash = ((np.arange(h) % (h // 2)) < int(h * 0.22))
        stud_y = np.zeros(h, dtype=bool)
        stud_y[h // 4:h // 4 + 5] = True
        stud_y[3 * h // 4:3 * h // 4 + 5] = True
        for div in (0.36, 0.64):
            m = np.abs(xs - div) < 0.0065
            arr[np.ix_(dash, m)] = (236, 236, 230)
            ms = np.abs(xs - div) < 0.0045
            arr[np.ix_(stud_y, ms)] = (255, 212, 108)
    elif kind == "ramp":
        # 2-lane link / slip / dual-carriageway ramp
        for lc in (0.29, 0.71):
            wear = np.exp(-((xs - (lc - 0.065)) / 0.035) ** 2) + np.exp(-((xs - (lc + 0.065)) / 0.035) ** 2)
            arr *= (1.0 - 0.13 * wear[None, :, None])
        for edge in (0.08, 0.92):
            m = np.abs(xs - edge) < 0.009
            arr[:, m, :] = (232, 232, 226)
        dash = ((np.arange(h) % (h // 2)) < int(h * 0.22))
        stud_y = np.zeros(h, dtype=bool)
        stud_y[h // 4:h // 4 + 5] = True
        stud_y[3 * h // 4:3 * h // 4 + 5] = True
        m = np.abs(xs - 0.50) < 0.007
        arr[np.ix_(dash, m)] = (236, 236, 230)
        ms = np.abs(xs - 0.50) < 0.0045
        arr[np.ix_(stud_y, ms)] = (255, 218, 128)
    else:
        # HK urban/mountain main road: red/white alternating kerb + double-yellow + white centre dash
        for lc in (0.29, 0.71):
            wear = np.exp(-((xs - (lc - 0.06)) / 0.038) ** 2) + np.exp(-((xs - (lc + 0.06)) / 0.038) ** 2)
            arr *= (1.0 - 0.12 * wear[None, :, None])
        kerb = (xs < 0.045) | (xs > 0.955)
        stripe = ((np.arange(h) // (h // 8)) % 2) == 0
        arr[np.ix_(stripe, kerb)] = (182, 178, 168)
        arr[np.ix_(~stripe, kerb)] = (128, 126, 120)
        # Subtle red/white kerb edge trim (HK road detail)
        trim = ((xs >= 0.038) & (xs < 0.047)) | ((xs > 0.953) & (xs <= 0.962))
        arr[np.ix_(stripe, trim)] = (196, 52, 46)
        arr[np.ix_(~stripe, trim)] = (224, 222, 216)
        for edge in (0.068, 0.085, 0.915, 0.932):
            m = np.abs(xs - edge) < 0.0052
            arr[:, m, :] = (234, 194, 52)
        dash = ((np.arange(h) % (h // 2)) < int(h * 0.24))
        m = np.abs(xs - 0.50) < 0.0075
        arr[np.ix_(dash, m)] = (234, 234, 228)

    return Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), "RGB")


def make_textures(tex_dir):
    """Build shared mipmapped PBR road, concrete, tunnel-light, ground & water textures."""
    tex_dir.mkdir(parents=True, exist_ok=True)
    files = {}
    asphalt_src = FINISH_LIBRARY / "asphalt_02/asphalt_02_diff_2k.jpg"
    with Image.open(asphalt_src) as im:
        asp_1024 = im.convert("RGB").resize((1024, 1024), Image.Resampling.LANCZOS)
        asp_arr = np.asarray(asp_1024)
        for nm, kind in (
            ("hk_road_express.dds", "express"),
            ("hk_road_ramp.dds", "ramp"),
            ("hk_road_main.dds", "main"),
        ):
            p = tex_dir / nm
            dds_mips(_paint_road_markings(asp_arr, kind=kind), p)
            files[nm] = p
        # Tangent-space normal map for ksPerPixelNM sunlight aggregate sparkle
        nm_img = _make_normal_map_from_rgb(asp_1024.resize((512, 512), Image.Resampling.LANCZOS), strength=3.0)
        p_nm = tex_dir / "hk_asphalt_nm.dds"
        dds_mips(nm_img, p_nm)
        files["hk_asphalt_nm.dds"] = p_nm
    # Fallback ground terrain (used only when --no-visuals is passed)
    ground_src = FINISH_LIBRARY / "aerial_grass_rock/aerial_grass_rock_diff_2k.jpg"
    with Image.open(ground_src) as im:
        arr = (np.asarray(im.convert("RGB").resize((1024, 1024), Image.Resampling.LANCZOS)) * (0.58, 0.82, 0.63)).astype(np.uint8)
        p = tex_dir / "hk_ground.dds"
        dds_mips(Image.fromarray(arr), p)
        files["hk_ground.dds"] = p
    # Weathered concrete with expansion seams for barriers, soffits, piers & tunnel tubes
    rng = np.random.default_rng(42)
    conc = np.clip(164 + rng.normal(0, 9, (512, 512, 1)), 120, 206).astype(np.uint8)
    conc_rgb = np.repeat(conc, 3, axis=2)
    c_im = Image.fromarray(conc_rgb)
    cd = ImageDraw.Draw(c_im)
    for y in range(0, 512, 128):
        cd.line((0, y, 511, y), fill=(122, 120, 115), width=2)
    for x in range(0, 512, 128):
        cd.line((x, 0, x, 511), fill=(128, 126, 122), width=2)
    p = tex_dir / "hk_concrete.dds"
    dds_mips(c_im, p)
    files["hk_concrete.dds"] = p
    # 4. Tunnel lights (periodic warm-white lamp strip)
    lt = np.full((256, 64, 3), (45, 48, 52), dtype=np.uint8)
    lt[40:140, 12:52] = (255, 240, 205)
    p = tex_dir / "hk_tunnel_light.dds"
    dds_mips(Image.fromarray(lt), p)
    files["hk_tunnel_light.dds"] = p
    # 5. Victoria Harbour water + multi-frequency wave normal map
    w = np.full((256, 256, 3), (22, 58, 78), dtype=np.uint8)
    w = np.clip(w + rng.normal(0, 4, (256, 256, 1)), 10, 120).astype(np.uint8)
    p = tex_dir / "hk_water.dds"
    dds_mips(Image.fromarray(w), p)
    files["hk_water.dds"] = p
    # Tileable sea wave normal map
    yy_w, xx_w = np.meshgrid(np.linspace(0, 2 * math.pi, 512, endpoint=False),
                             np.linspace(0, 2 * math.pi, 512, endpoint=False), indexing="ij")
    hfield = (
        0.45 * np.sin(xx_w * 3.0 + yy_w * 2.0)
        + 0.28 * np.sin(xx_w * 7.0 - yy_w * 5.0 + 1.1)
        + 0.16 * np.cos(xx_w * 13.0 + yy_w * 9.0 + 0.4)
        + 0.11 * np.sin(xx_w * 21.0 - yy_w * 17.0)
    )
    h_u8 = np.clip((hfield * 0.5 + 0.5) * 255.0, 0, 255).astype(np.uint8)
    wnm_p = tex_dir / "hk_water_nm.dds"
    dds_mips(_make_normal_map_from_rgb(Image.fromarray(h_u8), strength=1.8), wnm_p)
    files["hk_water_nm.dds"] = wnm_p
    return files


def build_corridor_terrain(node_pieces, origin, terrain, tex_files, output, *,
                           kn5_name, prefix, root_name):
    """Build a lightweight 60 m-grid terrain skirt within 900 m of the given road pieces."""
    all_pts = np.concatenate([pts for _, _, pts, _ in node_pieces], axis=0)
    minx, miny = all_pts.min(axis=0) - TERRAIN_CORRIDOR_M - 300.0
    maxx, maxy = all_pts.max(axis=0) + TERRAIN_CORRIDOR_M + 300.0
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

    # Depress vertices next to at-grade roads by 2.8 m so hillsides never poke through tarmac.
    dep_v = np.zeros_like(zz, dtype=bool)
    dep_v[:-1, :-1] |= depress
    dep_v[:-1, 1:] |= depress
    dep_v[1:, :-1] |= depress
    dep_v[1:, 1:] |= depress
    zz = np.where(dep_v & (zz > 0.0), zz - 2.8, zz)

    ci, cj = np.nonzero(keep_cell)
    above = (zz[ci, cj] > -0.5) | (zz[ci, cj + 1] > -0.5) | (zz[ci + 1, cj] > -0.5) | (zz[ci + 1, cj + 1] > -0.5)
    ci, cj = ci[above], cj[above]
    batch = MeshBatcher(prefix, "GROUND", physical=False, lodout=25000.0)
    for start in range(0, len(ci), 6000):
        ri, rj = ci[start:start + 6000], cj[start:start + 6000]
        p00 = np.stack([xx[ri, rj] - origin[0], zz[ri, rj], origin[1] - yy[ri, rj]], axis=1)
        p10 = np.stack([xx[ri, rj + 1] - origin[0], zz[ri, rj + 1], origin[1] - yy[ri, rj + 1]], axis=1)
        p11 = np.stack([xx[ri + 1, rj + 1] - origin[0], zz[ri + 1, rj + 1], origin[1] - yy[ri + 1, rj + 1]], axis=1)
        p01 = np.stack([xx[ri + 1, rj] - origin[0], zz[ri + 1, rj], origin[1] - yy[ri + 1, rj]], axis=1)
        pos = np.stack([p00, p10, p11, p01], axis=1).reshape(-1, 3)
        fn = np.cross(p10 - p00, p11 - p00)
        flip = fn[0, 1] < 0
        base = np.arange(len(ri), dtype=np.int32) * 4
        if not flip:
            faces = np.stack([
                np.stack([base, base + 1, base + 2], axis=1),
                np.stack([base, base + 2, base + 3], axis=1),
            ], axis=1).reshape(-1, 3)
        else:
            faces = np.stack([
                np.stack([base, base + 2, base + 1], axis=1),
                np.stack([base, base + 3, base + 2], axis=1),
            ], axis=1).reshape(-1, 3)
        uv = pos[:, [0, 2]] / 30.0
        normals = np.zeros_like(pos)
        tri = pos[faces]
        tfn = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
        np.add.at(normals, faces[:, 0], tfn)
        np.add.at(normals, faces[:, 1], tfn)
        np.add.at(normals, faces[:, 2], tfn)
        normals /= np.maximum(np.linalg.norm(normals, axis=1), 1e-8)[:, None]
        batch.add(np.hstack([pos, normals, uv]).astype("<f4"), faces)

    ter_kn5 = output / kn5_name
    export_arrays(ter_kn5, batch.finalize(),
                  [("GROUND", "hk_ground.dds")],
                  [("hk_ground.dds", tex_files["hk_ground.dds"])],
                  [], root_name=root_name)
    return ter_kn5, (gx0, gy0, nx, ny)


def build_water_plane(bounds_grid, origin, tex_files, output):
    gx0, gy0, nx, ny = bounds_grid
    wx0, wz0 = (gx0 - origin[0]) - 4000.0, (origin[1] - (gy0 + ny * TERRAIN_STEP_M)) - 4000.0
    wx1, wz1 = (gx0 + nx * TERRAIN_STEP_M - origin[0]) + 4000.0, (origin[1] - gy0) + 4000.0
    wp = np.array([
        [wx0, SEA_Y, wz0],
        [wx1, SEA_Y, wz0],
        [wx1, SEA_Y, wz1],
        [wx0, SEA_Y, wz1],
    ], dtype="<f4")
    wfaces = np.array([[0, 2, 1], [0, 3, 2]], dtype=np.int32)
    wnorm = np.cross(wp[wfaces[0, 1]] - wp[wfaces[0, 0]], wp[wfaces[0, 2]] - wp[wfaces[0, 0]])
    if wnorm[1] < 0:
        wfaces = wfaces[:, [0, 2, 1]]
    wn = np.tile([0.0, 1.0, 0.0], (4, 1)).astype("<f4")
    wuv = (wp[:, [0, 2]] / 80.0).astype("<f4")
    wat_kn5 = output / "routes_water.kn5"
    wat_mat_settings = {
        "WATER": {
            "shader": "ksPerPixelNM",
            "normal_texture": "hk_water_nm.dds",
            "ambient": 0.55,
            "diffuse": 0.65,
            "specular": 0.85,
            "specular_exp": 140,
        },
    }
    export_arrays(wat_kn5,
                  [("SEA_WATER", np.hstack([wp, wn, wuv]), wfaces, "WATER", False, True, 50000.0)],
                  [("WATER", "hk_water.dds")],
                  [("hk_water.dds", tex_files["hk_water.dds"]), ("hk_water_nm.dds", tex_files["hk_water_nm.dds"])],
                  [], material_settings=wat_mat_settings, root_name="HK_ROUTES_WATER")
    return wat_kn5


def pick_spawn(node_pieces, roads, node_y, origin):
    """Pick a straight, flat, wide at-grade Route 3/5/8/9 section for AC_PIT_0/AC_START_0."""
    candidates = []
    for idx, cls, pts, refs in node_pieces:
        if cls != "at_grade":
            continue
        r = roads[idx]
        if r["width_m"] < 9.5 or r["length_m"] < 150.0:
            continue
        pts_xyz = np.column_stack([pts, [node_y[nr] for nr in refs]])
        seg_en = np.diff(pts_xyz[:, :2], axis=0)
        seg_len = np.linalg.norm(seg_en, axis=1)
        s = np.r_[0.0, np.cumsum(seg_len)]
        total_len = float(s[-1])
        if total_len < 150.0:
            continue
        s_mid = total_len * 0.5
        p_back = np.array([np.interp(s_mid - 20.0, s, pts_xyz[:, c]) for c in range(3)])
        p_ctr = np.array([np.interp(s_mid, s, pts_xyz[:, c]) for c in range(3)])
        p_fwd = np.array([np.interp(s_mid + 20.0, s, pts_xyz[:, c]) for c in range(3)])
        chord = p_fwd[:2] - p_back[:2]
        chord_len = float(np.linalg.norm(chord))
        if chord_len < 39.0:
            continue
        dir_en = chord / chord_len
        # Require straight (±20 m chord deviation < 1.0 m), gentle grade (< 3%), and no crest/dip (> 0.25 m).
        rel = p_ctr[:2] - p_back[:2]
        lat_dev = abs(float(dir_en[0] * rel[1] - dir_en[1] * rel[0]))
        grade = abs(p_fwd[2] - p_back[2]) / chord_len
        elev_dev = abs(float(p_ctr[2] - 0.5 * (p_back[2] + p_fwd[2])))
        if lat_dev > 1.0 or grade > 0.03 or elev_dev > 0.25:
            continue
        ref = r["tags"].get("ref", "")
        prefer = 0 if "5" in ref.split(";") else (1 if "9" in ref.split(";") else 2)
        dist_kln = float(np.linalg.norm(p_ctr[:2] - np.array([835000.0, 821000.0])))
        candidates.append((prefer, dist_kln, idx, p_ctr, dir_en))
    if not candidates:
        raise ValueError("No suitable straight flat wide at-grade highway spawn found")
    candidates.sort(key=lambda item: (item[0], item[1]))
    _, _, idx, p_ctr, dir_en = candidates[0]
    # AC right-handed coords: (x, y, z) = (e - oe, y, on - n), X=left, Y=up, Z=forward (det=+1).
    fwd = np.array([dir_en[0], 0.0, -dir_en[1]])
    fwd /= np.linalg.norm(fwd)
    left_ac = np.array([fwd[2], 0.0, -fwd[0]])

    def mat_at(pos, shift=0.0):
        m = np.eye(4, dtype=float)
        m[0, :3] = left_ac
        m[1, :3] = [0.0, 1.0, 0.0]
        m[2, :3] = fwd
        m[3, :3] = pos + fwd * shift
        return m

    spawn_pos = np.array([p_ctr[0] - origin[0], p_ctr[2] + 0.05, origin[1] - p_ctr[1]])
    nodes = [
        ("AC_PIT_0", mat_at(spawn_pos, 0.0)),
        ("AC_START_0", mat_at(spawn_pos, 12.0)),
        ("AC_HOTLAP_START_0", mat_at(spawn_pos, -12.0)),
        ("AC_TIME_0_L", mat_at(spawn_pos + left_ac * 10.0, 30.0)),
        ("AC_TIME_0_R", mat_at(spawn_pos - left_ac * 10.0, 30.0)),
        ("AC_TIME_1_L", mat_at(spawn_pos + left_ac * 10.0, 80.0)),
        ("AC_TIME_1_R", mat_at(spawn_pos - left_ac * 10.0, 80.0)),
    ]
    return nodes, spawn_pos, roads[idx], left_ac, fwd


def make_pit_pad(center_xyz, left_ac, fwd, *, half_w=2.0, half_l=3.5):
    """Build an invisible flush 1PITLANE_SPAWN quad directly under AC_PIT_0."""
    c = np.asarray(center_xyz, dtype=float)
    p0 = c + left_ac * half_w - fwd * half_l
    p1 = c - left_ac * half_w - fwd * half_l
    p2 = c - left_ac * half_w + fwd * half_l
    p3 = c + left_ac * half_w + fwd * half_l
    pos = np.stack([p0, p1, p2, p3], axis=0)
    faces = np.array([[0, 1, 2], [0, 2, 3]], dtype=np.int32)
    n0 = np.cross(pos[faces[0, 1]] - pos[faces[0, 0]], pos[faces[0, 2]] - pos[faces[0, 0]])
    if n0[1] < 0:
        faces = faces[:, [0, 2, 1]]
    normals = np.tile([0.0, 1.0, 0.0], (4, 1))
    uv = np.array([[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]])
    return np.hstack([pos, normals, uv]).astype("<f4"), faces


def write_ext_config(output):
    """Write CSP extension/ext_config.ini for HK timezone, water reflections, tunnel & skyline lights."""
    ext_dir = output / "extension"
    ext_dir.mkdir(parents=True, exist_ok=True)
    cfg = """[BASIC]
; Exact Hong Kong geolocation & UTC+8 fixes CSP winter sunset bug
LATITUDE = 22.3193
LONGITUDE = 114.1694
TIMEZONE = 8
ALLOW_ADJUSTMENTS = 1

[LIGHT_POLLUTION]
RELATIVE_POSITION = 0, 0, 0
DENSITY = 0.55
RADIUS_KM = 25
COLOR = 1.0, 0.78, 0.52

[MATERIAL_ADJUSTMENT_0]
ACTIVE = 1
MATERIALS = ASPHALT_EXPRESS, ASPHALT_RAMP, ASPHALT_MAIN
KEY_0 = ksSpecular
VALUE_0 = 0.22
KEY_1 = ksSpecularEXP
VALUE_1 = 48
KEY_2 = ksDiffuse
VALUE_2 = 0.78

[MATERIAL_ADJUSTMENT_1]
ACTIVE = 1
MATERIALS = WATER
KEY_0 = ksSpecular
VALUE_0 = 0.88
KEY_1 = ksSpecularEXP
VALUE_1 = 160
KEY_2 = ksAmbient
VALUE_2 = 0.55
KEY_3 = ksDiffuse
VALUE_3 = 0.65

[MATERIAL_ADJUSTMENT_2]
ACTIVE = 1
MATERIALS = TUNNEL_LIGHT
KEY_0 = ksEmissive
VALUE_0 = 4.6, 4.0, 3.2

[LIGHT_SERIES_0]
ACTIVE = 1
DESCRIPTION = Tunnel ceiling dynamic lights
MESHES = TLIGHT_?
OFFSET = 0, -0.45, 0
CLUSTER_THRESHOLD = 32
RANGE = 24
RANGE_GRADIENT_OFFSET = 0.35
FADE_AT = 450
FADE_SMOOTH = 80
SPOT = 145
SPOT_SHARPNESS = 0.45
DIRECTION = 0, -1, 0
COLOR = 255, 224, 178, 0.92
SPECULAR_MULT = 0.6

[CONDITION_0]
NAME = NIGHT_SMOOTH
INPUT = SUN
LUT = (|0=0|88=0|92=1|180=1)
LAG = 0.92

[MATERIAL_ADJUSTMENT_3]
ACTIVE = 1
MATERIALS = BLDG_GLASS, BLDG_RESI, BLDG_MIX
CONDITION = NIGHT_SMOOTH
KEY_0 = ksEmissive
VALUE_0 = 0.72, 0.65, 0.50
OFF_VALUE_0 = 0, 0, 0

[MATERIAL_ADJUSTMENT_4]
ACTIVE = 1
MATERIALS = GANTRY_SIGN
CONDITION = NIGHT_SMOOTH
KEY_0 = ksEmissive
VALUE_0 = 0.35, 0.45, 0.35
OFF_VALUE_0 = 0, 0, 0

[MATERIAL_ADJUSTMENT_5]
ACTIVE = 1
MATERIALS = LAMP_HEAD
CONDITION = NIGHT_SMOOTH
KEY_0 = ksEmissive
VALUE_0 = 4.8, 4.4, 3.6
OFF_VALUE_0 = 0.3, 0.3, 0.3

[LIGHT_SERIES_1]
ACTIVE = 1
DESCRIPTION = Highway LED lampposts (Routes 1-10)
MESHES = LAMP_HEAD_?
OFFSET = 0, -0.35, 0
CLUSTER_THRESHOLD = 36
RANGE = 28
RANGE_GRADIENT_OFFSET = 0.35
FADE_AT = 700
FADE_SMOOTH = 120
SPOT = 135
SPOT_SHARPNESS = 0.5
DIRECTION = 0, -1, 0
COLOR = 255, 232, 198, 0.90
SPECULAR_MULT = 0.7
CONDITION = NIGHT_SMOOTH

[GRASS_FX]
MASK_MAIN_THRESHOLD = 0.38
SHAPE_SIZE = 0.55
"""
    (ext_dir / "ext_config.ini").write_text(cfg, encoding="utf-8")


def draw_minimap(node_pieces, origin, map_png, map_ini_path, preview_png, outline_png, *,
                is_phase1=None, mosaic_meta=None):
    """Render a sharp 4096x4096 minimap + optional real LandsD satellite preview."""
    all_pts = np.concatenate([pts for _, _, pts, _ in node_pieces], axis=0)
    xz = np.column_stack([all_pts[:, 0] - origin[0], origin[1] - all_pts[:, 1]])
    pad = 1000.0
    minx, minz = xz.min(axis=0) - pad
    maxx, maxz = xz.max(axis=0) + pad
    span = max(maxx - minx, maxz - minz)
    scale = span / MINIMAP_SIZE
    cx, cz = 0.5 * (minx + maxx), 0.5 * (minz + maxz)
    x0, z0 = cx - 0.5 * span, cz - 0.5 * span

    img = Image.new("RGBA", (MINIMAP_SIZE, MINIMAP_SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    p2_colors = {
        "at_grade": (148, 165, 185, 200),
        "bridge": (198, 162, 92, 215),
        "tunnel": (88, 145, 195, 195),
    }
    p1_colors = {
        "at_grade": (245, 245, 250, 245),
        "bridge": (255, 204, 72, 250),
        "tunnel": (105, 205, 255, 235),
    }
    if is_phase1 is None:
        is_phase1 = [True] * len(node_pieces)

    for (piece, flag) in zip(node_pieces, is_phase1):
        if flag:
            continue
        _, cls, pts, _ = piece
        coords = [(((p[0] - origin[0]) - x0) / scale, ((origin[1] - p[1]) - z0) / scale) for p in pts]
        if len(coords) >= 2:
            draw.line(coords, fill=p2_colors[cls], width=2)
    for (piece, flag) in zip(node_pieces, is_phase1):
        if not flag:
            continue
        _, cls, pts, _ = piece
        coords = [(((p[0] - origin[0]) - x0) / scale, ((origin[1] - p[1]) - z0) / scale) for p in pts]
        if len(coords) >= 2:
            draw.line(coords, fill=p1_colors[cls], width=3)

    map_png.parent.mkdir(parents=True, exist_ok=True)
    map_ini_path.parent.mkdir(parents=True, exist_ok=True)
    preview_png.parent.mkdir(parents=True, exist_ok=True)
    outline_png.parent.mkdir(parents=True, exist_ok=True)
    img.save(map_png)
    map_ini = (
        "[PARAMETERS]\n"
        f"WIDTH={MINIMAP_SIZE}\n"
        f"HEIGHT={MINIMAP_SIZE}\n"
        "MARGIN=0\n"
        f"SCALE_FACTOR={scale}\n"
        f"MAX_SIZE={MINIMAP_SIZE}\n"
        f"X_OFFSET={-x0}\n"
        f"Z_OFFSET={-z0}\n"
        "DRAWING_SIZE=10\n"
    )
    map_ini_path.write_text(map_ini, encoding="utf-8")

    # Composite real LandsD aerial imagery underneath preview.png for Google-Maps look!
    prev = Image.new("RGB", (960, 540), (18, 28, 42))
    if mosaic_meta and Path(mosaic_meta["path"]).is_file():
        from build_hk_satellite_terrain import hk80_to_wgs84, lonlat_to_tile_xy
        with Image.open(mosaic_meta["path"]) as m_im:
            m_rgb = m_im.convert("RGB")
            mw, mh = m_rgb.size
            # Compute preview world bbox matching aspect 960x540 centred on road bounds
            pw_span = span * 1.15
            ph_span = pw_span * (540.0 / 960.0)
            px_min, px_max = cx - 0.5 * pw_span, cx + 0.5 * pw_span
            pz_min, pz_max = cz - 0.5 * ph_span, cz + 0.5 * ph_span
            lon0, lat0 = hk80_to_wgs84(origin[0] + px_min, origin[1] - pz_min)
            lon1, lat1 = hk80_to_wgs84(origin[0] + px_max, origin[1] - pz_max)
            fx0, fy0 = lonlat_to_tile_xy(lon0, lat0, mosaic_meta["zoom"])
            fx1, fy1 = lonlat_to_tile_xy(lon1, lat1, mosaic_meta["zoom"])
            sx0 = (fx0 - mosaic_meta["tx0"]) / mosaic_meta["ntx"] * mw
            sy0 = (fy0 - mosaic_meta["ty0"]) / mosaic_meta["nty"] * mh
            sx1 = (fx1 - mosaic_meta["tx0"]) / mosaic_meta["ntx"] * mw
            sy1 = (fy1 - mosaic_meta["ty0"]) / mosaic_meta["nty"] * mh
            crop = m_rgb.crop((max(0, sx0), max(0, sy0), min(mw, sx1), min(mh, sy1)))
            if crop.size[0] > 4 and crop.size[1] > 4:
                bg = crop.resize((960, 540), Image.Resampling.LANCZOS)
                # Subtle darken so crisp road lines pop cleanly
                prev = Image.fromarray((np.asarray(bg, dtype=np.float32) * 0.72).astype(np.uint8), "RGB")
            # Overlay road lines in exact matching preview coordinates
            ov = Image.new("RGBA", (960, 540), (0, 0, 0, 0))
            od = ImageDraw.Draw(ov)
            for (piece, flag) in zip(node_pieces, is_phase1):
                if flag:
                    continue
                _, cls, pts, _ = piece
                coords = [((p[0] - origin[0] - px_min) / pw_span * 960.0,
                           (origin[1] - p[1] - pz_min) / ph_span * 540.0) for p in pts]
                if len(coords) >= 2:
                    od.line(coords, fill=(210, 222, 238, 170), width=1)
            for (piece, flag) in zip(node_pieces, is_phase1):
                if not flag:
                    continue
                _, cls, pts, _ = piece
                coords = [((p[0] - origin[0] - px_min) / pw_span * 960.0,
                           (origin[1] - p[1] - pz_min) / ph_span * 540.0) for p in pts]
                if len(coords) >= 2:
                    od.line(coords, fill=p1_colors[cls], width=2)
            prev = Image.alpha_composite(prev.convert("RGBA"), ov).convert("RGB")
    else:
        thumb = img.resize((520, 520), Image.Resampling.LANCZOS)
        prev.paste(thumb, (220, 10), thumb)
    prev.save(preview_png)
    img.resize((1024, 1024), Image.Resampling.LANCZOS).save(outline_png)
    return scale


def _new_chunk_batches(tag):
    return {
        "road_express": MeshBatcher(f"1ROAD_E_{tag}", "ASPHALT_EXPRESS", lodout=18000.0),
        "road_ramp": MeshBatcher(f"1ROAD_R_{tag}", "ASPHALT_RAMP", lodout=16000.0),
        "road_main": MeshBatcher(f"1ROAD_M_{tag}", "ASPHALT_MAIN", lodout=15000.0),
        "barrier": MeshBatcher(f"1WALL_{tag}", "CONCRETE", lodout=6000.0),
        "concrete": MeshBatcher(f"CONC_{tag}", "CONCRETE", lodout=8000.0),
        "tunnel_roof": MeshBatcher(f"TROOF_{tag}", "CONCRETE", lodout=6000.0),
        "lights": MeshBatcher(f"TLIGHT_{tag}", "TUNNEL_LIGHT", lodout=3500.0),
    }


def build(output, master=MASTER, include_mainroads=True, include_visuals=True):
    output.mkdir(parents=True, exist_ok=True)
    for d in ("data", "ui", "ai"):
        (output / d).mkdir(exist_ok=True)

    roads, is_p1_flags = load_combined_network(master, include_mainroads=include_mainroads)
    terrain = Terrain(master / "hk_terrain_5m.npz")
    node_pieces, node_y, _, _ = solve_elevations(roads, terrain)

    p1_pieces = [np_item for np_item, flag in zip(node_pieces, is_p1_flags) if flag]
    p1_xy = np.concatenate([pts for _, _, pts, _ in p1_pieces], axis=0)
    origin = np.round(p1_xy.mean(axis=0) / 1000.0) * 1000.0

    deg = defaultdict(int)
    for _, _, _, refs in node_pieces:
        deg[refs[0]] += 1
        deg[refs[-1]] += 1

    with TemporaryDirectory(prefix="hk_routes_tex_") as ttmp:
        tex_files = make_textures(Path(ttmp))

        p1_batches, p2_batches = {}, {}
        road_tris_for_spawn = []
        p1_km = p2_km = 0.0
        for (idx, cls, pts, refs), is_p1 in zip(node_pieces, is_p1_flags):
            r = roads[idx]
            if is_p1:
                p1_km += float(r["length_m"]) / 1000.0
            else:
                p2_km += float(r["length_m"]) / 1000.0
            pts_xyz = resample_polyline(np.column_stack([pts, [node_y[nr] for nr in refs]]), max_step=18.0)
            w_m = float(r["width_m"])
            geom = build_ribbon_geometry(
                pts_xyz, w_m, origin, cls=cls,
                has_start_junc=deg[refs[0]] > 2,
                has_end_junc=deg[refs[-1]] > 2,
            )
            if not geom:
                continue
            mid = pts.mean(axis=0)
            cx = int(math.floor(mid[0] / CHUNK_M) * CHUNK_M // 1000)
            cy = int(math.floor(mid[1] / CHUNK_M) * CHUNK_M // 1000)
            target = p1_batches if is_p1 else p2_batches
            prefix = "routes" if is_p1 else "mainroads"
            tag = f"{'R' if is_p1 else 'M'}_E{cx}_N{cy}"
            ckey = f"{prefix}_e{cx}_n{cy}"
            if ckey not in target:
                target[ckey] = _new_chunk_batches(tag)
            b = target[ckey]
            rv, rf = geom["road"]
            if is_p1:
                rk = "road_express" if w_m >= 9.5 else "road_ramp"
            else:
                rk = "road_main"
            b[rk].add(rv, rf)
            if is_p1 and cls == "at_grade" and w_m >= 9.5 and r["length_m"] >= 150.0:
                road_tris_for_spawn.append(rv[rf, :3].astype(float))
            for part_v, part_f in geom.get("bridge_concrete", []):
                b["concrete"].add(part_v, part_f)
            if cls == "bridge":
                for pier_v, pier_f in build_bridge_piers(pts_xyz, w_m, origin, terrain):
                    b["concrete"].add(pier_v, pier_f)
            for part_v, part_f in geom.get("barrier_wall", []):
                b["barrier"].add(part_v, part_f)
            for part_v, part_f in geom.get("tunnel_wall", []):
                b["barrier"].add(part_v, part_f)
            for part_v, part_f in geom.get("tunnel_roof", []):
                b["tunnel_roof"].add(part_v, part_f)
            for part_v, part_f in geom.get("tunnel_lights", []):
                b["lights"].add(part_v, part_f)

        # Pick spawn strictly from Phase 1 expressway so both layouts share the exact same pit/start.
        spawns, spawn_pos, spawn_road, spawn_left, spawn_fwd = pick_spawn(p1_pieces, roads, node_y, origin)
        spawn_e = spawn_pos[0] + origin[0]
        spawn_n = origin[1] - spawn_pos[2]
        spawn_ckey = f"routes_e{int(math.floor(spawn_e / CHUNK_M) * CHUNK_M // 1000)}_n{int(math.floor(spawn_n / CHUNK_M) * CHUNK_M // 1000)}"
        all_spawn_tris = np.concatenate(road_tris_for_spawn, axis=0)
        pit_y = None
        for nm, m in spawns:
            if nm in ("AC_PIT_0", "AC_START_0", "AC_HOTLAP_START_0"):
                h = support(m[3, :3], all_spawn_tris)
                if h is None:
                    raise ValueError(f"Spawn node {nm} at {m[3, :3]} lacks support on exported 1ROAD mesh")
                m[3, 1] = h["surface_y_m"] + 0.05
                if nm == "AC_PIT_0":
                    pit_y = h["surface_y_m"]
        assert pit_y is not None
        for nm, m in spawns:
            if nm.startswith("AC_TIME_"):
                m[3, 1] = pit_y
        pit_batch = MeshBatcher("1PITLANE_SPAWN", "ASPHALT_EXPRESS", visible=False, lodout=2000.0)
        pit_v, pit_f = make_pit_pad([spawn_pos[0], pit_y + 0.002, spawn_pos[2]], spawn_left, spawn_fwd)
        pit_batch.add(pit_v, pit_f)
        p1_batches[spawn_ckey]["pit"] = pit_batch
        hit = support([spawn_pos[0], pit_y + 0.05, spawn_pos[2]], all_spawn_tris)
        dummies_flat = [(nm, m.astype(np.float32).ravel().tolist()) for nm, m in spawns]

        materials = [
            ("ASPHALT_EXPRESS", "hk_road_express.dds"),
            ("ASPHALT_RAMP", "hk_road_ramp.dds"),
            ("ASPHALT_MAIN", "hk_road_main.dds"),
            ("CONCRETE", "hk_concrete.dds"),
            ("TUNNEL_LIGHT", "hk_tunnel_light.dds"),
        ]
        mat_settings = {
            "ASPHALT_EXPRESS": {"shader": "ksPerPixelNM", "normal_texture": "hk_asphalt_nm.dds",
                                "ambient": 0.48, "diffuse": 0.78, "specular": 0.20, "specular_exp": 46},
            "ASPHALT_RAMP": {"shader": "ksPerPixelNM", "normal_texture": "hk_asphalt_nm.dds",
                             "ambient": 0.48, "diffuse": 0.78, "specular": 0.18, "specular_exp": 44},
            "ASPHALT_MAIN": {"shader": "ksPerPixelNM", "normal_texture": "hk_asphalt_nm.dds",
                             "ambient": 0.48, "diffuse": 0.76, "specular": 0.16, "specular_exp": 40},
            "CONCRETE": {"ambient": 0.48, "diffuse": 0.72, "specular": 0.03},
            "TUNNEL_LIGHT": {"ambient": 1.0, "diffuse": 1.0, "specular": 0.0, "emissive": (3.2, 2.9, 2.4)},
        }
        textures = [(nm, tex_files[nm]) for nm in (
            "hk_road_express.dds", "hk_road_ramp.dds", "hk_road_main.dds",
            "hk_asphalt_nm.dds", "hk_concrete.dds", "hk_tunnel_light.dds",
        )]

        def _export_group(batches, *, primary_key=None):
            files = []
            tris = 0
            ordered = sorted(batches.keys(), key=lambda k: (k != primary_key, k))
            for ckey in ordered:
                b = batches[ckey]
                meshes = (
                    b["road_express"].finalize()
                    + b["road_ramp"].finalize()
                    + b["road_main"].finalize()
                    + (b["pit"].finalize() if "pit" in b else [])
                    + b["barrier"].finalize()
                    + b["concrete"].finalize()
                    + b["tunnel_roof"].finalize()
                    + b["lights"].finalize()
                )
                if not meshes:
                    continue
                kn5_path = output / f"{ckey}.kn5"
                dummies = dummies_flat if ckey == primary_key else []
                export_arrays(kn5_path, meshes, materials, textures, dummies,
                              material_settings=mat_settings, root_name=ckey.upper())
                ck = scan(kn5_path, require_spawns=(ckey == primary_key))
                if not ck["passed"]:
                    raise ValueError(f"{kn5_path.name} failed scan: {ck['errors']}")
                tris += ck["triangles"]
                files.append(kn5_path.name)
            return files, tris

        p1_files, p1_tris = _export_group(p1_batches, primary_key=spawn_ckey)
        p2_files, p2_tris = _export_group(p2_batches)

        mosaic_meta = None
        env_files = []
        env_tris = 0
        sat_info = {}
        bldg_info = {"files": [], "buildings": 0, "triangles": 0}
        furn_info = {"files": [], "lampposts": 0, "gantries": 0, "trees": 0, "kn5s": 0, "triangles": 0}
        lm_info = {"files": [], "triangles": 0}
        if include_visuals:
            from build_hk_satellite_terrain import build_satellite_terrains
            from build_hk_corridor_buildings import build_corridor_buildings
            from build_hk_street_furniture import build_street_furniture
            from build_hk_landmarks import build_bridge_landmarks

            print("Building whole-HK LandsD satellite terrain (Z14 + urban-core Z15)...")
            sat = build_satellite_terrains(node_pieces, origin, terrain, output)
            mosaic_meta = sat["mosaic"]
            water_bounds = sat["water_bounds"]
            for p_sat in (sat["sat_terrain_hk"], sat["sat_terrain_core"]):
                if p_sat is None:
                    continue
                sck = scan(p_sat, require_spawns=False)
                if not sck["passed"]:
                    raise ValueError(f"{p_sat.name} failed scan: {sck['errors']}")
                env_files.append(p_sat.name)
                env_tris += sck["triangles"]
            sat_info = {"z14_textures": sat["z14_textures"], "z15_textures": sat["z15_textures"]}

            print("Building shared-atlas 3D HK corridor buildings...")
            bf, bc, bt = build_corridor_buildings(node_pieces, roads, origin, terrain, output, master=master)
            for fn in bf:
                bck = scan(output / fn, require_spawns=False)
                if not bck["passed"]:
                    raise ValueError(f"{fn} failed scan: {bck['errors']}")
            bldg_info = {"files": bf, "buildings": bc, "triangles": bt}
            print(f"  Buildings ready: {bc:,} buildings, {len(bf)} KN5s, {bt:,} tris.")

            print("Building HK lampposts, green gantry signs & tropical roadside trees...")
            ff, fstats = build_street_furniture(node_pieces, is_p1_flags, roads, node_y, origin, terrain, output)
            for fn in ff:
                fck = scan(output / fn, require_spawns=False)
                if not fck["passed"]:
                    raise ValueError(f"{fn} failed scan: {fck['errors']}")
            furn_info = {"files": ff, **fstats}
            print(f"  Furniture ready: {fstats['lampposts']:,} lamps, {fstats['gantries']:,} gantries, {fstats['trees']:,} trees, {fstats['kn5s']} KN5s.")

            print("Building iconic harbour bridge pylons & cables...")
            lm_kn5, lm_tris = build_bridge_landmarks(origin, output)
            lck = scan(lm_kn5, require_spawns=False)
            if not lck["passed"]:
                raise ValueError(f"{lm_kn5.name} failed scan: {lck['errors']}")
            lm_info = {"files": [lm_kn5.name], "triangles": lm_tris}
            print(f"  Landmarks ready: Tsing Ma, Stonecutters, Ting Kau & Kap Shui Mun ({lm_tris:,} tris).")
        else:
            p1_ter, p1_bounds = build_corridor_terrain(
                p1_pieces, origin, terrain, tex_files, output,
                kn5_name="routes_terrain.kn5", prefix="GROUND_SKIRT_R", root_name="HK_ROUTES_TERRAIN",
            )
            ter_ck = scan(p1_ter, require_spawns=False)
            if not ter_ck["passed"]:
                raise ValueError(f"{p1_ter.name} failed scan: {ter_ck['errors']}")
            env_files.append(p1_ter.name)
            env_tris += ter_ck["triangles"]
            water_bounds = p1_bounds

        wat_kn5 = build_water_plane(water_bounds, origin, tex_files, output)
        wat_ck = scan(wat_kn5, require_spawns=False)
        if not wat_ck["passed"]:
            raise ValueError(f"{wat_kn5.name} failed scan: {wat_ck['errors']}")
        wat_tris = wat_ck["triangles"]

    addon_files = bldg_info["files"] + furn_info["files"] + lm_info["files"]
    addon_tris = bldg_info["triangles"] + furn_info["triangles"] + lm_info["triangles"]
    express_models = p1_files + env_files + ["routes_water.kn5"] + addon_files
    express_tris = p1_tris + env_tris + wat_tris + addon_tris
    express_bytes = sum((output / fn).stat().st_size for fn in express_models)

    ref_data = ROOT / "track_config/data"
    hk_lighting = "[LIGHTING]\nSUN_PITCH_ANGLE=50\nSUN_HEADING_ANGLE=215\n"
    shutil.copy2(ref_data / "surfaces.ini", output / "data/surfaces.ini")
    (output / "data/lighting.ini").write_text(hk_lighting, encoding="utf-8")
    if include_visuals:
        write_ext_config(output)

    # Express layout (Phase 1 highways + satellite ground + buildings + CSP lighting)
    for d in ("express/data", "express/ai", "ui/express"):
        (output / d).mkdir(parents=True, exist_ok=True)
    write_models_ini(output / "models_express.ini", express_models)
    shutil.copy2(ref_data / "surfaces.ini", output / "express/data/surfaces.ini")
    (output / "express/data/lighting.ini").write_text(hk_lighting, encoding="utf-8")
    p1_scale = draw_minimap(
        p1_pieces, origin,
        output / "express/map.png", output / "express/data/map.ini",
        output / "ui/express/preview.png", output / "ui/express/outline.png",
        mosaic_meta=mosaic_meta,
    )
    save(output / "ui/express/ui_track.json", {
        "name": "Hong Kong 1:1 - Routes 1–10 (Express Network)",
        "country": "Hong Kong",
        "city": "Hong Kong",
        "run": "Free roam",
        "tags": ["Hong Kong", "highway", "freeroam", "practice"],
        "pitboxes": "1",
        "length": f"{p1_km:.0f} km expressway network",
        "width": "Variable",
        "author": "HK 1:1 Project",
        "version": VERSION_P2,
        "description": (
            f"Hong Kong Strategic Routes 1–10 ({p1_km:.1f} km) with LandsD Z14/Z15 aerial "
            f"orthophoto terrain, multi-lane marked PBR roads (normal maps), bridge piers, "
            f"lit enclosed tunnels, {bldg_info['buildings']:,} shared-atlas 3D corridor buildings, "
            f"and CSP ext_config.ini (HK UTC+8 timezone, harbour reflections, tunnel & skyline night lighting). "
            f"{len(express_models)} KN5s, {express_tris:,} tris, {express_bytes / 1e6:.1f} MB."
        ),
    })

    if include_mainroads:
        main_models = p1_files + p2_files + env_files + ["routes_water.kn5"] + addon_files
        main_tris = p1_tris + p2_tris + env_tris + wat_tris + addon_tris
        main_bytes = sum((output / fn).stat().st_size for fn in main_models)
        for d in ("main/data", "main/ai", "ui/main"):
            (output / d).mkdir(parents=True, exist_ok=True)
        write_models_ini(output / "models_main.ini", main_models)
        write_models_ini(output / "models.ini", main_models)
        shutil.copy2(ref_data / "surfaces.ini", output / "main/data/surfaces.ini")
        (output / "main/data/lighting.ini").write_text(hk_lighting, encoding="utf-8")
        main_scale = draw_minimap(
            node_pieces, origin,
            output / "main/map.png", output / "main/data/map.ini",
            output / "ui/main/preview.png", output / "ui/main/outline.png",
            is_phase1=is_p1_flags,
            mosaic_meta=mosaic_meta,
        )
        shutil.copy2(output / "main/map.png", output / "map.png")
        shutil.copy2(output / "main/data/map.ini", output / "data/map.ini")
        shutil.copy2(output / "ui/main/preview.png", output / "ui/preview.png")
        shutil.copy2(output / "ui/main/outline.png", output / "ui/outline.png")
        main_ui = {
            "name": "Hong Kong 1:1 - Highways & Main Roads",
            "country": "Hong Kong",
            "city": "Hong Kong",
            "run": "Free roam",
            "tags": ["Hong Kong", "highway", "mainroads", "freeroam", "practice"],
            "pitboxes": "1",
            "length": f"{p1_km + p2_km:.0f} km road network",
            "width": "Variable",
            "author": "HK 1:1 Project",
            "version": VERSION_P2,
            "description": (
                f"Full Hong Kong highways & main roads ({p1_km + p2_km:.1f} km incl. Routes 1–10, "
                f"Route Twisk, Clear Water Bay, Hiram's Hwy, Peak, Stanley, HZMB, TM-CLKL & South Lantau) "
                f"over compressed LandsD Z14/Z15 aerial satellite terrain, lane-marked PBR asphalt, "
                f"concrete bridge piers, lit enclosed tunnels, {bldg_info['buildings']:,} shared-atlas "
                f"3D corridor buildings & CSP ext_config.ini (HK UTC+8, water/asphalt reflections, "
                f"tunnel & night skyline glow). {len(main_models)} KN5s, {main_tris:,} tris, "
                f"{main_bytes / 1e6:.1f} MB."
            ),
        }
        save(output / "ui/main/ui_track.json", main_ui)
        save(output / "ui/ui_track.json", main_ui)
    else:
        write_models_ini(output / "models.ini", express_models)
        shutil.copy2(output / "express/map.png", output / "map.png")
        shutil.copy2(output / "express/data/map.ini", output / "data/map.ini")
        shutil.copy2(output / "ui/express/preview.png", output / "ui/preview.png")
        shutil.copy2(output / "ui/express/outline.png", output / "ui/outline.png")
        shutil.copy2(output / "ui/express/ui_track.json", output / "ui/ui_track.json")
        main_models, main_tris, main_bytes, main_scale = express_models, express_tris, express_bytes, p1_scale

    shutil.copy2(ROOT / "ATTRIBUTION.md", output / "ATTRIBUTION.md")
    report = {
        "track": TRACK,
        "version": VERSION_P2,
        "origin_epsg2326": origin.tolist(),
        "phase1_pieces": len(p1_pieces),
        "phase1_km": round(p1_km, 2),
        "phase2_pieces": len(node_pieces) - len(p1_pieces),
        "phase2_km": round(p2_km, 2),
        "total_pieces": len(node_pieces),
        "total_km": round(p1_km + p2_km, 2),
        "satellite_terrain": sat_info,
        "corridor_buildings": {"count": bldg_info["buildings"], "kn5s": len(bldg_info["files"]), "triangles": bldg_info["triangles"]},
        "street_furniture": {k: v for k, v in furn_info.items() if k != "files"},
        "bridge_landmarks": {"kn5s": len(lm_info["files"]), "triangles": lm_info["triangles"]},
        "layouts": {
            "express": {
                "model_count": len(express_models),
                "triangles": express_tris,
                "model_bytes": express_bytes,
                "minimap_m_per_px": round(p1_scale, 3),
            },
            "main": {
                "model_count": len(main_models),
                "triangles": main_tris,
                "model_bytes": main_bytes,
                "minimap_m_per_px": round(main_scale, 3),
            } if include_mainroads else None,
        },
        "minimap_size": MINIMAP_SIZE,
        "spawn_road_osm_id": spawn_road["osm_id"],
        "spawn_road_name": spawn_road["tags"].get("name", ""),
        "spawn_surface_y_m": round(float(hit["surface_y_m"]), 3),
        "runtime_test": "pending player test",
    }
    save(output / "build_report.json", report)
    save(output / "hk_full_manifest.json", {"track": TRACK, "files": {
        p.relative_to(output).as_posix(): digest(p) for p in sorted(output.rglob("*"))
        if p.is_file() and p.name != "hk_full_manifest.json"}})
    verify_manifest(output)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--master", type=Path, default=MASTER)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--express-only", action="store_true", help="Build only Phase 1 expressways")
    parser.add_argument("--no-visuals", action="store_true", help="Skip satellite terrain, buildings & ext_config")
    parser.add_argument("--install-root", type=Path, help="Assetto Corsa root to install into")
    args = parser.parse_args()
    if args.install_root:
        if not (args.install_root / "acs.exe").is_file() or not (args.install_root / "content/tracks").is_dir():
            parser.error("The game folder needs acs.exe and content/tracks")
        running = subprocess.check_output(["tasklist", "/FO", "CSV", "/NH"], text=True)
        if '"acs.exe"' in running.lower() or '"acs_x86.exe"' in running.lower():
            parser.error("Close Assetto Corsa before installing")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent, prefix=".hk_routes_") as tmp:
        staged = Path(tmp) / TRACK
        report = build(staged, master=args.master,
                       include_mainroads=not args.express_only,
                       include_visuals=not args.no_visuals)
        publish(staged, args.output)
    if args.install_root:
        publish(args.output, args.install_root / "content/tracks" / TRACK)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
