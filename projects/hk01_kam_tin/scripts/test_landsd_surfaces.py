"""Regression checks for continuous terrain replacement and source UV interpolation."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np
from PIL import Image
import shapely as geo
from shapely.geometry import box

from build_landsd_surfaces import (RoadHeightfield, clip_attributes, road_transition_coverage,
                                    road_triangle_mesh, triangle_mesh)
from kn5_test_writer import export_arrays
from package_hong_kong_map import ORIGIN, transform_region
from verify_track import scan, support
from verify_landsd_install import check_boundary_seams


class LandsDSurfaceTests(unittest.TestCase):
    def test_road_sliver_height_uses_exported_float32_positions(self):
        class Plane:
            def height(self, xy):
                return (xy[:, 0] - ORIGIN[0]) * .2

        xyz = np.array([[8750., 24.81522942, 1610.],
                        [8751.3386, 25.07731247, 1610.],
                        [8751.3376, 25.07730293, 1609.99988]])
        attributes = np.column_stack((xyz, np.zeros_like(xyz), xyz[:, [0, 2]]))
        mesh = road_triangle_mesh("1ROAD_sliver", attributes.reshape(1, 3, 8), Plane())
        points = mesh[1][mesh[2], :3].astype(float)
        normal = np.cross(points[:, 1] - points[:, 0], points[:, 2] - points[:, 0])
        slope = np.degrees(np.arccos(normal[:, 1] / np.linalg.norm(normal, axis=1)))
        self.assertLess(float(slope.max()), 25.)

    def test_transition_collar_moves_road_join_off_a_steep_terrain_face(self):
        class TerrainStep:
            x, y, cell = 0., 0., 5.

            def height(self, xy):
                return 2. * np.tanh((np.asarray(xy)[:, 0] - 10.) / 3.)

            grid = height

        terrain = TerrainStep()
        coverage = box(-10, -10, 10, 10)
        roads = box(-100, -3, 100, 3)
        extended = road_transition_coverage(coverage, roads, terrain)
        self.assertTrue(extended.covers(coverage))
        self.assertGreater(extended.bounds[2], 40.)
        line = geo.LineString([[-100, 0], [100, 0]])
        profile = RoadHeightfield([({}, line, 6.)], terrain, extended, roads)
        mask = geo.transform(geo.intersection(extended, roads), lambda xy: (xy - ORIGIN) * [1, -1])
        triangles = clip_attributes(profile.triangles, mask, inside=True)[:, :, :3]
        cross = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
        valid = np.linalg.norm(cross, axis=1) > 1e-8
        slopes = np.degrees(np.arccos(np.clip(cross[valid, 1] / np.linalg.norm(cross[valid], axis=1), -1., 1.)))
        self.assertLess(float(slopes.max()), 25.)

    def test_boundary_seams_detect_a_vertical_road_step(self):
        class FlatTerrain:
            def height(self, xy):
                return np.zeros(len(xy))

        triangles = self.triangles()[:, :, :3]
        mask = box(-10, -10, 10, 10)
        roads = box(ORIGIN[0] - 20, ORIGIN[1] - 2, ORIGIN[0] + 20, ORIGIN[1] + 2)
        baseline = check_boundary_seams(triangles, mask, roads, FlatTerrain())
        self.assertTrue(baseline["passed"])
        triangles[:, :, 1] = .1
        stepped = check_boundary_seams(triangles, mask, roads, FlatTerrain())
        self.assertFalse(stepped["passed"])
        self.assertEqual(stepped["failed_probes"], stepped["probes"])
        self.assertAlmostEqual(stepped["maximum_height_difference_m"], .1)

    def test_road_export_excludes_vertical_clipping_slivers(self):
        xyz = np.array([[0, 0, 0], [0, 2, 0], [2, 2, 0]], dtype=float)
        attributes = np.column_stack((xyz, np.tile([0, 0, 1], (3, 1)), np.zeros((3, 2))))
        mesh = triangle_mesh("1ROAD_source", attributes, "ASPHALT")
        self.assertEqual(len(mesh[2]), 0)

    def triangles(self):
        xyz = np.array([[-10, 0, -10], [-10, 0, 10], [10, 0, 10], [10, 0, -10]], dtype=float)
        attributes = np.column_stack((xyz, np.tile([0, 1, 0], (4, 1)), xyz[:, [0, 2]] / 10))
        return attributes[np.array([[0, 1, 2], [0, 2, 3]])]

    def test_clipping_partitions_road_without_gaps_and_preserves_uvs(self):
        triangles = self.triangles()
        mask = box(-3, -4, 3, 4)
        inside = clip_attributes(triangles, mask, inside=True)
        outside = clip_attributes(triangles, mask, inside=False)
        for result in (inside, outside):
            np.testing.assert_allclose(result[:, :, 6:8], result[:, :, [0, 2]] / 10, atol=1e-12)
            cross = np.cross(result[:, 1, :3] - result[:, 0, :3], result[:, 2, :3] - result[:, 0, :3])
            self.assertTrue((cross[:, 1] > 0).all())
        projected = geo.polygons(np.concatenate((inside, outside))[:, :, [0, 2]])
        self.assertAlmostEqual(float(geo.area(projected).sum()), 400.)
        self.assertAlmostEqual(float(geo.area(geo.union_all(projected))), 400.)
        self.assertAlmostEqual(float(geo.area(geo.union_all(geo.polygons(inside[:, :, [0, 2]])))), 48.)

    def test_surface_replacement_repositions_spawn_on_serialized_collision(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            texture = root / "grey.png"
            Image.new("RGB", (4, 4), (100, 100, 100)).save(texture)
            attributes = self.triangles().reshape(-1, 8).astype("<f4")
            faces = np.arange(len(attributes)).reshape(-1, 3)
            matrix = np.eye(4)
            matrix[3, 1] = .04
            controls = [(name, matrix.ravel()) for name in ("AC_PIT_0", "AC_START_0", "AC_HOTLAP_START_0")]
            source = root / "region.kn5"
            export_arrays(source, [("1ROAD_original", attributes, faces, "grey", False, True, 8000.)],
                          [("grey", texture.name)], [(texture.name, texture)], controls)
            new_triangles = clip_attributes(self.triangles(), box(-4, -5, 4, 5), inside=True)[:, :, :3]
            new_triangles[:, :, 1] = -1.
            detailed = {"affected_regions": {"test": "source"}, "mask": box(-4, -5, 4, 5),
                        "road_triangles": new_triangles}
            output = root / "cropped.kn5"
            result = transform_region({"id": "test", "model": source, "origin": ORIGIN.copy()}, output,
                                      True, detailed_surfaces=detailed)
            check = scan(output, require_spawns=False)
            self.assertTrue(check["passed"], check["errors"])
            self.assertEqual(result["replaced_surface_nodes"], 1)
            for name, spawn in result["spawn_checks"].items():
                self.assertAlmostEqual(spawn["position_m"][1], -.96, places=6)
                self.assertAlmostEqual(spawn["clearance_m"], .04, places=6)
                self.assertAlmostEqual(check["logical_nodes"][name]["matrix"][13], -.96, places=6)
                self.assertIsNotNone(support(spawn["position_m"], new_triangles))


if __name__ == "__main__":
    unittest.main()
