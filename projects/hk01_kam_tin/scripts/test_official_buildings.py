"""Regression checks for whole-building replacement and game control retention."""
from pathlib import Path
import json
from tempfile import TemporaryDirectory
import unittest

import numpy as np
from PIL import Image
from shapely.geometry import box, mapping

from build_hong_kong_tracks import as_mesh
from build_official_buildings import (IMPORT_ORIGIN, _reusable_from_previous,
                                      projected_building_footprint,
                                      select_replacements, source_buildings, textured_attributes)
from authored_vegetation import canopy_peaks, tree_variant
from kn5_test_writer import export_arrays
from package_hong_kong_map import ORIGIN, transform_region, write_models_ini
from verify_track import scan


class OfficialBuildingTests(unittest.TestCase):
    def test_source_trees_are_spaced_and_exclude_roads_and_roofs(self):
        points = np.array([[x, y, z] for x in range(-12, 13) for y in range(-12, 13)
                           for z in (8., 8.4, 8.8)])
        import shapely as geo
        forbidden = geo.union_all([geo.box(-2, -20, 2, 20).buffer(1.),
                                   geo.box(6, 6, 10, 10)])
        rows = canopy_peaks(points, lambda xy: np.zeros(len(xy)), forbidden)
        self.assertTrue(rows)
        self.assertTrue(all(4. <= row["height_m"] <= 40. for row in rows))
        self.assertTrue(all(abs(row["xy"][0]) > 3. for row in rows))
        self.assertTrue(all(not forbidden.covers(geo.Point(row["xy"]))
                            for row in rows))
        self.assertTrue(all(np.linalg.norm(np.asarray(a["xy"])-b["xy"]) >= 5.
                            for i, a in enumerate(rows) for b in rows[i+1:]))
        leaf, bark = tree_variant(12, sprays=12)
        self.assertEqual(leaf[1].shape[1], 3)
        self.assertEqual(bark[1].shape[1], 3)
        self.assertGreater(leaf[0][:, 2].max(), .85)
        self.assertGreater(bark[0][:, 2].max(), .7)

    def test_projected_geometry_preserves_open_courtyard(self):
        triangles = []
        for x0, y0, x1, y1 in ((0, 0, 2, 10), (8, 0, 10, 10), (2, 8, 8, 10)):
            corners = np.array([[x0, y0, 5], [x1, y0, 5], [x1, y1, 5], [x0, y1, 5]])
            triangles.extend(corners[np.array([[0, 1, 2], [0, 2, 3]])])
        footprint = projected_building_footprint(triangles)
        self.assertAlmostEqual(footprint.area, 52.)
        self.assertEqual(footprint.intersection(box(3, 0, 7, 7)).area, 0.)
        candidate = {"id": "courtyard", "footprint": footprint}
        accepted, skipped, replaced = select_replacements([candidate], [], box(3, 0, 7, 7))
        self.assertEqual(accepted, [candidate])
        self.assertEqual(skipped, [])

    def source_fixture(self, directory, textured):
        directory.mkdir(parents=True)
        positions = np.array([[0, 0, 0], [4, 0, 0], [0, 0, -4], [0, 5, 0]], dtype="<f4")
        uv = np.array([[0, 0], [1, 0], [0, 1], [1, 1]], dtype="<f4")
        indices = np.array([0, 1, 2, 0, 3, 1], dtype="<u2")
        payload = positions.tobytes() + uv.tobytes() + indices.tobytes()
        (directory / "model.bin").write_bytes(payload)
        Image.new("RGB", (8, 8), (120, 90, 60)).save(directory / "facade.png")
        material = {"baseColorTexture": {"index": 0}} if textured else {"baseColorFactor": [.8, .8, .8, 1.]}
        document = {
            "asset": {"version": "2.0"}, "buffers": [{"uri": "model.bin", "byteLength": len(payload)}],
            "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": 48},
                            {"buffer": 0, "byteOffset": 48, "byteLength": 32},
                            {"buffer": 0, "byteOffset": 80, "byteLength": 12}],
            "accessors": [{"bufferView": 0, "componentType": 5126, "count": 4, "type": "VEC3"},
                          {"bufferView": 1, "componentType": 5126, "count": 4, "type": "VEC2"},
                          {"bufferView": 2, "componentType": 5123, "count": 6, "type": "SCALAR"}],
            "images": [{"uri": "facade.png"}], "textures": [{"source": 0}],
            "materials": [{"pbrMetallicRoughness": material}],
            "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "TEXCOORD_0": 1},
                                         "indices": 2, "material": 0}]}],
            "nodes": [{"mesh": 0, "translation": [IMPORT_ORIGIN[0], 0, -IMPORT_ORIGIN[1]]}],
            "scenes": [{"nodes": [0]}], "scene": 0,
        }
        path = directory / "B1234567890.gltf"
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def test_textured_source_takes_precedence_over_clean_copy(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            clean = root / "clean"
            textured = root / "textured"
            self.source_fixture(clean / "nontextured_models_test/BUILDING/B1234567890", False)
            self.source_fixture(textured / "sheet/BUILDING/B1234567890", True)
            regions = [{"id": "test", "bounds": [825990, 832990, 826010, 833010]}]
            grouped, skipped, count = source_buildings([clean], regions, [textured])
            self.assertEqual(count, 2)
            self.assertEqual(skipped, [])
            self.assertEqual(len(grouped["test"]), 1)
            candidate = grouped["test"][0]
            self.assertEqual(candidate["parts"][0]["color"], [1., 1., 1., 1.])
            self.assertIn("facade.png", candidate["source_hashes"])

    def test_missing_texture_uses_intact_clean_model(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            clean = root / "clean"
            textured = root / "textured"
            self.source_fixture(clean / "nontextured_models_test/BUILDING/B1234567890", False)
            path = self.source_fixture(textured / "sheet/BUILDING/B1234567890", True)
            (path.parent / "facade.png").unlink()
            regions = [{"id": "test", "bounds": [825990, 832990, 826010, 833010]}]
            grouped, skipped, _ = source_buildings([clean], regions, [textured])
            self.assertEqual(len(grouped["test"]), 1)
            self.assertNotIn("parts", grouped["test"][0])
            self.assertEqual(skipped[0]["reason"], "missing_or_unsupported_source_material")

    def test_model_list_uses_assetto_corsa_ini_delimiters(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "models.ini"
            write_models_ini(path, ("region.kn5", "official buildings.kn5"))
            self.assertEqual(
                path.read_text(encoding="utf-8"),
                "[MODEL_0]\nFILE=region.kn5\nPOSITION=0,0,0\nROTATION=0,0,0\n\n"
                "[MODEL_1]\nFILE=official buildings.kn5\nPOSITION=0,0,0\nROTATION=0,0,0\n\n",
            )

    def test_textured_triangle_uses_full_map_metres_and_kn5_uvs(self):
        vertices = np.array([[100, 200, 3], [100, 202, 3], [103, 200, 3]])
        part = {"vertices": vertices + np.r_[ORIGIN, 0.] - IMPORT_ORIGIN,
                "faces": np.array([[0, 2, 1]]),
                "uv": np.array([[0, .75], [1, .25], [0, .25]])}
        result = textured_attributes(part)
        np.testing.assert_array_equal(result[:, :3], [[100, 3, -200], [103, 3, -200], [100, 3, -202]])
        np.testing.assert_array_equal(result[:, 3:6], np.tile([0, 1, 0], (3, 1)))
        np.testing.assert_array_equal(result[:, 6:], [[0, .25], [0, .75], [1, .75]])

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

    def test_displaced_textured_outline_exports_original_geometry(self):
        footprint = box(0, 0, 16, 7)
        candidate = {"id": "textured", "footprint": footprint, "parts": [{}]}
        records = [{"geometry": mapping(box(.25, -3.75, 16.25, 3.25)), "osm_id": 123}]

        accepted, skipped, replaced = select_replacements([candidate], records, box(20, 20, 30, 30))

        self.assertEqual(skipped, [])
        self.assertEqual(replaced, {0})
        self.assertIs(accepted[0]["footprint"], footprint)
        self.assertEqual(accepted[0]["displaced_outline_match"]["osm_id"], 123)

    def test_displaced_outline_still_requires_shape_agreement_and_road_clearance(self):
        candidate = {"id": "textured", "footprint": box(0, 0, 16, 7), "parts": [{}]}
        for polygon, road in (
            (box(4, 1, 12, 13), box(20, 20, 30, 30)),
            (box(.25, -3.75, 16.25, 3.25), box(15, 6, 20, 9)),
        ):
            with self.subTest(polygon=polygon, road=road):
                accepted, skipped, replaced = select_replacements(
                    [candidate], [{"geometry": mapping(polygon)}], road)
                self.assertEqual(accepted, [])
                self.assertEqual(replaced, set())
                self.assertEqual(skipped[0]["reason"], "partial_osm_building_overlap")

    def test_official_pieces_collectively_replace_one_osm_building(self):
        candidates = [{"id": "left", "footprint": box(0, 0, 5, 10)},
                      {"id": "right", "footprint": box(5, 0, 10, 10)}]
        records = [{"geometry": mapping(box(0, 0, 10, 10))}]
        accepted, skipped, replaced = select_replacements(candidates, records, box(20, 20, 30, 30))
        self.assertEqual({row["id"] for row in accepted}, {"left", "right"})
        self.assertEqual(skipped, [])
        self.assertEqual(replaced, {0})

    def test_incidental_secondary_overlap_does_not_join_building_groups(self):
        import shapely as geo

        candidates = [
            {"id": "school-main", "footprint": box(0, 0, 75, 100)},
            {"id": "school-wing", "footprint": box(75, 0, 100, 20)},
            {"id": "nearby-fragment", "footprint": geo.union_all([
                box(94, 20, 100, 30), box(100, 0, 150, 50)])},
        ]
        records = [
            {"geometry": mapping(box(0, 0, 100, 100))},
            {"geometry": mapping(box(100, 0, 200, 100))},
        ]

        accepted, skipped, replaced = select_replacements(
            candidates, records, box(300, 300, 400, 400))

        self.assertEqual({row["id"] for row in accepted}, {"school-main", "school-wing"})
        self.assertEqual([row["id"] for row in skipped], ["nearby-fragment"])
        self.assertEqual(replaced, {0})

    def test_sub_five_percent_secondary_overlap_does_not_join_building_group(self):
        candidate = {"id": "piece", "footprint": box(0, 0, 100, 75)}
        records = [
            {"geometry": mapping(box(0, 0, 100, 100))},
            {"geometry": mapping(box(96, 0, 106, 100))},
        ]
        accepted, skipped, replaced = select_replacements(
            [candidate], records, box(300, 300, 400, 400))
        self.assertEqual(accepted, [candidate])
        self.assertEqual(skipped, [])
        self.assertEqual(replaced, {0})

    def test_road_rejected_piece_cannot_complete_a_building_group(self):
        candidates = [{"id": "left", "footprint": box(0, 0, 5, 10)},
                      {"id": "right", "footprint": box(5, 0, 10, 10)}]
        records = [{"geometry": mapping(box(0, 0, 10, 10))}]
        accepted, skipped, replaced = select_replacements(candidates, records, box(7, 0, 10, 10))
        self.assertEqual(accepted, [])
        self.assertEqual({row["reason"] for row in skipped},
                         {"road_alignment_needs_review", "partial_osm_building_overlap"})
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

    def test_building_wall_uvs_run_vertically_and_roofs_stay_concrete(self):
        # One vertical wall facing +Z (x in 0..10, height 0..24) and one flat roof at height 24.
        wall_and_roof = np.array([
            [[0., 0., 0.], [10., 0., 0.], [10., 0., 24.]],
            [[0., 0., 0.], [10., 0., 0.], [0., 10., 0.]],
        ])
        for material in ("BUILDINGS", "GOV_BUILDINGS"):
            _, attributes, _, _, _, _, _ = as_mesh(f"{material}_uv", wall_and_roof, np.zeros(2), material, facing_up=False)
            wall_uv = attributes[:3, 6:8]
            roof_uv = attributes[3:, 6:8]
            # Wall bottom (y=0) and top (y=24) must span one full vertical facade tile.
            self.assertAlmostEqual(float(wall_uv[0, 1] - wall_uv[2, 1]), 1., places=5)
            self.assertAlmostEqual(float(wall_uv[1, 0] - wall_uv[0, 0]), 10. / 24., places=5)
            # Horizontal roof vertices must stay on the concrete slab band instead of windows.
            np.testing.assert_allclose(roof_uv[:, 1], .016, atol=1e-6)

    def test_reusable_from_previous_only_keeps_unaffected_regions(self):
        from collect_build_data import digest
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            extracted = root / "extracted"
            for sheet in ("S1", "S2"):
                (extracted / sheet / "BUILDING/B1").mkdir(parents=True)
            (root / "prepared_sources.json").write_text(json.dumps({
                "tiles": [
                    {"sheet": "S1", "bounds_epsg2326": [[0, 0], [100, 0], [100, 100], [0, 100], [0, 0]]},
                    {"sheet": "S2", "bounds_epsg2326": [[200, 0], [300, 0], [300, 100], [200, 100], [200, 0]]},
                ]
            }), encoding="utf-8")
            m1, m2 = root / "r1.kn5", root / "r2.kn5"
            m1.write_bytes(b"reg1")
            m2.write_bytes(b"reg2")
            regions = [
                {"id": "hk_full_r1", "model": m1, "bounds": [0, 0, 150, 150]},
                {"id": "hk_full_r2", "model": m2, "bounds": [180, 0, 350, 150]},
            ]
            prev = root / "prev"
            prev.mkdir()
            (prev / "official_hk_full_r1.kn5").write_bytes(b"k1")
            (prev / "official_hk_full_r2.kn5").write_bytes(b"k2")
            (prev / "prepared.json").write_text(json.dumps({
                "origin_epsg2326": ORIGIN.tolist(),
                "textured_source_folders": [str(extracted)],
                "textured_source_sheets": ["S1"],
                "models": [
                    {"region": "hk_full_r1", "file": "official_hk_full_r1.kn5", "source_kn5_sha256": digest(m1)},
                    {"region": "hk_full_r2", "file": "official_hk_full_r2.kn5", "source_kn5_sha256": digest(m2)},
                ],
                "buildings": [], "skipped": [],
            }), encoding="utf-8")
            (prev / "hk_full_manifest.json").write_text(json.dumps({
                "track": "official_buildings",
                "files": {p.name: digest(p) for p in prev.iterdir() if p.is_file()},
            }), encoding="utf-8")
            reusable, _, current_sheets, _ = _reusable_from_previous(prev, regions, [extracted])
            self.assertEqual(current_sheets, {"S1", "S2"})
            # S2 is newly added and intersects r2, so only r1 is reusable.
            self.assertEqual(set(reusable), {"hk_full_r1"})


if __name__ == "__main__":
    unittest.main()
