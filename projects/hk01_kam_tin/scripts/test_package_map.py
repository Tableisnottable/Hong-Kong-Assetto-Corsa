"""Regression checks for full-map road-outline rasterization."""
import unittest

from PIL import Image, ImageDraw
from shapely.geometry import box

from build_hong_kong_tracks import road_lines
from package_hong_kong_map import draw_map_roads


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


if __name__ == "__main__":
    unittest.main()
