"""Unit tests for paren-aware Hong Kong OSM road access classification."""
import unittest

from access_rules import classify_access_state, split_top_level_semicolons


class AccessRulesTests(unittest.TestCase):
    def test_splits_only_top_level_semicolons(self):
        value = "no @ (hazmat:HK:1; hazmat:HK:2); no @ (learner)"
        self.assertEqual(
            split_top_level_semicolons(value),
            ["no @ (hazmat:HK:1; hazmat:HK:2)", "no @ (learner)"],
        )

    def test_unlocks_hong_kong_public_arterials_and_tunnels(self):
        self.assertEqual(classify_access_state({
            "highway": "secondary",
            "motor_vehicle:conditional": "no @ (learner)",
        }), "public_candidate")
        self.assertEqual(classify_access_state({
            "highway": "trunk",
            "motor_vehicle:conditional": (
                "no @ (hazmat:HK:1; hazmat:HK:2; hazmat:HK:3; hazmat:HK:3A; hazmat:HK:5); "
                "private @ (hazmat:UN:1202 AND bus); "
                "permissive @ (hazmat:UN:1202 AND bus AND franchised); "
                "no @ (learner)"
            ),
            "charge:motorcar:conditional": "40 HKD @ (07:48-10:15)",
            "toll:bus:conditional": "no @ (franchised)",
        }), "public_candidate")
        self.assertEqual(classify_access_state({
            "highway": "motorway",
            "motor_vehicle:conditional": "no @ (wind_speed>75)",
        }), "public_candidate")
        self.assertEqual(classify_access_state({
            "highway": "trunk",
            "motor_vehicle:conditional": "designated @ (height>1.6 AND wind_speed>60)",
        }), "public_candidate")
        self.assertEqual(classify_access_state({
            "highway": "trunk",
            "motor_vehicle:conditional": "no @ (learner AND Mo-Sa 07:30 - 19:30); yes @ (PH)",
        }), "public_candidate")
        self.assertEqual(classify_access_state({
            "highway": "primary",
            "motor_vehicle:conditional": "no @ (learner AND Mo-Sa 07:30-19:00; PH off)",
        }), "public_candidate")
        self.assertEqual(classify_access_state({
            "highway": "secondary",
            "motor_vehicle:backward:conditional": "no @ (learner)",
        }), "public_candidate")

    def test_keeps_closed_emergency_event_and_non_road_ways_out(self):
        self.assertEqual(classify_access_state({
            "highway": "service",
            "motor_vehicle:conditional": "designated @ (emergency)",
        }), "review")
        self.assertEqual(classify_access_state({
            "highway": "residential",
            "motor_vehicle:conditional": "no @ (Su,PH 07:00-00:00)",
        }), "review")
        self.assertEqual(classify_access_state({
            "highway": "secondary",
            "vehicle:conditional": 'no @ (events; "Horse-racing days")',
        }), "review")
        self.assertEqual(classify_access_state({
            "highway": "service",
            "motor_vehicle:conditional": "yes @ (destination); private @ (permit)",
        }), "review")
        self.assertEqual(classify_access_state({"highway": "track"}), "review")
        self.assertEqual(classify_access_state({"highway": "primary", "access": "private"}), "restricted_review")


if __name__ == "__main__":
    unittest.main()
