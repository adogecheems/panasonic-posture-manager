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

if __name__ == '__main__':
    unittest.main()
