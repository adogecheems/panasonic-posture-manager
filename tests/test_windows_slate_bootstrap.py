"""Startup CSM reads are allowed only when no software lease is pending."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from panasonic_posture.windows.hardware.convertible_slate import SlateError
from panasonic_posture.windows.hardware.slate_bootstrap import (
    StartupPhysicalBaseline,
    read_bootstrap_slate_state,
)
from panasonic_posture.model import SensorReading


class SlateBootstrapTests(unittest.TestCase):
    def test_untrusted_journals_are_not_mutated_and_prevent_device_access(self):
        lease = b'{"version":1,"original":false,"desired":true}'
        for case, payloads in (
            ('corrupt', [b'{']),
            ('oversized', [b' ' * 8192 + lease]),
            ('ambiguous', [lease, lease]),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                users = Path(directory)
                journals = []
                for index, payload in enumerate(payloads):
                    path = users / str(index) / 'AppData/Local/PanasonicPostureManager/native-display-slate.json'
                    path.parent.mkdir(parents=True)
                    path.write_bytes(payload)
                    journals.append(path)
                device = Mock()
                with self.assertRaises(SlateError):
                    read_bootstrap_slate_state(users_root=users, device_factory=device)
                device.assert_not_called()
                self.assertEqual([path.read_bytes() for path in journals], payloads)

    def test_resume_requires_new_samples_and_a_complete_stability_window(self):
        now, stamp = [10.], [9.9]
        sensor = Mock()
        sensor.reading.side_effect = lambda: SensorReading((0., -9.5, -2.), stamp[0], 'iio')
        baseline = StartupPhysicalBaseline(
            slate_reader=lambda: None, sensor=sensor, clock=lambda: now[0], minimum_stamp=10.,
        )
        self.assertIsNone(baseline())
        stamp[0] = now[0] = 10.1
        self.assertIsNone(baseline())
        now[0] = 10.7
        self.assertIsNone(baseline(), 'one repeated sample cannot establish stability')
        stamp[0] = now[0]
        self.assertIs(baseline(), False)

    def test_only_stable_non_tablet_geometry_can_resolve_an_ambiguous_baseline(self):
        for slate, vector, expected in (
            (True, (0., 0., -9.81), False),
            (None, (0., -9.5, -2.), False),
            (None, (0., 0., 9.81), None),
        ):
            with self.subTest(slate=slate, vector=vector):
                sensor = Mock()
                baseline = StartupPhysicalBaseline(slate_reader=lambda: slate, sensor=sensor, clock=lambda: now)
                for tick in range(8):
                    now = tick / 10
                    sensor.reading.return_value = SensorReading(vector, now, 'iio')
                    result = baseline()
                    if expected is None:
                        self.assertIsNone(result)
                self.assertIs(result, expected)

    def test_clean_tablet_indicator_establishes_startup_without_a_fold_event(self):
        for reading in (SensorReading((0., 0., 9.81), 10., 'iio'),
                        SensorReading(None, None, 'iio'),
                        SensorReading((0., 0., -9.81), 1., 'iio')):
            with self.subTest(reading=reading):
                sensor = Mock()
                sensor.reading.return_value = reading
                reader = Mock(return_value=True)
                baseline = StartupPhysicalBaseline(
                    slate_reader=reader, sensor=sensor, clock=lambda: 10.,
                )
                self.assertIs(baseline(), True)
                self.assertIs(baseline(), True)
                reader.assert_called_once_with()

    def test_pending_lease_cannot_establish_tablet_startup_from_geometry(self):
        with tempfile.TemporaryDirectory() as directory:
            users = Path(directory)
            journal = users / 'user/AppData/Local/PanasonicPostureManager/native-display-slate.json'
            journal.parent.mkdir(parents=True)
            journal.write_text('{"version":1,"original":true,"desired":true}', encoding='utf-8')
            device = Mock()
            now = [0.]
            sensor = Mock()
            sensor.reading.side_effect = lambda: SensorReading((0., 0., 9.81), now[0], 'iio')
            baseline = StartupPhysicalBaseline(
                slate_reader=lambda: read_bootstrap_slate_state(users_root=users, device_factory=device),
                sensor=sensor, clock=lambda: now[0],
            )
            for _ in range(8):
                self.assertIsNone(baseline())
                now[0] += .1
            device.assert_not_called()

    def test_lost_sensor_does_not_clear_an_observed_startup_conflict(self):
        for reading in (SensorReading(None, None, 'iio'),
                        SensorReading((0., 0., 0.), .1, 'iio')):
            with self.subTest(reading=reading):
                sensor = Mock()
                sensor.reading.side_effect = [SensorReading((0., 0., -9.81), .1, 'iio'), reading]
                baseline = StartupPhysicalBaseline(
                    slate_reader=lambda: True, sensor=sensor, clock=lambda: .1,
                )
                self.assertIsNone(baseline())
                self.assertIsNone(baseline())

if __name__ == '__main__':
    unittest.main()
