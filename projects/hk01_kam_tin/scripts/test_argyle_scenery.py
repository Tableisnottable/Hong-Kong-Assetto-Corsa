"""Check that the flyover audit measures actual 3D clearance."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np
from PIL import Image

from audit_argyle_scenery import Deck, envelope_hits
from clear_argyle_scenery import clip_node_upward_overlaps
from kn5_test_writer import export_arrays
from package_hong_kong_map import Kn5
from refit_argyle_ground import static_faces


class ArgyleSceneryTests(unittest.TestCase):
    def test_sloped_deck_detects_vertical_intrusion_and_rejects_clear_faces(self):
        deck = Deck(np.array([[[0., 0., 0.], [4., 1., 0.], [0., 0., 4.]]]))
        faces = np.array([
            [[1., -.5, .5], [1., 2.5, .5], [1., 2.5, 2.]],
            [[.5, 3., .5], [2., 3., .5], [.5, 3., 2.]],
            [[.5, -.1, .5], [2., -.1, .5], [.5, -.1, 2.]],
            [[4., 1.5, 4.], [5., 1.5, 4.], [4., 1.5, 5.]],
        ])
        hits = list(envelope_hits(faces, deck, .02, 2.))
        self.assertEqual([face_id for face_id, _, _ in hits], [0])
        _, area, vertices = hits[0]
        relative_height = vertices[:, 1] - .25 * vertices[:, 0]
        self.assertAlmostEqual(relative_height.min(), .02)
        self.assertAlmostEqual(relative_height.max(), 2.)
        self.assertGreater(area, 0.)

    def test_upward_overlap_clipping_preserves_downward_and_vertical_faces(self):
        deck = Deck(np.array([[[0., 0., 0.], [0., 0., 4.], [4., 0., 0.]]]))
        # Face 0: upward ground overlapping deck at y=+0.2 (must clip outside deck)
        # Face 1: downward face overlapping deck at y=+0.2 (must stay untouched)
        # Face 2: vertical face overlapping deck (must stay untouched)
        tris = np.array([
            [[-1., .2, -1.], [-1., .2, 4.], [4., .2, -1.]],
            [[0., .2, 0.], [3., .2, 0.], [0., .2, 3.]],
            [[1., -.5, 1.], [1., 1.5, 1.], [2., 1.5, 1.]],
        ])
        attrs = np.zeros((9, 8), dtype="<f4")
        attrs[:, :3] = tris.reshape(9, 3)
        faces = np.arange(9, dtype=np.int32).reshape(3, 3)
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            tex = root / "g.png"
            Image.new("RGB", (4, 4), (100, 100, 100)).save(tex)
            path = root / "scenery.kn5"
            export_arrays(path, [("LANDSD_TB_TEST", attrs, faces, "G", False, True, 500.)],
                          [("G", tex.name)], [(tex.name, tex)], [], root_name="SCENERY")
            node = Kn5(path).root.children[0]
            new_nodes, clipped, area = clip_node_upward_overlaps(node, deck, [0, 1, 2])
        self.assertEqual(clipped, 1)
        self.assertGreater(area, 0.)
        out = new_nodes[0]
        # Re-read the packed mesh payload from the node bytes
        count = out.vertex_count
        verts = np.frombuffer(out.payload, dtype="<f4", count=count * 11, offset=7).reshape(count, 11)
        out_tris = verts[np.frombuffer(out.payload, dtype="<u2", count=out.index_count,
                                       offset=7 + count * 44 + 4).reshape(-1, 3), :3]
        normals = np.cross(out_tris[:, 1] - out_tris[:, 0], out_tris[:, 2] - out_tris[:, 0])
        self.assertTrue((normals[:, 1] < 0).any())
        self.assertTrue((np.abs(normals[:, 1]) < 1e-4).any())
        self.assertEqual(list(envelope_hits(out_tris, deck, .02, 2.)).__len__(), 2)


if __name__ == "__main__":
    unittest.main()
