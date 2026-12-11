"""Check that the flyover audit measures actual 3D clearance."""
import unittest

import numpy as np

from audit_argyle_scenery import Deck, envelope_hits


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


if __name__ == "__main__":
    unittest.main()
