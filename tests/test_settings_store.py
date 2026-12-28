"""Recovery of shared service settings without platform I/O."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from panasonic_posture.service.settings_store import Settings, SettingsStore


class SettingsRecoveryTests(unittest.TestCase):
    def test_cleanup_error_preserves_the_write_failure_and_previous_file(self):
        with TemporaryDirectory() as directory:
            store = SettingsStore(Path(directory) / "settings.json")
            original = Settings(tent_prompt=False)
            store.save(original)
            with (
                patch("os.replace", side_effect=OSError("disk full")),
                patch("os.unlink", side_effect=PermissionError("cleanup denied")),
                self.assertRaisesRegex(OSError, "disk full"),
            ):
                store.save(Settings())
            self.assertEqual(store.load(), original)

    def test_unreadable_or_unisolated_settings_cannot_be_overwritten(self):
        for error in ("read", "quarantine"):
            with self.subTest(error=error), TemporaryDirectory() as directory:
                path = Path(directory) / "settings.json"
                store = SettingsStore(path)
                if error == "read":
                    store.save(Settings(stand_prompt=True))
                    failure = patch.object(Path, "read_bytes", side_effect=PermissionError)
                else:
                    path.write_bytes(b"{")
                    failure = patch("os.replace", side_effect=PermissionError)
                original = path.read_bytes()
                with failure:
                    self.assertEqual(store.load(), Settings())
                with self.assertRaises(OSError):
                    store.save(Settings(tent_enabled=False))
                self.assertEqual(path.read_bytes(), original)

                recovered = store.load()
                self.assertEqual(recovered.stand_prompt, error == "read")
                store.save(recovered)
                self.assertEqual(store.load(), recovered)
                if error == "quarantine":
                    self.assertEqual(next(path.parent.glob("*.corrupt-*")).read_bytes(), original)

    def test_malformed_settings_are_isolated_before_reuse(self):
        cases = {
            "deep": "[" * 20000 + "0" + "]" * 20000,
            "overflow": json.dumps({"version": 1, "tent_prompt": True,
                                    "sensor_calibration": [10**400] + [0] * 8}),
        }
        for name, text in cases.items():
            with self.subTest(name=name), TemporaryDirectory() as directory:
                path = Path(directory) / "settings.json"
                path.write_text(text, encoding="utf-8")
                store = SettingsStore(path)
                self.assertEqual(store.load(), Settings())
                self.assertFalse(path.exists())
                store.save(Settings(tent_prompt=False))
                self.assertFalse(store.load().tent_prompt)
                self.assertEqual(next(path.parent.glob("*.corrupt-*")).read_bytes(), text.encode())
