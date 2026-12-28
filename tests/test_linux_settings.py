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

    def test_private_settings_round_trip(self):
        path = self.path.parent / "nested" / "settings.json"
        settings = Settings(tent_enabled=False, tent_prompt=False, stand_prompt=True,
                            sensor_calibration=(1., 0., 0., 0., 1., 0., 0., 0., 1.))
        SettingsStore(path).save(settings)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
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

    def test_save_failure_keeps_previous_file_and_cleans_temp(self) -> None:
        store = self.store()
        store.save(Settings(tent_prompt=True))
        with (
            mock.patch("os.replace", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            store.save(Settings(tent_prompt=False))
        self.assertEqual(store.load(), Settings(tent_prompt=True))
        self.assertEqual(list(self.path.parent.glob(".settings.json.tmp-*")), [])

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

    def test_invalid_schemas_are_quarantined_even_with_same_timestamp(self):
        originals = [
            b'[]', b'{"version": 2, "tent_prompt": true}',
            b'{"version": 1, "tent_prompt": 1}',
            b'{"version": 1, "tent_prompt": true, "stand_prompt": "yes"}',
            b'{"version": 1, "tent_enabled": "yes", "tent_prompt": true}',
            b'{"version": 1, "tent_prompt": true, "sensor_calibration": [1, 0, 0]}',
            b'{"tent_prompt": true}',
        ]
        store = SettingsStore(self.path, time_source=lambda: 1_700_000_000.0)
        for original in originals:
            with self.subTest(original=original):
                self.path.write_bytes(original)
                self.assertEqual(store.load(), Settings())
                self.assertFalse(self.path.exists())
        files = self.path.parent.glob(CORRUPT_GLOB)
        self.assertCountEqual([path.read_bytes() for path in files], originals)
