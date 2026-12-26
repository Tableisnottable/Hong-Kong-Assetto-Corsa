"""Export a survey-backed Waterloo Road Flyover four-deck candidate (NB, SB, and two central ramps)."""
import argparse
import json
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from scipy.interpolate import PchipInterpolator
import shapely as geo
from shapely.geometry import LineString, Point

from build_argyle_flyover import Elevations, ground_elevations, review_approach_joins
from build_hong_kong_tracks import MASTER
from build_landsd_surfaces import triangle_mesh
from collect_build_data import ROOT, digest
from kn5_test_writer import export_arrays
from package_hong_kong_map import Kn5, ORIGIN, publish, surface_texture_updates
from prepare_building_review import ORIGIN as SOURCE_ORIGIN, model_primitives
from refit_argyle_ground import static_faces
from research_quality_sources import save
from verify_track import scan


SOURCE_MODELS = ROOT / "source/full_map_visualisation/extracted/11-NW-15C/INFRASTRUCTURE"
REGIONAL_TRACKS = ROOT / "release_full_hk/content/tracks"
GROUND = ROOT / "gis/landsd_surfaces_full23_kowloon3_refit"
OUTPUT = ROOT / "gis/kowloon_flyovers/waterloo_full23_candidate"
WALL_MARGIN_M = .25
MEDIAN_HALF_GAP_M = .15
# Ordered along actual Hong Kong left-hand one-way travel direction.
MAIN_CARRIAGEWAYS = {
    "NORTHBOUND": (479822189, 150771674, 484579023, 484579024, 888280083, 888280086, 98547380),
    "SOUTHBOUND": (767525155, 888280085, 888280084, 98547382, 484579081, 484579082),
}
RAMP_WAYS = {
    "RAMP_SB_ON": 99701939,   # 604431993 (ground) -> 484579168 (SB south cap)
    "RAMP_SB_OFF": 98547386,  # 888280084/98547382 (SB Y-split) -> 98547375 (ground)
}


class CombinedElevations:
    """Query detailed surfaces first, falling back to regional roads outside the sheet."""

    def __init__(self, primary, fallback):
        self.primary = primary
        self.fallback = fallback

    def highest(self, xy):
        values = self.primary.highest(xy).copy()
        missing = ~np.isfinite(values)
        if missing.any():
            values[missing] = self.fallback.highest(xy[missing])
        return values


def load_regional_roads(region_id="hk_full_e834_n816"):
    regions = json.loads((MASTER / "regions.json").read_text(encoding="utf-8"))["regions"]
    match = next(r for r in regions if r["id"].lower().replace("hk_", "hk_full_") == region_id)
    reg_origin = np.asarray(match["origin_epsg2326"], dtype=float)
    offset = np.r_[reg_origin[0] - ORIGIN[0], 0., ORIGIN[1] - reg_origin[1]]
    model = Kn5(REGIONAL_TRACKS / region_id / f"{region_id}.kn5")
    parts = []
    for _, node in model.root.walk():
        if node.kind == 2 and node.active and node.name.startswith("1ROAD"):
            tris = node.vertices[static_faces(node), :3].astype(float) + offset
            parts.append(tris)
    return Elevations(np.concatenate(parts))


def load_way_chain(by_id, by_way, name, ways):
    if any(by_way[w] != 1 or by_id[w]["access_state"] != "public_candidate"
           or by_id[w]["tags"].get("bridge") != "yes" for w in ways):
        raise ValueError(f"{name} needs review against the current source roads")
    rows = [by_id[w] for w in ways]
    coordinates = list(rows[0]["xy"])
    for row in rows[1:]:
        if coordinates[-1] != row["xy"][0]:
            raise ValueError(f"{name} source ways have a gap or reversed order")
        coordinates.extend(row["xy"][1:])
    return LineString(coordinates), rows


def single_approach(records, endpoint):
    endpoint = list(endpoint)
    connections = [(row, row["xy"] if row["xy"][0] == endpoint else row["xy"][::-1])
                   for row in records
                   if row["access_state"] == "public_candidate" and not row["grade_review_required"]
                   and endpoint in (row["xy"][0], row["xy"][-1])]
    if len(connections) != 1:
        raise ValueError(f"Approach needs a junction review at {endpoint}: {[c[0]['osm_id'] for c in connections]}")
    row, vertices = connections[0]
    outside = np.asarray(vertices[1]) - endpoint
    return row["osm_id"], outside / np.linalg.norm(outside), row["width_m"]


def guardrail_segments(path):
    """Extract vertical guardrail/parapet segments from I364102062607063A0 prim 9."""
    segments = []
    for primitive in model_primitives(path):
        image = primitive.get("image")
        if image is None or image.name != "I364102062607063A0_009.png":
            continue
        tris = (primitive["vertices"] + SOURCE_ORIGIN)[primitive["faces"]]
        normals = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
        lengths = np.linalg.norm(normals, axis=1)
        vertical = (lengths > 1e-6) & (np.abs(normals[:, 2]) < .2 * lengths)
        for tri in tris[vertical]:
            xy = tri[:, :2]
            edge_len = [np.linalg.norm(xy[(i + 1) % 3] - xy[i]) for i in range(3)]
            k = int(np.argmax(edge_len))
            if edge_len[k] > .05:
                segments.append(LineString([xy[k], xy[(k + 1) % 3]]))
    if not segments:
        raise ValueError("Waterloo bridge source provides no guardrail wall segments")
    return segments, geo.STRtree(segments)


def wall_offsets_at(centre, side, parapets, span=26., merge_gap=.35):
    segments, tree = parapets
    ray = LineString([centre - span * side, centre + span * side])
    hits = []
    for sid in tree.query(ray, predicate="intersects"):
        for pt in geo.get_coordinates(segments[sid].intersection(ray)):
            hits.append(float(np.dot(pt - centre, side)))
    if not hits:
        return []
    hits.sort()
    clusters = []
    for v in hits:
        if not clusters or v - clusters[-1][-1] > merge_gap:
            clusters.append([v])
        else:
            clusters[-1].append(v)
    return [sum(c) / len(c) for c in clusters]


def deck_elevations_source(path):
    """Collect upward deck faces from primitives 3 & 4 of I364102062607063A0."""
    parts = []
    for pi, primitive in enumerate(model_primitives(path)):
        image = primitive.get("image")
        if image is None or image.name not in {"I364102062607063A0_003.png", "I364102062607063A0_004.png",
                                               "I364102062607063A0_003.jpg", "I364102062607063A0_004.jpg"}:
            if pi not in (3, 4):
                continue
        tris = (primitive["vertices"] + SOURCE_ORIGIN)[primitive["faces"]]
        normals = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
        upward = normals[:, 2] > .95 * np.linalg.norm(normals, axis=1)
        if not upward.any():
            continue
        game = tris[upward][:, :, [0, 2, 1]]
        game[:, :, [0, 2]] = (game[:, :, [0, 2]] - ORIGIN) * [1, -1]
        parts.append(game)
    return Elevations(np.concatenate(parts))


def station_frame(line):
    nodes = np.asarray(line.coords)
    chainages = np.r_[0., np.cumsum(np.linalg.norm(np.diff(nodes, axis=0), axis=1))]
    stations = np.unique(np.r_[chainages, np.linspace(0., line.length, int(np.ceil(line.length)) + 1)])
    stations = stations[np.r_[True, np.diff(stations) > 1e-5]]
    centres = geo.get_coordinates(geo.line_interpolate_point(line, stations))
    ahead = geo.get_coordinates(geo.line_interpolate_point(line, np.minimum(line.length, stations + .25)))
    behind = geo.get_coordinates(geo.line_interpolate_point(line, np.maximum(0., stations - .25)))
    tangent = ahead - behind
    lateral = tangent[:, [1, 0]] * [-1., 1.] / np.linalg.norm(tangent, axis=1)[:, None]
    return stations, centres, lateral


def waterloo_road_mesh(name, sections, heights, stations):
    xz = (sections - ORIGIN) * [1, -1]
    xyz = np.stack((xz[:, :, 0], heights, xz[:, :, 1]), axis=2)
    transverse = np.linalg.norm(sections - sections[:, :1], axis=2)
    uv = np.stack(np.broadcast_arrays(transverse, stations[:, None]), axis=2) / 3.
    vertices = np.concatenate((xyz, np.zeros_like(xyz), uv), axis=2).reshape(-1, 8)
    cols = sections.shape[1]
    rows = np.arange(len(stations) - 1)[:, None] * cols + np.arange(cols - 1)
    faces = rows[:, :, None, None] + np.array([[0, 1, cols + 1], [0, cols + 1, cols]])
    return triangle_mesh("1ROAD_WATERLOO_" + name, vertices[faces.reshape(-1, 3)], "ASPHALT")


def build_main_deck(name, line, opposite, approaches, source, ground, parapets, columns=7, sb_south_split=False):
    stations, centres, lateral = station_frame(line)
    # Build end caps, clamping inner edge against the opposing carriageway.
    caps, cap_levels = [], []
    for end_idx, (endpoint, sign, (_, outward, approach_width)) in enumerate(
            zip(centres[[0, -1]], (-1., 1.), approaches)):
        side = sign * outward[[1, 0]] * [-1., 1.]
        opp_pt = np.asarray(geo.get_coordinates(geo.shortest_line(geo.Point(endpoint), opposite))[1])
        opp_signed = float(np.dot(opp_pt - endpoint, side))
        lo_lim, hi_lim = -approach_width / 2., approach_width / 2.
        if opp_signed < 0.:
            lo_lim = max(lo_lim, opp_signed / 2. + .12)
        else:
            hi_lim = min(hi_lim, opp_signed / 2. - .12)
        if sb_south_split and end_idx == 1:
            # Share SB's 6.4 m south cap cleanly with the merging RAMP_SB_ON lane.
            lo_lim = max(lo_lim, -.30)
        offsets = np.linspace(lo_lim, hi_lim, columns)
        caps.append(endpoint + offsets[:, None] * side)
        inside = endpoint + (offsets * .99)[:, None] * side
        cap_levels.append(ground.highest(inside + .05 * outward))
    cap_levels = np.asarray(cap_levels)
    if not np.isfinite(cap_levels).all():
        raise ValueError(f"Waterloo {name} approach lacks full-width support: {cap_levels}")

    # Align outer/inner edges to I364102062607063A0 prim 9 guardrails.
    inner_arr = np.full(len(stations), np.nan)
    outer_arr = np.full(len(stations), np.nan)
    for i, (centre, side) in enumerate(zip(centres, lateral)):
        walls = wall_offsets_at(centre, side, parapets)
        if len(walls) >= 4 and 4.8 <= walls[-1] - walls[-2] <= 7.8:
            inner_arr[i] = walls[-2] + WALL_MARGIN_M
            outer_arr[i] = walls[-1] - WALL_MARGIN_M
        elif len(walls) == 2 and 11.5 <= walls[1] - walls[0] <= 15.0:
            mid = (walls[0] + walls[1]) / 2.
            inner_arr[i] = mid + MEDIAN_HALF_GAP_M
            outer_arr[i] = walls[1] - WALL_MARGIN_M
    valid = np.isfinite(inner_arr)
    if valid.sum() < 4:
        raise ValueError(f"Waterloo {name} found insufficient guardrail cross sections ({valid.sum()})")
    first_v, last_v = stations[valid][0], stations[valid][-1]
    left_bound = np.interp(stations, stations[valid], inner_arr[valid])
    right_bound = np.interp(stations, stations[valid], outer_arr[valid])

    blend = np.ones(len(stations))
    for gap, dist in ((first_v, first_v - stations), (line.length - last_v, stations - last_v)):
        if gap > 1.:
            outside = dist > 0.
            t = np.clip(1. - dist[outside] / gap, 0., 1.)
            blend[outside] = t * t * (3. - 2. * t)
    nearest = geo.get_coordinates(geo.shortest_line(geo.points(centres), opposite)).reshape(-1, 2, 2)[:, 1]
    lat_sep = np.sum((nearest - centres) * lateral, axis=1)
    default_l = np.where(lat_sep < 0, -np.minimum(3.2, np.abs(lat_sep) / 2. - .1), -3.2)
    default_r = np.where(lat_sep > 0, np.minimum(3.2, np.abs(lat_sep) / 2. - .1), 3.2)
    left = default_l + (left_bound - default_l) * blend
    right = default_r + (right_bound - default_r) * blend
    min_inner = -np.abs(lat_sep) / 2. + .1
    left = np.where(lat_sep < 0, np.maximum(left, min_inner), left)
    right = np.where(lat_sep > 0, np.minimum(right, -min_inner), right)

    mid_col = columns // 2
    offsets = left[:, None] + (right - left)[:, None] * np.linspace(0., 1., columns)[None, :]
    sample_xy = centres + lateral * offsets[:, mid_col:mid_col + 1]
    native = source.highest(sample_xy)
    native[(stations < 26.) | (stations > line.length - 26.)] = np.nan
    native[[0, -1]] = cap_levels[:, mid_col]
    anchors = np.isfinite(native)
    if anchors.sum() < 4:
        raise ValueError(f"Waterloo {name} provides insufficient deck elevations")
    intervals = np.diff(stations[anchors])
    if intervals.max() > 45.:
        raise ValueError(f"Waterloo {name} elevations need {intervals.max():.1f} m interpolation")
    heights = PchipInterpolator(stations[anchors], native[anchors])(stations)
    grade = np.abs(np.diff(heights) / np.diff(stations))
    if grade.max() > .18:
        raise ValueError(f"Waterloo {name} exceeds 18% grade at {stations[grade.argmax()]:.1f} m: {grade.max():.1%}")
    sections = centres[:, None, :] + lateral[:, None, :] * offsets[:, :, None]
    deck_y = np.broadcast_to(heights[:, None], sections.shape[:2]).copy()
    for cap, edge_y, row_idx, inward_m in zip(caps, cap_levels, (0, -1), (stations, line.length - stations)):
        weight = np.clip(1. - inward_m / 16., 0., 1.)
        weight = weight * weight * (3. - 2. * weight)
        sections += weight[:, None, None] * (cap - sections[row_idx])
        deck_y += weight[:, None] * (edge_y - edge_y[mid_col])
    return stations, sections, deck_y, int(valid.sum()), int(anchors.sum()), float(intervals.max()), float(grade.max())


def build_ramp(name, line, mode, sb_geom, nb_geom, approach, source, ground, parapets, columns=7):
    """Build either central SB ramp (on-ramp 99701939 or off-ramp 98547386)."""
    sb_stations, sb_sec, sb_y = sb_geom
    _, nb_sec, _ = nb_geom
    sb_poly = geo.union_all(geo.polygons(np.stack(
        (sb_sec[:-1, 0], sb_sec[:-1, -1], sb_sec[1:, -1], sb_sec[1:, 0]), axis=1)))
    nb_poly = geo.union_all(geo.polygons(np.stack(
        (nb_sec[:-1, 0], nb_sec[:-1, -1], nb_sec[1:, -1], nb_sec[1:, 0]), axis=1)))
    stations, centres, lateral = station_frame(line)
    # Match ground end cap width, clamping against NB/SB footprint if needed.
    if mode == "on":
        # start = ground (604431993), end = SB south cap (484579168)
        g_idx, g_sign = 0, -1.
    else:
        # start = SB Y-split (N=820916.6), end = ground (98547375)
        g_idx, g_sign = -1, 1.
    g_way, g_out, g_width = approach
    g_side = g_sign * g_out[[1, 0]] * [-1., 1.]
    g_offsets = np.linspace(-g_width / 2., g_width / 2., columns)
    g_cap = centres[g_idx] + g_offsets[:, None] * g_side
    g_levels = ground.highest(centres[g_idx] + (g_offsets * .99)[:, None] * g_side + .05 * g_out)
    if not np.isfinite(g_levels).all():
        raise ValueError(f"Waterloo {name} ground cap on way {g_way} lacks support: {g_levels}")

    # Align central ramp to its own pair of guardrails where isolated (N=820755..820855).
    lo_arr = np.full(len(stations), np.nan)
    hi_arr = np.full(len(stations), np.nan)
    for i, (centre, side) in enumerate(zip(centres, lateral)):
        walls = wall_offsets_at(centre, side, parapets, span=10.)
        # Pick the tightest wall pair straddling the ramp centreline.
        lefts = [w for w in walls if w < 0.]
        rights = [w for w in walls if w > 0.]
        if lefts and rights and 4.2 <= rights[0] - lefts[-1] <= 7.2:
            lo_arr[i] = lefts[-1] + WALL_MARGIN_M
            hi_arr[i] = rights[0] - WALL_MARGIN_M
    valid = np.isfinite(lo_arr)
    if valid.sum() < 4:
        raise ValueError(f"Waterloo {name} found insufficient central guardrail pairs ({valid.sum()})")
    left = np.interp(stations, stations[valid], lo_arr[valid])
    right = np.interp(stations, stations[valid], hi_arr[valid])

    # Keep central ramp clear of both NB and SB edges along the entire run.
    sb_inner_line = LineString(sb_sec[:, 0])
    nb_inner_line = LineString(nb_sec[:, 0])
    left_lim = np.full(len(stations), -np.inf)
    right_lim = np.full(len(stations), np.inf)
    for i, (centre, side) in enumerate(zip(centres, lateral)):
        ray = LineString([centre - 20. * side, centre + 20. * side])
        sb_hit = ray.intersection(sb_inner_line)
        if not sb_hit.is_empty:
            sb_s = min(float(np.dot(pt - centre, side)) for pt in geo.get_coordinates(sb_hit))
            if sb_s > -3.5:
                right_lim[i] = min(right_lim[i], sb_s - .05)
        nb_hit = ray.intersection(nb_inner_line)
        if not nb_hit.is_empty:
            nb_s = max(float(np.dot(pt - centre, side)) for pt in geo.get_coordinates(nb_hit))
            if nb_s < 3.5:
                left_lim[i] = max(left_lim[i], nb_s + .05)

    def apply_corridor_clamp(lo, hi):
        lo, hi = lo.copy(), hi.copy()
        for i in range(len(lo)):
            w = hi[i] - lo[i]
            if np.isfinite(right_lim[i]) and hi[i] > right_lim[i]:
                hi[i] = right_lim[i]
                lo[i] = min(lo[i], hi[i] - w)
            if np.isfinite(left_lim[i]) and lo[i] < left_lim[i]:
                lo[i] = left_lim[i]
                hi[i] = max(hi[i], lo[i] + w)
            if np.isfinite(right_lim[i]) and hi[i] > right_lim[i]:
                hi[i] = right_lim[i]
        return lo, hi

    left, right = apply_corridor_clamp(left, right)
    # Build merge end cap matching SB south cap (mode=on) or SB Y-split edge (mode=off).
    if mode == "on":
        # Share the west edge of SB's 6.4 m south cap ([-3.20, -0.35] on 484579168),
        # matching the crowned approach road height across the full width.
        m_ep = centres[-1]
        m_side = lateral[-1]
        m_cap = m_ep + np.linspace(-3.20, -0.35, columns)[:, None] * m_side
        m_out = (centres[-1] - centres[-2]) / np.linalg.norm(centres[-1] - centres[-2])
        sampled_m = ground.highest(m_cap + .05 * m_out)
        m_levels = np.where(np.isfinite(sampled_m), sampled_m, float(sb_y[-1, 0]))
        m_idx, m_anchor_y = -1, float(m_levels[columns // 2])
    else:
        # Peel cleanly off the west side of SB where the gore between NB and SB opens.
        sb_near_idx = int(np.argmin(np.linalg.norm(sb_sec[:, 0] - centres[0], axis=1)))
        sb_west_edge = sb_sec[sb_near_idx, 0]
        sb_east_vec = sb_sec[sb_near_idx, -1] - sb_sec[sb_near_idx, 0]
        sb_west_dir = -sb_east_vec / np.linalg.norm(sb_east_vec)
        m_cap = sb_west_edge + np.linspace(.05, .35, columns)[:, None] * sb_west_dir
        m_levels = np.full(columns, float(sb_y[sb_near_idx, 0]))
        m_idx, m_anchor_y = 0, float(sb_y[sb_near_idx, 0])

    # Clamp widths softly during the 16 m blend into the ground cap / merge cap.
    mid_col = columns // 2
    offsets = left[:, None] + (right - left)[:, None] * np.linspace(0., 1., columns)[None, :]
    sample_xy = centres + lateral * offsets[:, mid_col:mid_col + 1]
    native = source.highest(sample_xy)
    # Trim noisy ends where the ramp blends to ground / merges onto SB.
    native[(stations < 32.) | (stations > line.length - 32.)] = np.nan
    native[g_idx] = g_levels[mid_col]
    native[m_idx] = m_anchor_y
    anchors = np.isfinite(native)
    if anchors.sum() < 4:
        raise ValueError(f"Waterloo {name} provides insufficient deck elevations ({anchors.sum()})")
    intervals = np.diff(stations[anchors])
    if intervals.max() > 45.:
        raise ValueError(f"Waterloo {name} elevations need {intervals.max():.1f} m interpolation")
    heights = PchipInterpolator(stations[anchors], native[anchors])(stations)
    grade = np.abs(np.diff(heights) / np.diff(stations))
    if grade.max() > .18:
        raise ValueError(f"Waterloo {name} exceeds 18% grade at {stations[grade.argmax()]:.1f} m: {grade.max():.1%}")
    sections = centres[:, None, :] + lateral[:, None, :] * offsets[:, :, None]
    deck_y = np.broadcast_to(heights[:, None], sections.shape[:2]).copy()
    for cap, edge_y, row_idx, inward_m in (
        (g_cap, g_levels, g_idx, stations if g_idx == 0 else line.length - stations),
        (m_cap, m_levels, m_idx, stations if m_idx == 0 else line.length - stations),
    ):
        weight = np.clip(1. - inward_m / 16., 0., 1.)
        weight = weight * weight * (3. - 2. * weight)
        sections += weight[:, None, None] * (cap - sections[row_idx])
        deck_y += weight[:, None] * (edge_y - edge_y[mid_col])
    # Re-clamp final blended sections between NB east edge and SB west edge.
    final_signed = np.sum((sections - centres[:, None, :]) * lateral[:, None, :], axis=2)
    f_lo, f_hi = apply_corridor_clamp(final_signed[:, 0], final_signed[:, -1])
    if mode == "off":
        # Trim the leading gore apex where NB and SB are still <0.25 m apart.
        keep_rows = (f_hi - f_lo) >= .25
        first_keep = int(np.argmax(keep_rows))
        if first_keep > 0:
            stations = stations[first_keep:] - stations[first_keep]
            centres, lateral = centres[first_keep:], lateral[first_keep:]
            f_lo, f_hi, deck_y = f_lo[first_keep:], f_hi[first_keep:], deck_y[first_keep:]
    final_offsets = f_lo[:, None] + (f_hi - f_lo)[:, None] * np.linspace(0., 1., columns)[None, :]
    sections = centres[:, None, :] + lateral[:, None, :] * final_offsets[:, :, None]
    # Keep exact ground-cap endpoints untouched where ground road sits clear of main decks.
    if mode == "on":
        sections[0] = g_cap
    else:
        sections[-1] = g_cap
    return stations, sections, deck_y, int(valid.sum()), int(anchors.sum()), float(intervals.max()), float(grade.max())


def build(output, ground_folder, master=MASTER):
    source_path, = SOURCE_MODELS.rglob("I364102062607063A0.gltf")
    roads_path = master / "regions/HK_E834_N816/roads_grid.json"
    records = json.loads(roads_path.read_text(encoding="utf-8"))["roads"]
    by_way = Counter(row["osm_id"] for row in records)
    by_id = {row["osm_id"]: row for row in records}

    main_ways = []
    for name, ways in MAIN_CARRIAGEWAYS.items():
        line, _ = load_way_chain(by_id, by_way, name, ways)
        approaches = [single_approach(records, line.coords[0]), single_approach(records, line.coords[-1])]
        main_ways.append((name, line, approaches))

    source = deck_elevations_source(source_path)
    parapets = guardrail_segments(source_path)
    detailed_roads, _ = ground_elevations(ground_folder)
    regional_roads = load_regional_roads()
    combined_roads = CombinedElevations(detailed_roads, regional_roads)

    meshes, reports, footprints, probe_data = [], [], [], {}
    built_main = {}
    for (name, line, approaches), (_, opposite, _) in zip(main_ways, reversed(main_ways)):
        stations, sections, deck_y, wall_n, elev_n, gap, grade = build_main_deck(
            name, line, opposite, approaches, source, combined_roads, parapets,
            sb_south_split=(name == "SOUTHBOUND"))
        built_main[name] = (stations, sections, deck_y)
        mesh = waterloo_road_mesh(name, sections, deck_y, stations)
        meshes.append(mesh)
        deck_triangles = mesh[1][mesh[2], :3]
        footprints.append((name, geo.union_all(geo.polygons(deck_triangles[:, :, [0, 2]]))))
        collision = Elevations(deck_triangles)
        # Validate approach joins using the exact clipped endpoints.
        joins = review_approach_joins(sections[:, [0, 3, 6]], approaches, collision, combined_roads)
        checks = sections[:, 1:6]
        actual = collision.highest(checks.reshape(-1, 2)).reshape(checks.shape[:2])
        expected = deck_y[:, 1:6]
        errors = np.abs(actual[1:-1] - expected[1:-1])
        if not np.isfinite(errors).all() or errors.max() > .02:
            bad = int((~np.isfinite(errors)).sum())
            mx = float(np.nanmax(errors)) if np.isfinite(errors).any() else float("nan")
            raise ValueError(f"Float32 Waterloo {name} collision error (nan={bad}, max={mx:.4f}m)")
        lower_y = detailed_roads.highest(checks.reshape(-1, 2)).reshape(checks.shape[:2])
        crossings = (stations >= 45.) & (stations <= line.length - 45.)
        sep = (expected - lower_y)[crossings]
        sep = sep[np.isfinite(sep)]
        probe_data[f"{name.lower()}_xy_epsg2326"] = checks
        probe_data[f"{name.lower()}_road_y_m"] = expected
        widths = np.linalg.norm(sections[:, 0] - sections[:, -1], axis=1)
        reports.append({
            "carriageway": name, "ways": list(MAIN_CARRIAGEWAYS[name]), "length_m": round(line.length, 2),
            "candidate_width_m": np.round([widths.min(), widths.max()], 2).tolist(),
            "parapet_samples": wall_n, "elevation_anchors": elev_n,
            "longest_interpolated_gap_m": round(gap, 2), "maximum_grade": round(grade, 4),
            "collision_probes": errors.size,
            "minimum_road_to_deck_separation_m": round(float(sep.min()), 3) if len(sep) else None,
            "approach_joins": joins,
        })

    # Build the two central SB ramps (on-ramp 99701939 and off-ramp 98547386).
    for name, wid in RAMP_WAYS.items():
        line, _ = load_way_chain(by_id, by_way, name, (wid,))
        mode = "on" if name == "RAMP_SB_ON" else "off"
        g_ep = line.coords[0] if mode == "on" else line.coords[-1]
        g_app = single_approach(records, g_ep)
        stations, sections, deck_y, wall_n, elev_n, gap, grade = build_ramp(
            name, line, mode, built_main["SOUTHBOUND"], built_main["NORTHBOUND"],
            g_app, source, detailed_roads, parapets)
        mesh = waterloo_road_mesh(name, sections, deck_y, stations)
        meshes.append(mesh)
        deck_triangles = mesh[1][mesh[2], :3]
        footprints.append((name, geo.union_all(geo.polygons(deck_triangles[:, :, [0, 2]]))))
        collision = Elevations(deck_triangles)
        # Check ground-end join strictly.
        g_way, g_out, g_width = g_app
        row_end = 0 if mode == "on" else -1
        edge = sections[row_end, 3] + (sections[row_end, [0, 6]] - sections[row_end, 3]) * .85
        across = edge[0] + (edge[1] - edge[0]) * np.linspace(0., 1., 7)[:, None]
        bridge_y = collision.highest(across - .05 * g_out)
        approach_y = detailed_roads.highest(across + .05 * g_out)
        gaps = np.abs(bridge_y - approach_y)
        if not np.isfinite(gaps).all() or gaps.max() > .03:
            raise ValueError(f"Waterloo {name} join to OSM way {g_way} failed: {gaps.round(3).tolist()}")
        checks = sections[:, 1:6]
        actual = collision.highest(checks.reshape(-1, 2)).reshape(checks.shape[:2])
        expected = deck_y[:, 1:6]
        errors = np.abs(actual[1:-1] - expected[1:-1])
        if not np.isfinite(errors).all() or errors.max() > .02:
            bad = int((~np.isfinite(errors)).sum())
            mx = float(np.nanmax(errors)) if np.isfinite(errors).any() else float("nan")
            raise ValueError(f"Float32 Waterloo {name} collision error (nan={bad}, max={mx:.4f}m)")
        lower_y = detailed_roads.highest(checks.reshape(-1, 2)).reshape(checks.shape[:2])
        crossings = (stations >= 35.) & (stations <= line.length - 35.)
        sep = (expected - lower_y)[crossings]
        sep = sep[np.isfinite(sep)]
        probe_data[f"{name.lower()}_xy_epsg2326"] = checks
        probe_data[f"{name.lower()}_road_y_m"] = expected
        widths = np.linalg.norm(sections[:, 0] - sections[:, -1], axis=1)
        reports.append({
            "carriageway": name, "ways": [wid], "length_m": round(line.length, 2),
            "candidate_width_m": np.round([widths.min(), widths.max()], 2).tolist(),
            "parapet_samples": wall_n, "elevation_anchors": elev_n,
            "longest_interpolated_gap_m": round(gap, 2), "maximum_grade": round(grade, 4),
            "collision_probes": errors.size,
            "minimum_road_to_deck_separation_m": round(float(sep.min()), 3) if len(sep) else None,
            "approach_joins": [{"approach_osm_way": g_way, "width_m": g_width, "probes": len(across),
                                "maximum_height_difference_m": round(float(gaps.max()), 4)}],
        })

    # Verify zero horizontal footprint overlap across all 4 decks.
    max_overlap = 0.
    overlaps = []
    for i in range(len(footprints)):
        for j in range(i + 1, len(footprints)):
            inter = footprints[i][1].intersection(footprints[j][1])
            if inter.area > .001:
                overlaps.append((footprints[i][0], footprints[j][0], round(inter.area, 3), inter.bounds))
            max_overlap = max(max_overlap, inter.area)
    if overlaps:
        raise ValueError(f"Waterloo carriageway collision overlaps: {overlaps}")

    asphalt = output / "hk_asphalt.dds"
    asphalt.write_bytes(surface_texture_updates()[asphalt.name])
    model = output / "waterloo_flyover_road_candidate.kn5"
    export_arrays(model, meshes, [("ASPHALT", asphalt.name)], [(asphalt.name, asphalt)], [],
                  root_name="HK_WATERLOO_FLYOVER")
    checks = scan(model, require_spawns=False)
    if not checks["passed"]:
        raise ValueError(checks["errors"])
    np.savez_compressed(output / "clearance_probes.npz", **probe_data)
    save(output / "review.json", {
        "model": model.name, "sha256": digest(model),
        "origin_epsg2326": ORIGIN.tolist(), "landsd_infrastructure_model": source_path.name,
        "carriageway_overlap_m2": round(max_overlap, 6),
        "source_mesh_sha256": digest(source_path), "roads_grid_sha256": digest(roads_path),
        "carriageways": reports,
    })
    save(output / "hk_full_manifest.json", {"track": "waterloo_flyover_road_candidate", "files": {
        p.name: digest(p) for p in output.iterdir() if p.is_file()}})
    print(json.dumps(reports, indent=2), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ground", type=Path, default=GROUND)
    parser.add_argument("--master", type=Path, default=MASTER)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent, prefix=".waterloo_") as temporary:
        staged = Path(temporary) / "candidate"
        staged.mkdir()
        build(staged, args.ground, master=args.master)
        publish(staged, args.output)


if __name__ == "__main__":
    main()
