"""Optimize a packaged hk_full_hong_kong track for fast loading and 8 GB VRAM.

Performs lossless BC1 (DXT1) DDS mip-chain trimming directly inside packaged
KN5 files without modifying the full-resolution source builds under gis/.
"""
import argparse
import configparser
import io
import json
from pathlib import Path
import shutil
import struct
import subprocess
from tempfile import TemporaryDirectory

from collect_build_data import ROOT, digest
from package_hong_kong_map import TRACK, publish, verify_manifest
from research_quality_sources import save
from verify_track import scan


DDS_HEADER_SIZE = 128
DDSD_MIPMAPCOUNT = 0x20000
DDSCAPS_COMPLEX = 0x8
DDSCAPS_MIPMAP = 0x400000


def bc1_level_bytes(width, height):
    return max(1, (width + 3) // 4) * max(1, (height + 3) // 4) * 8


def trim_bc1_dds(data, max_dim):
    """Drop leading mip levels from a BC1 DDS until max(w, h) <= max_dim."""
    if len(data) < DDS_HEADER_SIZE or data[:4] != b"DDS " or data[84:88] != b"DXT1":
        return data, False
    dw_size, flags, height, width, _pitch, depth, mip_count = struct.unpack_from("<7I", data, 4)
    if dw_size != 124 or mip_count <= 1 or max(width, height) <= max_dim:
        return data, False

    cur_w, cur_h, cur_m = width, height, mip_count
    expected = 0
    for _ in range(mip_count):
        expected += bc1_level_bytes(cur_w, cur_h)
        cur_w = max(1, cur_w // 2)
        cur_h = max(1, cur_h // 2)
    if DDS_HEADER_SIZE + expected != len(data):
        return data, False

    cur_w, cur_h, cur_m = width, height, mip_count
    skip = 0
    while max(cur_w, cur_h) > max_dim and cur_m > 1 and (cur_w > 4 or cur_h > 4):
        skip += bc1_level_bytes(cur_w, cur_h)
        cur_w = max(1, cur_w // 2)
        cur_h = max(1, cur_h // 2)
        cur_m -= 1
    if skip == 0:
        return data, False

    header = bytearray(data[:DDS_HEADER_SIZE])
    new_linear = bc1_level_bytes(cur_w, cur_h)
    new_flags = (flags | DDSD_MIPMAPCOUNT) if cur_m > 1 else (flags & ~DDSD_MIPMAPCOUNT)
    struct.pack_into("<I", header, 8, new_flags)
    struct.pack_into("<I", header, 12, cur_h)
    struct.pack_into("<I", header, 16, cur_w)
    struct.pack_into("<I", header, 20, new_linear)
    struct.pack_into("<I", header, 28, cur_m)
    caps = struct.unpack_from("<I", header, 108)[0]
    if cur_m <= 1:
        caps &= ~(DDSCAPS_COMPLEX | DDSCAPS_MIPMAP)
    struct.pack_into("<I", header, 108, caps)
    out = bytes(header) + data[DDS_HEADER_SIZE + skip:]
    # Verify output chain integrity.
    check_w, check_h, check_len = cur_w, cur_h, 0
    for _ in range(cur_m):
        check_len += bc1_level_bytes(check_w, check_h)
        check_w = max(1, check_w // 2)
        check_h = max(1, check_h // 2)
    if DDS_HEADER_SIZE + check_len != len(out):
        raise ValueError(f"Trimmed BC1 DDS length mismatch: {len(out)} != {DDS_HEADER_SIZE + check_len}")
    return out, True


def _read_u32(f):
    return struct.unpack("<I", f.read(4))[0]


def _read_str(f):
    n = _read_u32(f)
    if n > 1_000_000:
        raise ValueError("Implausible KN5 string length")
    return f.read(n)


def optimize_kn5(src_path, dst_path, *, max_dim, hero_max_dim=None, lod_caps=None):
    """Stream-rewrite a KN5, trimming BC1 DDS textures and optionally capping mesh LOD_OUT.

    When hero_max_dim is provided, textures currently >= 2048 px on their longest edge
    are capped to hero_max_dim instead of max_dim (preserving sharper spawn-area atlases).
    lod_caps maps node-name substring -> maximum lodout metres.
    """
    raw = Path(src_path).read_bytes()
    buf = io.BytesIO(raw)
    out = io.BytesIO()

    magic = buf.read(6)
    if magic != b"sc6969":
        raise ValueError(f"Invalid KN5 header: {src_path}")
    out.write(magic)
    ver = _read_u32(buf)
    out.write(struct.pack("<I", ver))
    if ver > 5:
        out.write(buf.read(4))

    ntex = _read_u32(buf)
    out.write(struct.pack("<I", ntex))
    tex_orig = tex_new = trimmed = 0
    for _ in range(ntex):
        active_b = buf.read(4)
        name_b = _read_str(buf)
        length = _read_u32(buf)
        tdata = buf.read(length)
        tex_orig += length
        target_cap = max_dim
        if hero_max_dim is not None and length >= DDS_HEADER_SIZE and tdata[:4] == b"DDS ":
            h, w = struct.unpack_from("<II", tdata, 12)
            if max(w, h) >= 2048:
                target_cap = hero_max_dim
        new_data, did = trim_bc1_dds(tdata, target_cap)
        if did:
            trimmed += 1
        tex_new += len(new_data)
        out.write(active_b)
        out.write(struct.pack("<I", len(name_b)) + name_b)
        out.write(struct.pack("<I", len(new_data)) + new_data)

    # Copy materials + geometry byte-for-byte, optionally lowering lodout on static meshes.
    if not lod_caps:
        out.write(buf.read())
        dst_path.write_bytes(out.getvalue())
        return {
            "textures": ntex, "trimmed": trimmed,
            "tex_before_bytes": tex_orig, "tex_after_bytes": tex_new,
            "file_before_bytes": len(raw), "file_after_bytes": out.tell(),
            "lods_capped": 0,
        }

    tail = bytearray(buf.read())
    tbuf = io.BytesIO(tail)
    nmat = _read_u32(tbuf)
    for _ in range(nmat):
        _read_str(tbuf)
        _read_str(tbuf)
        tbuf.seek(6, 1)
        for _p in range(_read_u32(tbuf)):
            _read_str(tbuf)
            tbuf.seek(40, 1)
        for _m in range(_read_u32(tbuf)):
            _read_str(tbuf)
            tbuf.seek(4, 1)
            _read_str(tbuf)

    lods_capped = 0

    def walk():
        nonlocal lods_capped
        kind = _read_u32(tbuf)
        name_b = _read_str(tbuf)
        nch = _read_u32(tbuf)
        tbuf.seek(1, 1)
        if kind == 1:
            tbuf.seek(64, 1)
        elif kind == 2:
            tbuf.seek(3, 1)
            vc = _read_u32(tbuf)
            tbuf.seek(vc * 44, 1)
            ic = _read_u32(tbuf)
            tbuf.seek(ic * 2, 1)
            tbuf.seek(8, 1)  # mat_id, layer
            lodin_pos = tbuf.tell()
            lodin, lodout = struct.unpack_from("<ff", tail, lodin_pos)
            tbuf.seek(8 + 17, 1)
            nm = name_b.decode("utf-8", errors="ignore")
            for substr, cap_m in lod_caps:
                if substr in nm:
                    if lodout > cap_m:
                        struct.pack_into("<f", tail, lodin_pos + 4, float(cap_m))
                        lods_capped += 1
                    break
        elif kind == 3:
            # Skinned mesh - shouldn't appear in static track KN5s.
            raise ValueError(f"Unsupported skinned mesh node in track KN5: {name_b!r}")
        for _c in range(nch):
            walk()

    walk()
    if tbuf.tell() != len(tail):
        raise ValueError(f"Trailing bytes after KN5 node walk in {src_path.name}: {len(tail) - tbuf.tell()}")
    out.write(tail)
    dst_path.write_bytes(out.getvalue())
    return {
        "textures": ntex, "trimmed": trimmed,
        "tex_before_bytes": tex_orig, "tex_after_bytes": tex_new,
        "file_before_bytes": len(raw), "file_after_bytes": out.tell(),
        "lods_capped": lods_capped,
    }


def write_layouts(staged, *, official_max, scenery_max):
    """Add clean AC multi-layout entries (full + fast) without duplicating KN5 files.

    full: all 139 optimized models (16K minimap, mip-dropped textures).
    fast: 131 models omitting the 8 scanned LandsD scenery clusters and using a
          4096x4096 minimap (~67 MB RGBA vs ~1.07 GB VRAM) for fastest load / 60 FPS.
    """
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = 400_000_000

    base_ini = (staged / "models.ini").read_text(encoding="utf-8")
    cp = configparser.ConfigParser()
    cp.optionxform = str
    cp.read_string(base_ini)
    all_files = [cp[s]["FILE"] for s in cp.sections()]
    fast_files = [fn for fn in all_files if not fn.startswith("landsd_scenery_cluster_")]

    def write_ini(path, files):
        lines = []
        for idx, fn in enumerate(files):
            lines.extend([f"[MODEL_{idx}]", f"FILE={fn}", "POSITION=0,0,0", "ROTATION=0,0,0", ""])
        path.write_text("\n".join(lines), encoding="utf-8")

    def copy_layout_static(layout_name, map_size=None):
        dst = staged / layout_name
        dst.mkdir(parents=True, exist_ok=True)
        for sub in ("data", "ai"):
            src_sub = staged / sub
            dst_sub = dst / sub
            if src_sub.is_dir():
                if dst_sub.exists():
                    shutil.rmtree(dst_sub)
                shutil.copytree(src_sub, dst_sub)
        src_map = staged / "map.png"
        if src_map.is_file():
            if map_size is None:
                shutil.copy2(src_map, dst / "map.png")
            else:
                with Image.open(src_map) as im:
                    im.resize((map_size, map_size), Image.Resampling.LANCZOS).save(dst / "map.png")
                map_ini = dst / "data/map.ini"
                if map_ini.is_file():
                    text = map_ini.read_text(encoding="utf-8")
                    orig_size = 16384.0
                    orig_scale = None
                    for ln in text.splitlines():
                        if ln.startswith("WIDTH="):
                            orig_size = float(ln.split("=", 1)[1])
                        elif ln.startswith("SCALE_FACTOR="):
                            orig_scale = float(ln.split("=", 1)[1])
                    new_scale = (orig_scale * (orig_size / map_size)) if orig_scale else 14.6484375
                    out_lines = []
                    for ln in text.splitlines():
                        if ln.startswith(("WIDTH=", "HEIGHT=", "MAX_SIZE=")):
                            out_lines.append(f"{ln.split('=', 1)[0]}={map_size}")
                        elif ln.startswith("SCALE_FACTOR="):
                            out_lines.append(f"SCALE_FACTOR={new_scale}")
                        else:
                            out_lines.append(ln)
                    map_ini.write_text("\n".join(out_lines) + "\n", encoding="utf-8")

    def copy_ui(layout_name, ui_dict):
        ui_dir = staged / "ui" / layout_name
        ui_dir.mkdir(parents=True, exist_ok=True)
        for asset in ("preview.png", "outline.png"):
            if (staged / "ui" / asset).is_file():
                shutil.copy2(staged / "ui" / asset, ui_dir / asset)
        save(ui_dir / "ui_track.json", ui_dict)

    base_ui = json.loads((staged / "ui/ui_track.json").read_text(encoding="utf-8"))
    opt_tag = f"-opt-off{official_max}-scen{scenery_max}"

    write_ini(staged / "models_full.ini", all_files)
    copy_layout_static("full", map_size=None)
    copy_ui("full", base_ui | {
        "name": "Hong Kong 1:1 - Full Territory (Optimized)",
        "version": base_ui["version"] + opt_tag,
        "description": (
            f"All {len(all_files)} models with lossless BC1 mip-chain trimming "
            f"(official buildings max {official_max} px, hero near-start 1024 px, "
            f"scenery max {scenery_max} px) and tighter LOD_OUT culling."
        ),
    })

    write_ini(staged / "models_fast.ini", fast_files)
    copy_layout_static("fast", map_size=4096)
    copy_ui("fast", base_ui | {
        "name": "Hong Kong 1:1 - Fast Load (No Scanned Scenery)",
        "version": base_ui["version"] + opt_tag + "-fast",
        "description": (
            f"Fast-load layout ({len(fast_files)} models: 55 regional + 53 LandsD surfaces "
            "+ 12 flyovers + 11 official buildings; omits the 8 heavy scanned LandsD scenery clusters) "
            "with a 4096x4096 minimap (~67 MB GPU vs ~1.07 GB at 16K) for quick loading and high FPS."
        ),
    })
    return len(all_files), len(fast_files)


def run(source, output, *, official_max, official_hero_max, scenery_max, add_fast_layout=True,
        apply_lod_caps=True, skip_scan=False):
    manifest = verify_manifest(source)
    output.mkdir(parents=True, exist_ok=True)
    official_lods = [("GOV_", 1500.0), ("FALLBACK_", 2500.0)] if apply_lod_caps else None
    scenery_lods = [
        ("VEGETATION_TB", 450.0),
        ("GENERIC", 550.0),
        ("INFRASTRUCTURE_TB", 1000.0),
        ("INFRASTRUCTURE", 1200.0),
    ] if apply_lod_caps else None

    stats = []
    for rel in sorted(manifest["files"]):
        if rel == "hk_full_manifest.json":
            continue
        src_p = source / rel
        dst_p = output / rel
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        if rel.endswith(".kn5") and "official" in rel:
            res = optimize_kn5(src_p, dst_p, max_dim=official_max,
                               hero_max_dim=official_hero_max, lod_caps=official_lods)
            if not skip_scan:
                ck = scan(dst_p, require_spawns=False)
                if not ck["passed"]:
                    raise ValueError(f"Optimized KN5 failed scan: {rel}: {ck['errors']}")
            stats.append({"file": rel, "role": "official"} | res)
            print(f"Optimized {rel}: {res['file_before_bytes']/1e6:.1f} -> {res['file_after_bytes']/1e6:.1f} MB "
                  f"(tex {res['tex_before_bytes']/1e6:.1f} -> {res['tex_after_bytes']/1e6:.1f} MB, "
                  f"trimmed={res['trimmed']}, lods={res['lods_capped']})", flush=True)
        elif rel.endswith(".kn5") and rel.startswith("landsd_scenery_"):
            res = optimize_kn5(src_p, dst_p, max_dim=scenery_max, lod_caps=scenery_lods)
            if not skip_scan:
                ck = scan(dst_p, require_spawns=False)
                if not ck["passed"]:
                    raise ValueError(f"Optimized KN5 failed scan: {rel}: {ck['errors']}")
            stats.append({"file": rel, "role": "scenery"} | res)
            print(f"Optimized {rel}: {res['file_before_bytes']/1e6:.1f} -> {res['file_after_bytes']/1e6:.1f} MB "
                  f"(tex {res['tex_before_bytes']/1e6:.1f} -> {res['tex_after_bytes']/1e6:.1f} MB, "
                  f"trimmed={res['trimmed']}, lods={res['lods_capped']})", flush=True)
        else:
            shutil.copy2(src_p, dst_p)

    full_count, fast_count = (write_layouts(output, official_max=official_max, scenery_max=scenery_max)
                              if add_fast_layout else (0, 0))
    ui_path = output / "ui/ui_track.json"
    ui = json.loads(ui_path.read_text(encoding="utf-8"))
    ui["version"] = ui["version"] + f"-opt-off{official_max}-scen{scenery_max}"
    save(ui_path, ui)

    total_before = sum(s["file_before_bytes"] for s in stats)
    total_after = sum(s["file_after_bytes"] for s in stats)
    tex_before = sum(s["tex_before_bytes"] for s in stats)
    tex_after = sum(s["tex_after_bytes"] for s in stats)
    opt_report = {
        "official_max_px": official_max,
        "official_hero_max_px": official_hero_max,
        "scenery_max_px": scenery_max,
        "apply_lod_caps": apply_lod_caps,
        "full_layout_models": full_count,
        "fast_layout_models": fast_count,
        "optimized_kn5_count": len(stats),
        "bytes_before": total_before,
        "bytes_after": total_after,
        "tex_bytes_before": tex_before,
        "tex_bytes_after": tex_after,
        "files": stats,
    }
    save(output / "optimization_report.json", opt_report)
    save(output / "hk_full_manifest.json", {"track": TRACK, "files": {
        p.relative_to(output).as_posix(): digest(p) for p in sorted(output.rglob("*"))
        if p.is_file() and p.name != "hk_full_manifest.json"}})
    verify_manifest(output)
    return opt_report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path,
                        default=ROOT / "release_hong_kong_map/content/tracks" / TRACK)
    parser.add_argument("--output", type=Path,
                        default=ROOT / "release_hong_kong_map_opt/content/tracks" / TRACK)
    parser.add_argument("--install-root", type=Path, help="Assetto Corsa root to install into")
    parser.add_argument("--official-max", type=int, default=256)
    parser.add_argument("--official-hero-max", type=int, default=1024)
    parser.add_argument("--scenery-max", type=int, default=256)
    parser.add_argument("--no-lod-caps", action="store_true")
    parser.add_argument("--no-fast-layout", action="store_true")
    parser.add_argument("--skip-scan", action="store_true")
    args = parser.parse_args()
    if args.install_root:
        if not (args.install_root / "acs.exe").is_file() or not (args.install_root / "content/tracks").is_dir():
            parser.error("The game folder needs acs.exe and content/tracks")
        running = subprocess.check_output(["tasklist", "/FO", "CSV", "/NH"], text=True)
        if '"acs.exe"' in running.lower() or '"acs_x86.exe"' in running.lower():
            parser.error("Close Assetto Corsa before installing")
    if args.source.resolve() == args.output.resolve():
        parser.error("Choose a separate output directory")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent, prefix=".hk_opt_") as tmp:
        staged = Path(tmp) / TRACK
        report = run(args.source, staged,
                     official_max=args.official_max,
                     official_hero_max=args.official_hero_max,
                     scenery_max=args.scenery_max,
                     add_fast_layout=not args.no_fast_layout,
                     apply_lod_caps=not args.no_lod_caps,
                     skip_scan=args.skip_scan)
        publish(staged, args.output)
    if args.install_root:
        publish(args.output, args.install_root / "content/tracks" / TRACK)
    print(json.dumps({k: v for k, v in report.items() if k != "files"}, indent=2))


if __name__ == "__main__":
    main()
