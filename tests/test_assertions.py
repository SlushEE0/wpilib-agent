import unittest

from wpilib_agent.assertions import evaluate


class UnitAssertionTests(unittest.TestCase):
    def test_struct_field_uses_matching_per_field_unit(self):
        result = evaluate(
            [{
                "name": "forward request",
                "type": "range",
                "topic": "/drive/requested",
                "field": "vx",
                "window_s": [0.0, 1.0],
                "min": 0.1,
                "max": 1.0,
                "unit": "m/s",
            }],
            [{
                "topic": "/drive/requested",
                "value": {"vx": 0.5, "vy": 0.0, "omega": 0.0},
                "unit": {"vx": "m/s", "vy": "m/s", "omega": "rad/s"},
                "at_s": at_s,
                "epoch": 1,
            } for at_s in (index / 20.0 for index in range(21))],
        )

        self.assertEqual(result["status"], "passed", result)
        self.assertEqual(result["assertions"][0]["status"], "passed", result)

    def test_struct_field_with_mismatched_unit_is_inconclusive(self):
        result = evaluate(
            [{
                "name": "forward request",
                "type": "range",
                "topic": "/drive/requested",
                "field": "vx",
                "window_s": [0.0, 1.0],
                "min": 0.1,
                "max": 1.0,
                "unit": "m/s",
            }],
            [{
                "topic": "/drive/requested",
                "value": {"vx": 0.5},
                "unit": {"vx": "ft/s"},
                "at_s": 0.5,
                "epoch": 1,
            }],
        )

        self.assertEqual(result["status"], "inconclusive", result)
        self.assertEqual(result["assertions"][0]["reason"], "unit mismatch", result)
        self.assertEqual(result["assertions"][0]["evidence"]["observed_units"], ["ft/s"], result)

    def test_struct_field_with_missing_unit_is_inconclusive(self):
        result = evaluate(
            [{
                "name": "forward request",
                "type": "range",
                "topic": "/drive/requested",
                "field": "vx",
                "window_s": [0.0, 1.0],
                "min": 0.1,
                "max": 1.0,
                "unit": "m/s",
            }],
            [{
                "topic": "/drive/requested",
                "value": {"vx": 0.5},
                "unit": {"vy": "m/s"},
                "at_s": 0.5,
                "epoch": 1,
            }],
        )

        self.assertEqual(result["status"], "inconclusive", result)
        self.assertEqual(result["assertions"][0]["reason"], "unit mismatch", result)


    def test_whole_struct_value_with_unit_map_is_inconclusive(self):
        result = evaluate(
            [{
                "name": "whole struct",
                "type": "transition",
                "topic": "/drive/requested",
                "window_s": [0.0, 1.0],
                "from": 0.0,
                "to": 1.0,
                "unit": "m/s",
            }],
            [{
                "topic": "/drive/requested",
                "value": 0.5,
                "unit": {"vx": "m/s", "vy": "m/s", "omega": "rad/s"},
                "at_s": at_s,
                "epoch": 1,
            } for at_s in (index / 20.0 for index in range(21))],
        )

        self.assertEqual(result["status"], "inconclusive", result)
        self.assertEqual(result["assertions"][0]["status"], "inconclusive", result)
        self.assertEqual(result["assertions"][0]["reason"], "unit mismatch", result)
        self.assertEqual(
            result["assertions"][0]["evidence"]["observed_units"],
            ["{'vx': 'm/s', 'vy': 'm/s', 'omega': 'rad/s'}"],
            result,
        )

    def test_scalar_unit_behavior_is_preserved(self):
        assertion = {
            "name": "scalar",
            "type": "range",
            "topic": "/scalar",
            "window_s": [0.0, 1.0],
            "min": 0.1,
            "max": 1.0,
            "unit": "m/s",
        }
        matching = evaluate(
            [assertion],
            [{"topic": "/scalar", "value": 0.5, "unit": "m/s", "at_s": at_s, "epoch": 1}
             for at_s in (index / 20.0 for index in range(21))],
        )
        mismatched = evaluate(
            [assertion],
            [{"topic": "/scalar", "value": 0.5, "unit": "ft/s", "at_s": at_s, "epoch": 1}
             for at_s in (index / 20.0 for index in range(21))],
        )

        self.assertEqual(matching["status"], "passed", matching)
        self.assertEqual(mismatched["status"], "inconclusive", mismatched)
        self.assertEqual(mismatched["assertions"][0]["reason"], "unit mismatch", mismatched)


if __name__ == "__main__":
    unittest.main()
