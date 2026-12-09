"""Regression checks for whole-building replacement and game control retention."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np
from PIL import Image
from shapely.geometry import box, mapping

from build_official_buildings import select_replacements
from kn5_test_writer import export_arrays
from package_hong_kong_map import ORIGIN, transform_region
from verify_track import scan


class OfficialBuildingTests(unittest.TestCase):
    def test_complete_overlap_replaces_whole_osm_building(self):
        candidate = {"id": "native", "footprint": box(0, 0, 10, 10)}
        records = [{"geometry": mapping(box(1, 1, 9, 9))}]
        accepted, skipped, replaced = select_replacements([candidate], records, box(20, 20, 30, 30))
        self.assertEqual(accepted, [candidate])
        self.assertEqual(skipped, [])
        self.assertEqual(replaced, {0})

    def test_partial_overlap_keeps_complete_fallback(self):
        candidate = {"id": "native", "footprint": box(0, 0, 3, 3)}
        records = [{"geometry": mapping(box(0, 0, 10, 10))}]
        accepted, skipped, replaced = select_replacements([candidate], records, box(20, 20, 30, 30))
        self.assertEqual(accepted, [])
        self.assertEqual(skipped[0]["reason"], "partial_osm_building_overlap")
        self.assertEqual(replaced, set())

    def test_road_conflict_is_recorded(self):
        candidate = {"id": "native", "footprint": box(0, 0, 10, 10)}
        accepted, skipped, replaced = select_replacements([candidate], [], box(4, -1, 6, 11))
        self.assertEqual(accepted, [])
        self.assertEqual(skipped[0]["reason"], "road_alignment_needs_review")
        self.assertEqual(replaced, set())

    def test_visual_replacement_retains_physics_and_start_nodes(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            texture = root / "grey.png"
            Image.new("RGB", (4, 4), (173, 166, 146)).save(texture)
            xyz = np.array([[-10, 0, -10], [-10, 0, 10], [10, 0, 10], [10, 0, -10]], dtype=float)
            attributes = np.column_stack((xyz, np.tile([0, 1, 0], (4, 1)), np.zeros((4, 2)))).astype("<f4")
            faces = np.array([[0, 1, 2], [0, 2, 3]])
            meshes = [(name, attributes, faces, "grey", True, True, 8000.)
                      for name in ("1ROAD_test", "BLDG_0_0")]
            matrix = np.eye(4)
            matrix[3, 1] = .04
            controls = [(name, matrix.ravel()) for name in ("AC_PIT_0", "AC_START_0", "AC_HOTLAP_START_0")]
            source = root / "source.kn5"
            export_arrays(source, meshes, [("grey", texture.name)], [(texture.name, texture)], controls)
            row = {"id": "hk_full_test", "model": source, "origin": ORIGIN.copy()}
            baseline = root / "baseline.kn5"
            revised = root / "revised.kn5"
            transform_region(row, baseline, True)
            result = transform_region(row, revised, True, replace_buildings=True)
            old, new = (scan(path, require_spawns=False) for path in (baseline, revised))
            self.assertEqual(result["replaced_building_nodes"], 1)
            self.assertEqual(old["physical_mesh_hashes"], new["physical_mesh_hashes"])
            self.assertEqual(old["logical_nodes"], new["logical_nodes"])
            self.assertEqual(new["triangles"], 2)


if __name__ == "__main__":
    unittest.main()
