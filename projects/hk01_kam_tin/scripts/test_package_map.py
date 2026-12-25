"""Regression checks for full-map road-outline rasterization and flyover gating."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np
from PIL import Image, ImageDraw
from shapely.geometry import box

from build_hong_kong_tracks import road_lines
from collect_build_data import digest
from kn5_test_writer import export_arrays
from package_hong_kong_map import ORIGIN, draw_map_roads, flyover_inputs
from research_quality_sources import save


class PackageMapTests(unittest.TestCase):
    def test_territory_scale_preserves_thin_roads_and_omits_unbuilt_links(self):
        image = Image.new("RGBA", (2048, 2048))
        draw = ImageDraw.Draw(image)
        roads = [
            {"xy": [(1000, 500), (1200, 500)], "width_m": 5.,
             "access_state": "public_candidate", "grade_review_required": False},
            {"xy": [(1000, 900), (1200, 900)], "width_m": 7.,
             "access_state": "public_candidate", "grade_review_required": True},
            {"xy": [(1000, 1200), (1200, 1200)], "width_m": 5.,
             "access_state": "restricted_review", "grade_review_required": False},
        ]
        region = box(0, 0, 60000, 60000)
        lines, _ = road_lines(roads, region)

        draw_map_roads(draw, lines, region, 0, 60000, 60000 / 2048)

        self.assertEqual(image.getchannel("A").getbbox(), (34, 2030, 41, 2031))

    def test_flyover_inputs_requires_matching_terrain_clearance(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            flyover = root / "flyover"
            surfaces = root / "surfaces"
            flyover.mkdir()
            surfaces.mkdir()
            tex = flyover / "asphalt.png"
            Image.new("RGB", (4, 4), (90, 90, 90)).save(tex)
            attrs = np.zeros((3, 8), dtype="<f4")
            attrs[:, :3] = [[0., 0., 0.], [0., 0., 4.], [4., 0., 0.]]
            attrs[:, 4] = 1.
            model = flyover / "deck.kn5"
            export_arrays(model, [("1ROAD_DECK", attrs, np.array([[0, 1, 2]], dtype=np.int32),
                                   "ASPHALT", False, True, 8000.)],
                          [("ASPHALT", tex.name)], [(tex.name, tex)], [], root_name="DECK")
            save(flyover / "review.json", {"model": model.name, "sha256": digest(model),
                                           "origin_epsg2326": ORIGIN.tolist(), "carriageways": []})
            save(flyover / "hk_full_manifest.json", {"track": "flyover", "files": {
                p.name: digest(p) for p in flyover.iterdir() if p.is_file()}})
            with self.assertRaises(ValueError):
                flyover_inputs(flyover, surfaces)
            save(surfaces / "argyle_deck_clearance.json", {"deck_manifest_sha256": "stale"})
            with self.assertRaises(ValueError):
                flyover_inputs(flyover, surfaces)
            save(surfaces / "argyle_deck_clearance.json",
                 {"deck_manifest_sha256": digest(flyover / "hk_full_manifest.json")})
            checked = flyover_inputs(flyover, surfaces)
            self.assertEqual(checked["triangles"], 1)


if __name__ == "__main__":
    unittest.main()
