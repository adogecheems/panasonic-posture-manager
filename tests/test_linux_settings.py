"""Tests for :mod:`panasonic_posture.linux.service.settings`."""

from __future__ import annotations

import json
import stat
import tempfile
import unittest
from pathlib import Path

from tests._test_support import require_linux

require_linux()

from panasonic_posture.linux.service.settings import Settings, SettingsStore

CORRUPT_GLOB = "settings.json.corrupt-*"


class SettingsLoadTests(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.path = Path(self._directory.name) / "settings.json"

    def test_private_settings_round_trip(self):
        path = self.path.parent / "nested" / "settings.json"
        settings = Settings(tent_enabled=False, tent_prompt=False, stand_prompt=True,
                            sensor_calibration=(1., 0., 0., 0., 1., 0., 0., 0., 1.))
        SettingsStore(path).save(settings)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(path.read_text())["version"], 1)
        self.assertEqual(SettingsStore(path).load(), settings)

    def test_legacy_defaults_and_retired_preference(self):
        for extra in ({}, {"stand_prompt": False}, {"suspend_touch_wake": True}):
            with self.subTest(extra=extra):
                data = {"version": 1, "tent_prompt": True, **extra}
                self.path.write_text(json.dumps(data), encoding="utf-8")
                store = SettingsStore(self.path)
                settings = store.load()
                self.assertEqual(settings, Settings())
                self.assertEqual(list(self.path.parent.glob(CORRUPT_GLOB)), [])
                store.save(settings)
                self.assertNotIn("suspend_touch_wake", json.loads(self.path.read_text()))

    def test_invalid_schemas_are_quarantined_even_with_same_timestamp(self):
        originals = [
            b'\xff\xfe', b'[]', b'{"version": 2, "tent_prompt": true}',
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
