"""Unit tests for lossless BC1 DDS mip-chain trimming and KN5 optimization."""
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest

import numpy as np
from PIL import Image

from kn5_test_writer import export_arrays
from optimize_track_package import DDS_HEADER_SIZE, bc1_level_bytes, optimize_kn5, trim_bc1_dds
from prepare_route_scenery import dds_mips
from verify_track import scan


def make_bc1_dds(width, height):
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "tex.dds"
        Image.new("RGB", (width, height), (120, 140, 160)).save(path.with_suffix(".png"))
        dds_mips(Image.new("RGB", (width, height), (120, 140, 160)), path)
        return path.read_bytes()


class OptimizeTrackTests(unittest.TestCase):
    def test_trim_bc1_dds_square_and_nonsquare(self):
        for w, h, cap, exp_w, exp_h in (
            (1024, 1024, 256, 256, 256),
            (1024, 1024, 512, 512, 512),
            (512, 1024, 256, 128, 256),
            (256, 1024, 256, 64, 256),
            (1024, 256, 256, 256, 64),
            (256, 256, 256, 256, 256),
        ):
            raw = make_bc1_dds(w, h)
            trimmed, did = trim_bc1_dds(raw, cap)
            if max(w, h) <= cap:
                self.assertFalse(did)
                self.assertEqual(trimmed, raw)
                continue
            self.assertTrue(did)
            self.assertLess(len(trimmed), len(raw))
            self.assertEqual(trimmed[:4], b"DDS ")
            self.assertEqual(trimmed[84:88], b"DXT1")
            nh, nw = struct.unpack_from("<II", trimmed, 12)
            mips = struct.unpack_from("<I", trimmed, 28)[0]
            self.assertEqual((nw, nh), (exp_w, exp_h))
            cw, ch, total = nw, nh, 0
            for _ in range(mips):
                total += bc1_level_bytes(cw, ch)
                cw = max(1, cw // 2)
                ch = max(1, ch // 2)
            self.assertEqual(DDS_HEADER_SIZE + total, len(trimmed))

    def test_trim_leaves_png_untouched(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "a.png"
            Image.new("RGB", (64, 64), (10, 20, 30)).save(p)
            raw = p.read_bytes()
            out, did = trim_bc1_dds(raw, 16)
            self.assertFalse(did)
            self.assertEqual(out, raw)

    def test_optimize_kn5_caps_hero_and_regular_and_lods(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            hero = root / "hero.dds"
            reg = root / "reg.dds"
            dds_mips(Image.new("RGB", (2048, 1024), (200, 100, 50)), hero)
            dds_mips(Image.new("RGB", (1024, 1024), (80, 90, 100)), reg)
            verts = np.array([
                [0, 0, 0, 0, 1, 0, 0, 0],
                [1, 0, 0, 0, 1, 0, 1, 0],
                [0, 0, 1, 0, 1, 0, 0, 1],
            ], dtype="<f4")
            faces = np.array([[0, 1, 2]], dtype=np.int32)
            src = root / "src.kn5"
            dst = root / "dst.kn5"
            export_arrays(
                src,
                [
                    ("GOV_HERO", verts, faces, "M_HERO", False, True, 2500.0),
                    ("FALLBACK_TEST", verts, faces, "M_REG", False, True, 8000.0),
                ],
                [("M_HERO", "hero.dds"), ("M_REG", "reg.dds")],
                [("hero.dds", hero), ("reg.dds", reg)],
                [],
                root_name="TEST",
            )
            res = optimize_kn5(
                src, dst,
                max_dim=256,
                hero_max_dim=1024,
                lod_caps=[("GOV_", 1500.0), ("FALLBACK_", 2500.0)],
            )
            self.assertEqual(res["trimmed"], 2)
            self.assertEqual(res["lods_capped"], 2)
            self.assertLess(res["tex_after_bytes"], res["tex_before_bytes"] * 0.25)
            ck = scan(dst, require_spawns=False)
            self.assertTrue(ck["passed"], ck["errors"])
            self.assertEqual(ck["triangles"], 2)


if __name__ == "__main__":
    unittest.main()
