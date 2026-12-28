"""Tests for the privileged service composition root and lifecycle."""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests._test_support import require_linux

require_linux()

from panasonic_posture.frontend.state import PostureModel
from panasonic_posture.linux.contracts.state_codec import parse_state_snapshot
from panasonic_posture.linux.hardware.sysfs import SwitchReader
from panasonic_posture.model import HardwareStatus, Pose, SensorReading, SensorInfo
from panasonic_posture.linux.service.application import ServiceApplication
from tests.test_linux_sysfs import FakeDevices, make_input, switch_capabilities


class ApplicationTests(unittest.TestCase):
    def make(self, switch=None):
        sensor = mock.Mock(info=SensorInfo())
        sensor.reading.return_value = SensorReading()
        if switch is None:
            switch = mock.Mock()
            switch.read.return_value = (False, HardwareStatus.OK)
        config = Path(self.enterContext(tempfile.TemporaryDirectory())) / "settings.json"
        return ServiceApplication.create(
            stop=threading.Event(),
            config_path=config,
            profile=SimpleNamespace(id="cfqv8", support_tier="validated"),
            sensor=sensor,
            switch=switch,
            actuator=mock.Mock(error_code=None, state=None, running=False),
        )

    def test_folded_boot_takes_the_first_switch_sample_without_accelerometer_data(self):
        for when in ('present at boot', 'registered after startup'):
            with self.subTest(when=when), tempfile.TemporaryDirectory() as root:
                devices = FakeDevices({})
                now = 0.
                switch_name = "Intel HID switches"
                reader = SwitchReader(switch_name, sysfs_root=root,
                                      open_device=devices.open, ioctl_device=devices.ioctl,
                                      monotonic=lambda: now)
                app = self.make(reader)
                self.addCleanup(app.close)
                page = PostureModel()
                app.start()
                if when == 'registered after startup':
                    app.engine.tick(now)
                    page.update(parse_state_snapshot(app.engine.state_json()).to_dict(), now)
                    self.assertEqual(page.pose, 'unknown')
                    now += 0.1
                make_input(root, 'event2', switch_name,
                           capabilities=switch_capabilities())
                devices.devices['event2'] = {'name': switch_name, 'state': True}
                app.engine.tick(now)
                state = parse_state_snapshot(app.engine.state_json())
                self.assertIs(state.hardware, True)
                self.assertIs(state.hardware_status, HardwareStatus.OK)
                self.assertEqual(state.target.mode, 'hardware')
                self.assertIsNone(state.target.rotation)
                self.assertIsNone(state.applied)
                self.assertIs(state.pose, Pose.TABLET)
                page.update(state.to_dict(), now)
                self.assertEqual(page.pose, 'tablet')

    def test_suspend_releases_input_and_invalidates_the_switch(self):
        app = self.make()
        self.addCleanup(app.close)
        app.start()
        app.sensor.start.assert_called_once()
        app.sleep_event(True)
        app.switch.invalidate.assert_called_once()
        app.actuator.release.assert_called_once()
        self.assertTrue(app.engine.suspended)

    def test_close_stops_sensor_even_if_shutdown_fails(self):
        app = self.make()
        with mock.patch.object(app.engine, "shutdown", side_effect=RuntimeError("boom")):
            with self.assertLogs("panasonic_posture.linux.service.application", level="ERROR"):
                app.close()
        app.sensor.close.assert_called_once()
