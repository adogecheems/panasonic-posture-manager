"""Shared data model and snapshot validation."""

import json
import unittest

from panasonic_posture.model import (
    Pose,
    SensorReading,
    StateSnapshot,
    Target,
    dumps_state,
    loads_state,
)
from panasonic_posture.contracts import STATE_VERSION
from panasonic_posture.snapshot_codec import parse_snapshot, parse_snapshot_data


class TargetTests(unittest.TestCase):
    def test_from_dict_rejects_coercible_but_wrong_types(self):
        for target in (
            [],
            {"mode": "sideways"},
            {"mode": "stand", "tablet": 1},
            {"mode": "stand", "tablet": "true"},
            {"mode": "stand", "rotation": True},
            {"mode": "stand", "rotation": "0"},
            {"mode": "stand", "disable_internal_input": 1},
        ):
            with self.subTest(target=target):
                with self.assertRaises(ValueError):
                    Target.from_dict(target)


class SensorReadingTests(unittest.TestCase):
    def test_valid_reading(self):
        reading = SensorReading((0.0, 0.0, -9.80665), 1.0, "iio")
        self.assertTrue(reading.valid)
        self.assertAlmostEqual(reading.magnitude, 9.80665, places=3)

    def test_invalid_reading(self):
        for vector in (None, (0., 0.), (float("nan"), 0., 0.), (10**400, 0, 0), (0, None, 9.81)):
            with self.subTest(vector=vector):
                self.assertFalse(SensorReading(vector, 1.0).valid)
        for stamp in (None, float("nan"), float("inf"), float("-inf"), 10**400):
            with self.subTest(stamp=stamp):
                self.assertFalse(SensorReading((0., 0., -9.8), stamp).valid)


class StateSnapshotTests(unittest.TestCase):
    def test_snapshot_round_trip_preserves_distinct_target_and_applied(self):
        active = StateSnapshot(
            instance="x", generation=5, pose=Pose.TENT,
            target=Target("tent", True, 180, True),
            applied=Target("laptop", False, 0, False),
            session_connected=True, sensor_source="iio", support_tier="validated",
            tent_enabled=False, stand_prompt=True, posture_pending=True,
            sensor_calibrated=True, pending_notification=8, pending_prompt="stand",
        )
        for state in (StateSnapshot(), active):
            with self.subTest(instance=state.instance):
                text = dumps_state(state)
                self.assertEqual(json.loads(text)["version"], 2)
                self.assertEqual(parse_snapshot(text), state)
                self.assertEqual(parse_snapshot_data(state.to_dict()), state)

    def test_legacy_snapshot_without_new_fields_stays_unsupported(self):
        legacy = StateSnapshot(instance="old", supported=False).to_dict()
        legacy.pop("posture_pending")
        legacy.pop("support_tier")
        parsed = parse_snapshot_data(legacy)
        self.assertFalse(parsed.posture_pending)
        self.assertFalse(parsed.supported)
        self.assertEqual(parsed.support_tier, "unsupported")

    def test_invalid_envelope_is_rejected(self):
        for document in ([], {"version": STATE_VERSION + 1}):
            with self.subTest(document=document):
                with self.assertRaises(ValueError):
                    loads_state(json.dumps(document))
                with self.assertRaises(ValueError):
                    parse_snapshot_data(document)

    def test_parser_rejects_wrong_wire_types_instead_of_coercing(self):
        base = StateSnapshot(instance="x", target=Target("tent", True, 180, True)).to_dict()
        cases = (
            ("generation", True),
            ("generation", -1),
            ("hardware", 1),
            ("tent_enabled", 1),
            ("posture_pending", 1),
            ("tent_prompt", 1),
            ("session_connected", "false"),
            ("pending_notification", True),
            ("pending_prompt", "sideways"),
            ("support_tier", "unknown"),
            ("target", []),
            ("target", {"mode": "sideways"}),
        )
        for key, value in cases:
            with self.subTest(key=key, value=value):
                document = dict(base)
                document[key] = value
                with self.assertRaises(ValueError):
                    parse_snapshot(json.dumps(document))


if __name__ == "__main__":
    unittest.main()
