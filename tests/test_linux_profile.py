"""Profile selection from Linux DMI and explicit search paths."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from panasonic_posture.linux.hardware import profile

PROFILES = Path(__file__).resolve().parents[1] / "data" / "profiles"
IDENTITY = ("Panasonic Corporation", "CUSTOM-1")


def write_profile(path, identifier="custom", **fields):
    path.write_text(json.dumps({"id": identifier, "match": "CUSTOM-1", **fields}),
                    encoding="utf-8")


class LinuxProfileTests(unittest.TestCase):
    def test_dmi_selects_the_correct_family_and_device_defaults(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "sys_vendor").write_text("Panasonic Corporation\n")
            with patch.object(profile, "DMI_ROOT", root):
                for family in ("1", "8", "9"):
                    for product in (f"CFQV{family}", f"cf-qv{family}-test", f"CFQV{family}ANY"):
                        with self.subTest(product=product):
                            (root / "product_name").write_text(f" {product}\n")
                            found = profile.load_profile(dirs=PROFILES)
                            self.assertEqual(found.id, f"cfqv{family}")
                            self.assertEqual(found.product, product)
                            self.assertEqual(found.support_tier, "validated")
                            self.assertEqual(found.switch_name, "Intel HID switches")
                            self.assertEqual(found.keyboard_name, "AT Translated Set 2 keyboard")
                            self.assertEqual(found.accel_name, "accel_3d")

    def test_unknown_or_unreadable_dmi_leaves_device_selection_to_probing(self):
        with TemporaryDirectory() as root, patch.object(profile, "DMI_ROOT", Path(root)):
            for identity in (None, ("Panasonic", "CF-UNKNOWN"), ("Other Vendor", "X")):
                with self.subTest(identity=identity):
                    found = profile.load_profile(identity, PROFILES)
                    self.assertEqual(found.id, "generic")
                    self.assertEqual(found.support_tier, "compatible")
                    self.assertTrue(found.supported)
                    self.assertIsNone(found.switch_name)
                    self.assertIsNone(found.mount_matrix)

    def test_first_matching_file_in_the_first_directory_wins(self):
        with TemporaryDirectory() as directory:
            local = Path(directory)
            installed = local / "installed"
            installed.mkdir()
            write_profile(installed / "a.json", "stale")
            write_profile(local / "b.json", "second")
            write_profile(local / "a.json", "first", support_tier="unsupported")
            found = profile.load_profile(IDENTITY, [local / "missing", local, installed])
            self.assertEqual(found.id, "first")
            self.assertTrue(found.supported)
            self.assertEqual(found.support_tier, "compatible")

    def test_all_specified_identity_filters_must_match(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            write_profile(root / "one.json", match={"vendor": IDENTITY[0], "product_glob": "custom-*"})
            for identity, expected in (
                (IDENTITY, "custom"),
                (("Other", "CUSTOM-1"), "generic"),
                ((IDENTITY[0], "Other"), "generic"),
            ):
                with self.subTest(identity=identity):
                    self.assertEqual(profile.load_profile(identity, root).id, expected)

    def test_malformed_profiles_do_not_override_a_later_valid_match(self):
        invalid = {
            "syntax": b"{not json",
            "deep": b"[" * 20000 + b"0" + b"]" * 20000,
            "non-object": b"[]",
            "missing match": b'{"id":"invalid"}',
            "empty match": {"match": {}},
            "bad glob": {"match": {"product_glob": [5]}},
            "unknown version": {"version": 2},
            "boolean version": {"version": True},
            "invalid tier": {"support_tier": "unknown"},
            "empty id": {"id": " "},
            "overflow": {"mount_matrix": [10**400] + [0] * 8},
            "boolean axis": {"mount_matrix": [True, 0, 0, 0, 1, 0, 0, 0, 1]},
            "non-finite": {"mount_matrix": [float("nan")] + [0] * 8},
            "skew": {"mount_matrix": [1, 1, 0, 0, 1, 0, 0, 0, 1]},
            "wrong dimensions": {"mount_matrix": [1, 0, 0]},
        }
        for field in ("switch_name", "keyboard_name", "touchpad_name", "accel_name"):
            invalid[field] = {field: "bad\0name"}
        for name, value in invalid.items():
            with self.subTest(case=name), TemporaryDirectory() as directory:
                root = Path(directory)
                if isinstance(value, bytes):
                    (root / "a.json").write_bytes(value)
                else:
                    write_profile(root / "a.json", **value)
                write_profile(root / "b.json", "valid")
                with self.assertLogs(profile.__name__, level="WARNING"):
                    self.assertEqual(profile.load_profile(IDENTITY, root).id, "valid")
