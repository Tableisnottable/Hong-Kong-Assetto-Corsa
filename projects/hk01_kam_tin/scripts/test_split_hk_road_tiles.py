"""Unit tests for the pure-Python 1 km HK road tile splitter."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from split_hk_road_tiles import (
    ORIGIN_E,
    ORIGIN_N,
    classify_layer,
    split_roads_into_tiles,
    write_dxf_r12,
)


class TestSplitHkRoadTiles(unittest.TestCase):
    def test_cross_tile_clip_and_origin_translation(self):
        # Straight road spanning x = 834800..835200 (crosses local x = 0 between two 1 km tiles)
        roads = [{
            "osm_id": 123,
            "xy": [[834800.0, 819200.0], [835200.0, 819200.0]],
            "tags": {"highway": "trunk", "name": "Test Highway"},
            "width_m": 10.0,
        }]
        tiles = split_roads_into_tiles(roads, origin_e=ORIGIN_E, origin_n=ORIGIN_N, tile_m=1000.0)
        self.assertEqual(sorted(tiles.keys()), [(-1, 0), (0, 0)])
        self.assertAlmostEqual(tiles[(-1, 0)][0]["len_m"], 200.0, places=3)
        self.assertAlmostEqual(tiles[(0, 0)][0]["len_m"], 200.0, places=3)
        # Check exact translated coords in eastern tile (0, 0): 0..200, 200
        coords_e = tiles[(0, 0)][0]["coords"]
        self.assertAlmostEqual(coords_e[0][0], 0.0, places=3)
        self.assertAlmostEqual(coords_e[-1][0], 200.0, places=3)
        self.assertAlmostEqual(coords_e[0][1], 200.0, places=3)

    def test_classify_layer_precedence(self):
        self.assertEqual(classify_layer({"tunnel": "yes", "highway": "trunk"}), "TUNNEL")
        self.assertEqual(classify_layer({"bridge": "viaduct", "highway": "primary"}), "BRIDGE")
        self.assertEqual(classify_layer({"highway": "motorway_link"}), "HIGHWAY")
        self.assertEqual(classify_layer({"highway": "primary"}), "PRIMARY")
        self.assertEqual(classify_layer({"highway": "secondary"}), "SECONDARY")
        self.assertEqual(classify_layer({"highway": "residential"}), "LOCAL")
        self.assertEqual(classify_layer({"highway": "service"}), "SERVICE")

    def test_write_dxf_r12_structure(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "tile_test.dxf"
            write_dxf_r12(p, [{
                "layer": "HIGHWAY",
                "coords": [(0.0, 0.0, 12.5), (100.0, 50.0, 15.25)],
            }])
            txt = p.read_text(encoding="ascii")
            self.assertIn("AC1009", txt)
            self.assertIn("HIGHWAY", txt)
            self.assertIn("POLYLINE", txt)
            self.assertIn("VERTEX", txt)
            self.assertIn("12.500", txt)
            self.assertIn("15.250", txt)
            self.assertIn("SEQEND", txt)
            self.assertTrue(txt.strip().endswith("EOF"))


if __name__ == "__main__":
    unittest.main()
