"""Tests for :mod:`panasonic_posture.linux.service.settings`."""

from __future__ import annotations

import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests._test_support import require_linux

require_linux()

from panasonic_posture.linux.service import settings as settings_module
from panasonic_posture.linux.service.settings import Settings, SettingsStore

CORRUPT_GLOB = "settings.json.corrupt-*"


class SettingsLoadTests(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.path = Path(self._directory.name) / "settings.json"

    def store(self) -> SettingsStore:
        return SettingsStore(self.path)

    def test_missing_file_returns_defaults(self) -> None:
        self.assertEqual(self.store().load(), Settings(tent_prompt=True))
        self.assertFalse(self.path.exists())

    def test_preference_and_calibration_round_trips(self) -> None:
        identity = (1., 0., 0., 0., 1., 0., 0., 0., 1.)
        for settings in (
            Settings(), Settings(tent_prompt=False), Settings(stand_prompt=True),
            Settings(tent_enabled=False), Settings(sensor_calibration=identity),
        ):
            with self.subTest(settings=settings), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "settings.json"
                SettingsStore(path).save(settings)
                self.assertEqual(SettingsStore(path).load(), settings)

    def test_legacy_defaults_and_retired_preference(self):
        for extra in ({}, {"stand_prompt": False}, {"suspend_touch_wake": True}):
            with self.subTest(extra=extra):
                data = {"version": 1, "tent_prompt": True, **extra}
                self.path.write_text(json.dumps(data), encoding="utf-8")
                store = self.store()
                settings = store.load()
                self.assertEqual(settings, Settings())
                self.assertEqual(list(self.path.parent.glob(CORRUPT_GLOB)), [])
                store.save(settings)
                self.assertNotIn("suspend_touch_wake", json.loads(self.path.read_text()))

    def test_payload_has_version_and_boolean(self) -> None:
        self.store().save(Settings(tent_prompt=False))
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(
            data,
            {
                "version": 1,
                "tent_enabled": True,
                "tent_prompt": False,
                "stand_prompt": False,
                "sensor_calibration": None,
            },
        )

    def test_save_is_atomic_and_private(self) -> None:
        store = self.store()
        store.save(Settings(tent_prompt=False))
        self.assertTrue(self.path.is_file())
        mode = stat.S_IMODE(self.path.stat().st_mode)
        self.assertEqual(mode, 0o600)
        self.assertEqual(list(self.path.parent.glob(".settings.json.tmp-*")), [])
        self.assertEqual(list(self.path.parent.glob("settings.json.corrupt-*")), [])

    def test_save_creates_parent_directory_with_private_mode(self) -> None:
        path = Path(self._directory.name) / "nested" / "settings.json"
        SettingsStore(path).save(Settings())
        self.assertTrue(path.is_file())
        mode = stat.S_IMODE(path.parent.stat().st_mode)
        self.assertEqual(mode, 0o700)

    def test_save_replaces_existing_file(self) -> None:
        self.path.write_text("invalid", encoding="utf-8")
        self.store().save(Settings(tent_prompt=False))
        self.assertEqual(self.store().load(), Settings(tent_prompt=False))
        self.assertEqual(list(self.path.parent.glob(CORRUPT_GLOB)), [])

    def test_save_fsyncs_file_and_directory(self) -> None:
        store = self.store()
        with mock.patch.object(settings_module.os, "fsync") as fsync:
            store.save(Settings())
        self.assertGreaterEqual(fsync.call_count, 2)

    def test_save_failure_keeps_previous_file_and_cleans_temp(self) -> None:
        store = self.store()
        store.save(Settings(tent_prompt=True))
        with (
            mock.patch.object(
                settings_module.os, "replace", side_effect=OSError("disk full")
            ),
            self.assertRaises(OSError),
        ):
            store.save(Settings(tent_prompt=False))
        self.assertEqual(store.load(), Settings(tent_prompt=True))
        self.assertEqual(list(self.path.parent.glob(".settings.json.tmp-*")), [])

    def test_save_rejects_foreign_object(self) -> None:
        with self.assertRaises(TypeError):
            self.store().save({"tent_prompt": True})  # type: ignore[arg-type]

    def test_unreadable_path_returns_defaults_without_quarantine(self) -> None:
        self.path.mkdir()
        self.assertEqual(self.store().load(), Settings())
        self.assertEqual(list(self.path.parent.glob(CORRUPT_GLOB)), [])


class SettingsCorruptionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.path = Path(self._directory.name) / "settings.json"

    def corrupt_files(self) -> list[Path]:
        return sorted(self.path.parent.glob(CORRUPT_GLOB))

    def test_invalid_settings_are_quarantined_once_and_can_be_replaced(self):
        for original in (b'\xff\xfe{"version": 1, "tent_prompt": true}', b"{this is not json"):
            with self.subTest(original=original), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "settings.json"
                path.write_bytes(original)
                store = SettingsStore(path)
                self.assertEqual(store.load(), Settings())
                self.assertFalse(path.exists())
                self.assertEqual(store.load(), Settings())
                store.save(Settings(tent_prompt=False))
                self.assertEqual(store.load(), Settings(tent_prompt=False))
                quarantined, = path.parent.glob(CORRUPT_GLOB)
                self.assertEqual(quarantined.read_bytes(), original)

    def test_invalid_schemas_are_quarantined(self) -> None:
        cases = [
            "[]",
            '"text"',
            "5",
            "{}",
            '{"version": 2, "tent_prompt": true}',
            '{"version": 1, "tent_prompt": "yes"}',
            '{"version": 1, "tent_prompt": 1}',
            '{"version": 1, "tent_enabled": "yes", "tent_prompt": true}',
            '{"version": 1, "tent_prompt": true, "stand_prompt": "yes"}',
            '{"version": 1, "tent_prompt": true, "stand_prompt": 1}',
            '{"version": 1, "tent_prompt": true, "sensor_calibration": []}',
            '{"version": 1, "tent_prompt": true, "sensor_calibration": [1, 0, 0]}',
            '{"version": 1, "tent_prompt": true, "sensor_calibration": [2, 0, 0, 0, 2, 0, 0, 0, 2]}',
            '{"tent_prompt": true}',
        ]
        for text in cases:
            with self.subTest(text=text):
                for old in self.corrupt_files():
                    old.unlink()
                self.path.write_text(text, encoding="utf-8")
                self.assertEqual(SettingsStore(self.path).load(), Settings())
                quarantined = self.corrupt_files()
                self.assertEqual(len(quarantined), 1)
                self.assertEqual(quarantined[0].read_text(encoding="utf-8"), text)

    def test_quarantine_name_uses_timestamp_and_avoids_collisions(self) -> None:
        clock = lambda: 1_700_000_000.0
        self.path.write_text("{broken", encoding="utf-8")
        SettingsStore(self.path, time_source=clock).load()
        self.path.write_text("{broken too", encoding="utf-8")
        SettingsStore(self.path, time_source=clock).load()
        names = [path.name for path in self.corrupt_files()]
        self.assertEqual(len(names), 2)
        self.assertRegex(names[0], r"^settings\.json\.corrupt-\d{8}T\d{6}$")
        self.assertRegex(names[1], r"^settings\.json\.corrupt-\d{8}T\d{6}-1$")


if __name__ == "__main__":
    unittest.main()
