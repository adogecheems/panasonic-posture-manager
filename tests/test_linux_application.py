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
from panasonic_posture.linux.hardware.profile import load_profile
from panasonic_posture.linux.hardware.sysfs import SwitchReader
from panasonic_posture.linux.service import application
from panasonic_posture.model import HardwareStatus, Pose, SensorReading, SensorInfo
from tests.test_linux_sysfs import FakeDevices, make_input, switch_capabilities


class ApplicationTests(unittest.TestCase):
    def make(self, switch, *, name=None, development=False, profile=None):
        sensor = mock.Mock(info=SensorInfo())
        sensor.reading.return_value = SensorReading()
        config = Path(self.enterContext(tempfile.TemporaryDirectory())) / "settings.json"
        return application.ServiceApplication.create(
            stop=threading.Event(),
            config_path=config,
            profile=profile or SimpleNamespace(id="generic", support_tier="compatible", switch_name=name),
            development=development,
            sensor=sensor,
            switch=switch,
            actuator=mock.Mock(error_code=None, state=None, running=False),
        )

    def test_profile_tunes_detection_without_restricting_other_devices(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (directory / "custom.json").write_text(
            '{"match":"Custom","policy":{"tent_min_pitch":75}}', encoding="utf-8")
        for product, expected in (("Custom", "laptop"), ("Other", "tent")):
            with self.subTest(product=product):
                profile = load_profile(("Vendor", product), directory)
                switch = mock.Mock()
                switch.read.return_value = (False, HardwareStatus.OK)
                with mock.patch.object(application, "linux_sample_clock", return_value=0.) as clock:
                    app = self.make(switch, profile=profile)
                self.addCleanup(app.close)
                app.start()
                for stamp in (0., 0.5, 1.):
                    clock.return_value = stamp
                    app.sensor.reading.return_value = SensorReading((0., -9.2, -3.35), stamp)
                    app.engine.tick(stamp)
                self.assertEqual(app.engine.state.target.mode, expected)
                self.assertIsNone(app.engine.state.applied)
                switch.read.return_value = (True, HardwareStatus.OK)
                app.engine.tick(1.1)
                self.assertEqual(app.engine.state.target.mode, "hardware")

    def boot(self, sample, *, reader=None, switch=None, **options):
        if reader is None:
            reader = mock.Mock()
            reader.read.return_value = (False, HardwareStatus.ABSENT)
        self.enterContext(mock.patch.object(application, 'SwitchReader', return_value=reader))
        take = self.enterContext(mock.patch.object(application, 'take_boot_sample', return_value=sample))
        source = self.enterContext(mock.patch.object(
            application, 'event_device', return_value=application.EventSource(b'HIDD', b'original')
        ))
        app = self.make(switch, **options)
        if not options.get("development") and switch is None:
            source.assert_called_once_with()
            source.reset_mock()
        self.addCleanup(app.close)
        return app, reader, take, source

    def test_boot_reading_survives_rescans_until_the_first_physical_event(self):
        for folded, name, actual in (
            (True, None, "Intel HID switches"),
            (False, "Intel HID switches", "Intel HID switches"),
            (True, "Intel HID switches", "Renamed hinge"),
            (False, "Other hinge", "Renamed hinge"),
        ):
            with self.subTest(folded=folded), tempfile.TemporaryDirectory() as root:
                devices = FakeDevices({})
                now = 0.
                reader = SwitchReader(name, sysfs_root=root, open_device=devices.open,
                                      ioctl_device=devices.ioctl, monotonic=lambda: now)
                app, _, take, _ = self.boot(folded, reader=reader, name=name)
                app.start()
                page = PostureModel()
                for now in (0., 5.):
                    app.engine.tick(now)
                    state = parse_state_snapshot(app.engine.state_json())
                    self.assertIs(state.hardware, folded)
                    self.assertIs(state.hardware_status, HardwareStatus.OK)
                    self.assertIsNone(state.applied)
                    page.update(state.to_dict(), now)
                    self.assertEqual(page.pose, 'tablet' if folded else 'laptop')
                    if folded:
                        self.assertEqual(state.target.mode, 'hardware')
                        self.assertIs(state.pose, Pose.TABLET)
                make_input(root, 'event3', actual, capabilities=switch_capabilities())
                devices.devices['event3'] = {'name': actual, 'state': not folded}
                now += 0.1
                app.engine.tick(now)
                self.assertIs(app.engine.state.hardware, not folded)
                self.assertIs(app.engine.state.hardware_status, HardwareStatus.OK)
                take.assert_called_once_with(application.EventSource(b'HIDD', b'original'))

    def test_mixed_switch_retires_boot_sample_without_becoming_a_grab_candidate(self):
        with tempfile.TemporaryDirectory() as root:
            devices = FakeDevices({})
            reader = SwitchReader(sysfs_root=root, open_device=devices.open,
                                  ioctl_device=devices.ioctl, rescan_seconds=0)
            app, _, _, _ = self.boot(True, reader=reader)
            self.assertEqual(app.switch.read(), (True, HardwareStatus.OK))
            make_input(root, "event1", "Mixed hinge", capabilities=switch_capabilities(ev="23"))
            self.assertEqual(app.switch.read(), (None, HardwareStatus.READ_ERROR))
            Path(root, "event1").rename(Path(root, "gone"))
            self.assertEqual(app.switch.read(), (False, HardwareStatus.ABSENT))
            self.assertFalse(devices.opened)

    def test_switch_result_retires_boot_sample_even_if_the_node_disappears(self):
        for value, status in ((False, HardwareStatus.OK), (None, HardwareStatus.AMBIGUOUS),
                              (None, HardwareStatus.PERMISSION), (None, HardwareStatus.READ_ERROR)):
            with self.subTest(status=status):
                app, reader, _, source = self.boot(True)
                reader.read.side_effect = [(value, status), (False, HardwareStatus.ABSENT)]
                self.assertEqual(app.switch.read(), (value, status))
                self.assertEqual(app.switch.read(), (False, HardwareStatus.ABSENT))
                source.assert_not_called()

    def test_boot_reading_cannot_survive_suspend_source_loss_or_exception(self):
        for failure in ('suspend', 'unbound', 'replaced', 'read error', 'source error'):
            with self.subTest(failure=failure):
                app, reader, take, source = self.boot(True)
                self.assertEqual(app.switch.read(), (True, HardwareStatus.OK))
                if failure == 'suspend':
                    app.sleep_event(True)
                    app.sleep_event(False)
                    self.assertEqual(reader.invalidate.call_count, 2)
                elif failure in ('unbound', 'replaced'):
                    original = source.return_value
                    source.return_value = None if failure == 'unbound' else application.EventSource(
                        b'HIDD', b'replacement')
                    self.assertEqual(app.switch.read(), (False, HardwareStatus.ABSENT))
                    source.return_value = original
                else:
                    failing = source if failure == 'source error' else reader.read
                    failing.side_effect = OSError('device lost')
                    with self.assertRaises(OSError):
                        app.switch.read()
                    failing.side_effect = None
                self.assertEqual(app.switch.read(), (False, HardwareStatus.ABSENT))
                take.assert_called_once_with(application.EventSource(b'HIDD', b'original'))

    def test_only_default_production_reader_can_use_a_compatible_boot_sample(self):
        for options in ({'switch': mock.Mock()}, {'development': True}, {}):
            with self.subTest(options=options):
                app, reader, take, source = self.boot(True if options else None, **options)
                self.assertIs(app.switch, options.get('switch', reader))
                self.assertEqual(take.call_count, 0 if options else 1)
                source.assert_not_called()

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
        app = self.make(mock.Mock())
        self.addCleanup(app.close)
        app.start()
        app.sensor.start.assert_called_once()
        app.sleep_event(True)
        app.switch.invalidate.assert_called_once()
        app.actuator.release.assert_called_once()
        self.assertTrue(app.engine.suspended)

    def test_close_stops_sensor_even_if_shutdown_fails(self):
        app = self.make(mock.Mock())
        with mock.patch.object(app.engine, "shutdown", side_effect=RuntimeError("boom")):
            with self.assertLogs("panasonic_posture.linux.service.application", level="ERROR"):
                app.close()
        app.sensor.close.assert_called_once()
