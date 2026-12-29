"""Unit tests for the modular HK Strategic Routes 1-10 builder."""
import numpy as np
import unittest

from build_hk_routes_track import (
    build_ribbon_geometry,
    is_closed_permanent,
    is_mainroad_candidate,
    is_route_1_10,
    make_pit_pad,
    road_class,
)
from hk_road_elevation import compute_hk_road_spec, resample_and_smooth_polyline


class TestHkRoutesBuilder(unittest.TestCase):
    def test_route_selection_includes_wind_and_hazmat_tagged_segments(self):
        self.assertTrue(is_route_1_10({"tags": {"ref": "8", "highway": "motorway"}}))
        self.assertTrue(is_route_1_10({"tags": {"ref": "3;8", "highway": "trunk"}}))
        self.assertTrue(is_route_1_10({"tags": {"ref": "10", "wind_speed": ">65"}}))
        self.assertFalse(is_route_1_10({"tags": {"ref": "11", "highway": "motorway"}}))
        self.assertFalse(is_route_1_10({"tags": {"ref": "", "highway": "motorway"}}))
        self.assertTrue(is_closed_permanent({"tags": {"highway": "construction"}}))
        self.assertFalse(is_closed_permanent({"tags": {"highway": "motorway"}}))

    def test_road_class_precedence(self):
        self.assertEqual(road_class({"tags": {"tunnel": "yes"}}), "tunnel")
        self.assertEqual(road_class({"tags": {"tunnel": "building_passage", "bridge": "yes"}}), "bridge")
        self.assertEqual(road_class({"tags": {"tunnel": "no", "bridge": "viaduct"}}), "bridge")
        self.assertEqual(road_class({"tags": {"highway": "motorway"}}), "at_grade")

    def test_bridge_ribbon_winding_faces_outward_and_road_faces_up(self):
        pts = np.array([[0.0, 0.0, 10.0], [50.0, 0.0, 10.0], [100.0, 10.0, 12.0]])
        geom = build_ribbon_geometry(
            pts, 10.0, np.array([0.0, 0.0]), cls="bridge",
            has_start_junc=False, has_end_junc=False,
        )
        rv, rf = geom["road"]
        tri = rv[rf, :3].astype(float)
        fn = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
        self.assertTrue((fn[:, 1] > 0).all())
        # Underside soffit faces down (-Y)
        sv, sf = geom["bridge_concrete"][0]
        s_tri = sv[sf, :3].astype(float)
        s_fn = np.cross(s_tri[:, 1] - s_tri[:, 0], s_tri[:, 2] - s_tri[:, 0])
        self.assertTrue((s_fn[:, 1] < 0).all())
        # Left barrier inner face (index 0) faces inward toward road centre (+Z in AC for +E road)
        lv, lf = geom["barrier_wall"][0]
        l_tri = lv[lf[:2], :3].astype(float)
        l_fn = np.cross(l_tri[:, 1] - l_tri[:, 0], l_tri[:, 2] - l_tri[:, 0])
        self.assertTrue((l_fn[:, 2] > 0).all())
        # Right barrier inner face (index 3) faces inward toward road centre (-Z in AC for +E road)
        rrv, rrf = geom["barrier_wall"][3]
        r_tri = rrv[rrf[:2], :3].astype(float)
        r_fn = np.cross(r_tri[:, 1] - r_tri[:, 0], r_tri[:, 2] - r_tri[:, 0])
        self.assertTrue((r_fn[:, 2] < 0).all())

    def test_tunnel_walls_and_roof_face_inward(self):
        pts = np.array([[0.0, 0.0, 0.0], [60.0, 0.0, 0.0]])
        geom = build_ribbon_geometry(
            pts, 10.0, np.array([0.0, 0.0]), cls="tunnel",
            has_start_junc=False, has_end_junc=False,
        )
        # Left wall faces +Z (inward); right wall faces -Z (inward)
        lw_v, lw_f = geom["tunnel_wall"][0]
        lw_fn = np.cross(lw_v[lw_f, :3][:, 1] - lw_v[lw_f, :3][:, 0], lw_v[lw_f, :3][:, 2] - lw_v[lw_f, :3][:, 0])
        self.assertTrue((lw_fn[:, 2] > 0).all())
        rw_v, rw_f = geom["tunnel_wall"][1]
        rw_fn = np.cross(rw_v[rw_f, :3][:, 1] - rw_v[rw_f, :3][:, 0], rw_v[rw_f, :3][:, 2] - rw_v[rw_f, :3][:, 0])
        self.assertTrue((rw_fn[:, 2] < 0).all())
        # Roof & lights face down (-Y)
        for key in ("tunnel_roof", "tunnel_lights"):
            v, f = geom[key][0]
            fn = np.cross(v[f, :3][:, 1] - v[f, :3][:, 0], v[f, :3][:, 2] - v[f, :3][:, 0])
            self.assertTrue((fn[:, 1] < 0).all())

    def test_mainroad_candidate_classification(self):
        self.assertTrue(is_mainroad_candidate({"tags": {"highway": "primary"}}))
        self.assertTrue(is_mainroad_candidate({"tags": {"highway": "secondary_link"}}))
        self.assertTrue(is_mainroad_candidate({"tags": {"highway": "service", "ref": "8"}}))
        self.assertFalse(is_mainroad_candidate({"tags": {"highway": "residential"}}))
        self.assertFalse(is_mainroad_candidate({"tags": {"highway": "tertiary"}}))

    def test_hk_tpdm_road_spec_fixes_widths_and_toll_plazas(self):
        # 3-lane expressway = 3 * 3.65 + 1.50 = 12.45 m
        s3 = compute_hk_road_spec({"tags": {"highway": "trunk", "lanes": "3", "oneway": "yes"}})
        self.assertEqual((s3["lanes"], s3["tex_kind"]), (3, "hwy_3"))
        self.assertAlmostEqual(s3["width_m"], 12.45, places=2)
        # Toll plaza lanes=55 capped at 6 lanes = 23.4 m
        st = compute_hk_road_spec({"tags": {"highway": "motorway", "lanes": "55", "oneway": "yes"}})
        self.assertEqual(st["lanes"], 6)
        self.assertAlmostEqual(st["width_m"], 23.40, places=2)
        # Two-way mountain road tagged lanes=1 upgraded to 2 opposing lanes (7.9 m)
        sm = compute_hk_road_spec({"tags": {"highway": "secondary", "lanes": "1"}})
        self.assertEqual((sm["lanes"], sm["tex_kind"]), (2, "main_2way"))
        self.assertAlmostEqual(sm["width_m"], 7.90, places=2)

    def test_resample_and_smooth_pins_endpoints_and_reduces_kink(self):
        pts = np.array([[0.0, 0.0, 0.0], [20.0, 0.0, 5.0], [40.0, 0.0, 0.0]])
        out = resample_and_smooth_polyline(pts, max_step=10.0, xy_iters=2, z_iters=4)
        np.testing.assert_allclose(out[0], pts[0], atol=1e-9)
        np.testing.assert_allclose(out[-1], pts[-1], atol=1e-9)
        # Peak should be rounded down smoothly below 5.0 m
        self.assertLess(out[:, 2].max(), 4.5)

    def test_pit_pad_faces_up(self):
        v, f = make_pit_pad([1.0, 2.0, 3.0], np.array([0.0, 0.0, -1.0]), np.array([1.0, 0.0, 0.0]))
        tri = v[f, :3].astype(float)
        fn = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
        self.assertTrue((fn[:, 1] > 0).all())


if __name__ == "__main__":
    unittest.main()
