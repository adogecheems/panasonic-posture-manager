"""Posture policy overrides in shared machine profiles."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from panasonic_posture.machine_profile import load_profile
from panasonic_posture.policy import PolicyConfig


class ProfilePolicyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.identity = ("Vendor", "Convertible")

    def write(self, name, **fields):
        data = {"match": self.identity[1], **fields}
        (self.root / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")

    def test_similarly_named_products_do_not_inherit_another_vendors_devices(self):
        profiles = Path(__file__).resolve().parents[1] / "data" / "profiles"
        for product in ("CFQV8", "CF-QV9-OTHER", "CFQV1TEST"):
            with self.subTest(product=product):
                found = load_profile(("Another Vendor", product), profiles)
                self.assertEqual((found.id, found.support_tier), ("generic", "compatible"))
                self.assertTrue(found.supported)
                self.assertIsNone(found.switch_name)
                self.assertIsNone(found.keyboard_name)
                self.assertIsNone(found.touchpad_name)

    def test_firmware_capitalization_does_not_drop_existing_device_hints(self):
        profiles = Path(__file__).resolve().parents[1] / "data" / "profiles"
        found = load_profile(("PANASONIC CORPORATION", "CF-QV8-TEST"), profiles)
        self.assertEqual(found.id, "cfqv8")
        self.assertEqual(found.accel_name, "accel_3d")

    def test_legacy_disabled_profile_keeps_only_device_and_tuning_information(self):
        self.write("legacy", support_tier="unsupported", accel_name="panel",
                   policy={"stable_seconds": 0.65})
        found = load_profile(self.identity, self.root)
        self.assertTrue(found.supported)
        self.assertEqual(found.support_tier, "compatible")
        self.assertEqual((found.id, found.accel_name), ("legacy", "panel"))
        self.assertEqual(found.policy.stable_seconds, 0.65)

    def test_longer_model_numbers_do_not_inherit_shorter_family_hints(self):
        profiles = Path(__file__).resolve().parents[1] / "data" / "profiles"
        for product in ("CFQV10", "CF-QV81", "CFQV90-TEST"):
            with self.subTest(product=product):
                found = load_profile(("Panasonic Corporation", product), profiles)
                self.assertEqual((found.id, found.support_tier), ("generic", "compatible"))

    def test_partial_policy_only_affects_the_matching_device(self):
        options = {"tent_min_pitch": 60, "enter_seconds": 0.8, "stale_seconds": 2}
        self.write("custom", policy=options)
        custom = load_profile(self.identity, self.root)
        self.assertEqual(custom.policy, PolicyConfig(**options))
        self.assertEqual(load_profile(("Vendor", "Other"), self.root).policy, PolicyConfig())
        for fields in ({}, {"policy": {}}):
            with self.subTest(fields=fields):
                self.write("custom", **fields)
                self.assertEqual(load_profile(self.identity, self.root).policy, PolicyConfig())

    def test_local_tuning_preserves_the_installed_devices_and_mount(self):
        installed = self.root / "installed"
        installed.mkdir()
        matrix = [0, -1, 0, 1, 0, 0, 0, 0, 1]
        (installed / "base.json").write_text(json.dumps({
            "match": self.identity[1], "support_tier": "validated",
            "accel_name": "panel", "mount_matrix": matrix, "switch_name": "lid",
        }), encoding="utf-8")
        self.write("local", policy={"stable_seconds": 0.65})
        found = load_profile(self.identity, [self.root, installed])
        self.assertEqual((found.id, found.support_tier), ("base", "validated"))
        self.assertEqual((found.accel_name, found.switch_name), ("panel", "lid"))
        self.assertEqual(found.mount_matrix, tuple(matrix))
        self.assertEqual(found.policy.stable_seconds, 0.65)

    def test_invalid_policy_preserves_device_selection_and_all_defaults(self):
        for value in (
            None, [], {"enter_second": 1}, {"history_max_samples": 1000000},
            {"tent_enabled": 0}, {"support_tier": "unsupported"},
            {"enter_seconds": True}, {"stable_seconds": "0.1"},
            {"tent_leave_seconds": -1}, {"stand_leave_seconds": float("inf")},
            {"tent_reentry_seconds": float("nan")}, {"history_seconds": 10**400},
            {"stale_seconds": 0}, {"stale_seconds": 5.01},
            {"tent_min_pitch": 121}, {"tent_hold_min_pitch": 70},
            {"tent_hold_max_pitch": 110}, {"tent_max_roll": 42},
            {"tent_hold_max_roll": 91}, {"stand_min_flat": 110},
            {"stand_hold_min_flat": 160}, {"settle_max_angle_degrees": 180},
        ):
            with self.subTest(value=value):
                self.write("custom", policy=value, switch_name="known", support_tier="validated")
                with self.assertLogs("panasonic_posture.machine_profile", level="WARNING"):
                    found = load_profile(self.identity, self.root)
                self.assertEqual((found.id, found.switch_name), ("custom", "known"))
                self.assertEqual(found.support_tier, "validated")
                self.assertEqual(found.policy, PolicyConfig())
