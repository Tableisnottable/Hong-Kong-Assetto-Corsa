"""Split the full Hong Kong EPSG:2326 road master into translated 1 km x 1 km DXF & GeoJSON tiles.

Mirrors the QGIS workflow (Translate -> Create Grid 1000 m -> Intersection -> Split Vector Layer)
without requiring QGIS or ezdxf. Subtracts ORIGIN_EN = (835000, 819000) so tiles import into
Blender near (0, 0) with zero float32 jitter.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
import math
from pathlib import Path

import shapely
from shapely.geometry import LineString, box, mapping

from collect_build_data import ROOT
from build_hong_kong_tracks import MASTER, Terrain
from hk_road_elevation import compute_hk_road_spec, resample_and_smooth_polyline, solve_smooth_elevations
from research_quality_sources import save

DEFAULT_INPUT = ROOT / "gis/hong_kong_master/hk_roads_grid.json"
DEFAULT_OUTPUT = ROOT / "gis/hk_road_tiles_1km"
ORIGIN_E = 835000.0
ORIGIN_N = 819000.0
TILE_M = 1000.0

# AutoCAD ACI colours per CAD layer for instant visual hierarchy in Blender/QGIS/CAD.
LAYER_COLORS = {
    "HIGHWAY": 1,     # red
    "PRIMARY": 2,     # yellow
    "SECONDARY": 3,   # green
    "BRIDGE": 30,     # orange
    "TUNNEL": 4,      # cyan
    "LOCAL": 7,       # white
    "SERVICE": 8,     # grey
}


def classify_layer(tags):
    if tags.get("tunnel") and tags["tunnel"] not in ("no", "building_passage"):
        return "TUNNEL"
    if tags.get("bridge") and tags["bridge"] not in ("no",):
        return "BRIDGE"
    hw = (tags.get("highway") or "").lower()
    if hw in ("motorway", "trunk", "motorway_link", "trunk_link"):
        return "HIGHWAY"
    if hw in ("primary", "primary_link"):
        return "PRIMARY"
    if hw in ("secondary", "secondary_link"):
        return "SECONDARY"
    if hw in ("service", "track"):
        return "SERVICE"
    return "LOCAL"


def iter_lines(geom):
    if geom.is_empty:
        return
    gt = geom.geom_type
    if gt == "LineString":
        if len(geom.coords) >= 2 and geom.length > 1e-4:
            yield geom
    elif gt in ("MultiLineString", "GeometryCollection"):
        for g in geom.geoms:
            yield from iter_lines(g)


def write_dxf_r12(path: Path, features):
    """Write a universal AutoCAD R12 (AC1009) ASCII DXF with true 3D POLYLINEs (X, Y, Z metres)."""
    used_layers = sorted({f["layer"] for f in features})
    out = [
        "0", "SECTION",
        "2", "HEADER",
        "9", "$ACADVER", "1", "AC1009",
        "9", "$INSUNITS", "70", "6",  # metres
        "0", "ENDSEC",
        "0", "SECTION",
        "2", "TABLES",
        "0", "TABLE", "2", "LAYER", "70", str(len(used_layers)),
    ]
    for lyr in used_layers:
        out.extend([
            "0", "LAYER",
            "2", lyr,
            "70", "0",
            "62", str(LAYER_COLORS.get(lyr, 7)),
            "6", "CONTINUOUS",
        ])
    out.extend(["0", "ENDTAB", "0", "ENDSEC", "0", "SECTION", "2", "ENTITIES"])
    for f in features:
        lyr = f["layer"]
        coords = f["coords"]
        out.extend([
            "0", "POLYLINE",
            "8", lyr,
            "66", "1",
            "70", "8",  # 3D polyline flag
        ])
        for pt in coords:
            x, y = float(pt[0]), float(pt[1])
            z = float(pt[2]) if len(pt) >= 3 else 0.0
            out.extend([
                "0", "VERTEX",
                "8", lyr,
                "70", "32",  # 3D polyline vertex flag
                "10", f"{x:.3f}",
                "20", f"{y:.3f}",
                "30", f"{z:.3f}",
            ])
        out.extend(["0", "SEQEND", "8", lyr])
    out.extend(["0", "ENDSEC", "0", "EOF"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out) + "\n", encoding="ascii")


def write_geojson(path: Path, features, *, tile_id: int, origin_en, bbox_epsg2326, bbox_local):
    gj = {
        "type": "FeatureCollection",
        "name": path.stem,
        "properties": {
            "tile_id": tile_id,
            "origin_epsg2326": list(origin_en),
            "bbox_epsg2326": list(bbox_epsg2326),
            "bbox_local": list(bbox_local),
            "crs_note": "Local metres = EPSG:2326 minus origin_epsg2326; Z = smooth HKPD elevation (m)",
        },
        "features": [
            {
                "type": "Feature",
                "properties": {
                    "tile_id": tile_id,
                    "osm_id": f["osm_id"],
                    "layer": f["layer"],
                    "highway": f["highway"],
                    "ref": f["ref"],
                    "name": f["name"],
                    "lanes": f.get("lanes", 2),
                    "width_m": f["width_m"],
                    "bridge": f["bridge"],
                    "tunnel": f["tunnel"],
                },
                "geometry": {
                    "type": "LineString",
                    "coordinates": [[round(float(p[0]), 3), round(float(p[1]), 3),
                                     round(float(p[2]) if len(p) >= 3 else 0.0, 3)] for p in f["coords"]],
                },
            }
            for f in features
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(gj, ensure_ascii=False), encoding="utf-8")


def split_roads_into_tiles(roads, *, origin_e=ORIGIN_E, origin_n=ORIGIN_N, tile_m=TILE_M,
                           node_pieces=None, node_y=None):
    """Clip and group EPSG:2326 road records into translated 3D smooth tile_m x tile_m cells."""
    tiles = defaultdict(list)
    if node_pieces is not None and node_y is not None:
        iterator = []
        for idx, cls, pts, refs in node_pieces:
            r = roads[idx]
            pts_xyz = [[float(p[0]), float(p[1]), float(node_y[nr])] for p, nr in zip(pts, refs)]
            sm = resample_and_smooth_polyline(pts_xyz, max_step=12.0, xy_iters=2, z_iters=4)
            iterator.append((r, sm.tolist()))
    else:
        iterator = [(r, r.get("xy") or []) for r in roads]

    for r, xyz in iterator:
        if len(xyz) < 2:
            continue
        local_xyz = [(float(p[0]) - origin_e, float(p[1]) - origin_n,
                      float(p[2]) if len(p) >= 3 else 0.0) for p in xyz]
        ls = LineString(local_xyz)
        if ls.is_empty or ls.length <= 1e-4:
            continue
        tags = r.get("tags", {})
        lyr = classify_layer(tags)
        spec = compute_hk_road_spec(r)
        meta = {
            "osm_id": r.get("osm_id"),
            "layer": lyr,
            "highway": tags.get("highway", ""),
            "ref": tags.get("ref", ""),
            "name": tags.get("name", ""),
            "lanes": spec["lanes"],
            "width_m": spec["width_m"],
            "bridge": tags.get("bridge", ""),
            "tunnel": tags.get("tunnel", ""),
        }
        minx, miny, maxx, maxy = ls.bounds
        tx0 = int(math.floor(minx / tile_m))
        tx1 = int(math.floor(maxx / tile_m))
        ty0 = int(math.floor(miny / tile_m))
        ty1 = int(math.floor(maxy / tile_m))
        if tx0 == tx1 and ty0 == ty1:
            tiles[(tx0, ty0)].append({**meta, "coords": local_xyz, "len_m": float(ls.length)})
            continue
        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                cell = box(tx * tile_m, ty * tile_m, (tx + 1) * tile_m, (ty + 1) * tile_m)
                if not shapely.intersects(ls, cell):
                    continue
                clipped = shapely.intersection(ls, cell)
                # Interpolate exact 3D Z along the original line for boundary-cut vertices.
                orig_xy = [(p[0], p[1]) for p in local_xyz]
                orig_z = [p[2] for p in local_xyz]
                s_orig = [0.0]
                for k in range(1, len(orig_xy)):
                    dx = orig_xy[k][0] - orig_xy[k - 1][0]
                    dy = orig_xy[k][1] - orig_xy[k - 1][1]
                    s_orig.append(s_orig[-1] + math.hypot(dx, dy))
                ls_2d = LineString(orig_xy)
                for seg in iter_lines(clipped):
                    sc = []
                    for c in seg.coords:
                        from shapely.geometry import Point
                        proj_s = ls_2d.project(Point(c[0], c[1]))
                        # Linear interp of Z from s_orig
                        z_val = orig_z[-1]
                        for k in range(len(s_orig) - 1):
                            if s_orig[k] <= proj_s <= s_orig[k + 1]:
                                span_s = s_orig[k + 1] - s_orig[k]
                                t_u = 0.0 if span_s <= 1e-9 else (proj_s - s_orig[k]) / span_s
                                z_val = orig_z[k] + (orig_z[k + 1] - orig_z[k]) * t_u
                                break
                        sc.append((float(c[0]), float(c[1]), float(z_val)))
                    tiles[(tx, ty)].append({
                        **meta,
                        "coords": sc,
                        "len_m": float(seg.length),
                    })
    return tiles


def build_tiles(input_path=DEFAULT_INPUT, output_dir=DEFAULT_OUTPUT, *,
                origin_e=ORIGIN_E, origin_n=ORIGIN_N, tile_m=TILE_M,
                write_geojson_tiles=True, with_elevation=True):
    raw = json.loads(Path(input_path).read_text(encoding="utf-8"))
    roads = raw["roads"] if isinstance(raw, dict) and "roads" in raw else raw
    node_pieces = node_y = None
    if with_elevation:
        terrain = Terrain(MASTER / "hk_terrain_5m.npz")
        print(f"Solving smooth 3D elevations for {len(roads):,} roads...")
        node_pieces, node_y, _, _ = solve_smooth_elevations(roads, terrain)
    tiles = split_roads_into_tiles(
        roads, origin_e=origin_e, origin_n=origin_n, tile_m=tile_m,
        node_pieces=node_pieces, node_y=node_y,
    )

    dxf_dir = output_dir / "dxf"
    gj_dir = output_dir / "geojson"
    dxf_dir.mkdir(parents=True, exist_ok=True)
    if write_geojson_tiles:
        gj_dir.mkdir(parents=True, exist_ok=True)

    # Clear stale tile outputs so reruns stay consistent.
    for old in dxf_dir.glob("tile_*.dxf"):
        old.unlink()
    if write_geojson_tiles:
        for old in gj_dir.glob("tile_*.geojson"):
            old.unlink()

    grid_features = []
    index_rows = []
    total_segs = 0
    total_km = 0.0
    for tid, (tx, ty) in enumerate(sorted(tiles.keys()), start=1):
        feats = tiles[(tx, ty)]
        lx0, ly0 = tx * tile_m, ty * tile_m
        lx1, ly1 = lx0 + tile_m, ly0 + tile_m
        ex0, ey0 = lx0 + origin_e, ly0 + origin_n
        ex1, ey1 = lx1 + origin_e, ly1 + origin_n
        name = f"tile_e{int(ex0 // 1000)}_n{int(ey0 // 1000)}"
        seg_km = sum(f["len_m"] for f in feats) / 1000.0
        total_segs += len(feats)
        total_km += seg_km

        dxf_path = dxf_dir / f"{name}.dxf"
        write_dxf_r12(dxf_path, feats)
        gj_rel = None
        if write_geojson_tiles:
            gj_path = gj_dir / f"{name}.geojson"
            write_geojson(
                gj_path, feats, tile_id=tid,
                origin_en=(origin_e, origin_n),
                bbox_epsg2326=(ex0, ey0, ex1, ey1),
                bbox_local=(lx0, ly0, lx1, ly1),
            )
            gj_rel = f"geojson/{name}.geojson"

        row = {
            "id": tid,
            "tile_name": name,
            "grid_index": [tx, ty],
            "road_segments": len(feats),
            "total_km": round(seg_km, 3),
            "bbox_epsg2326": [ex0, ey0, ex1, ey1],
            "bbox_local": [lx0, ly0, lx1, ly1],
            "dxf": f"dxf/{name}.dxf",
            "geojson": gj_rel,
        }
        index_rows.append(row)
        grid_features.append({
            "type": "Feature",
            "properties": {k: row[k] for k in ("id", "tile_name", "road_segments", "total_km")},
            "geometry": mapping(box(lx0, ly0, lx1, ly1)),
        })

    (output_dir / "tiles_grid.geojson").write_text(
        json.dumps({"type": "FeatureCollection", "name": "hk_1km_grid", "features": grid_features}, ensure_ascii=False),
        encoding="utf-8",
    )
    summary = {
        "source": str(input_path),
        "origin_epsg2326": [origin_e, origin_n],
        "tile_size_m": tile_m,
        "input_roads": len(roads),
        "tile_count": len(index_rows),
        "total_clipped_segments": total_segs,
        "total_km": round(total_km, 2),
        "tiles": index_rows,
    }
    save(output_dir / "tiles_index.json", summary)
    return {k: v for k, v in summary.items() if k != "tiles"}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    p.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    p.add_argument("--origin-e", type=float, default=ORIGIN_E)
    p.add_argument("--origin-n", type=float, default=ORIGIN_N)
    p.add_argument("--tile-m", type=float, default=TILE_M)
    p.add_argument("--dxf-only", action="store_true")
    p.add_argument("--flat-2d", action="store_true", help="Skip 3D elevation solve (Z=0)")
    args = p.parse_args()
    summary = build_tiles(
        args.input, args.output,
        origin_e=args.origin_e, origin_n=args.origin_n, tile_m=args.tile_m,
        write_geojson_tiles=not args.dxf_only,
        with_elevation=not args.flat_2d,
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
