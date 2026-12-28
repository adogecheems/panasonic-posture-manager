"""Read-only Windows sensor diagnostics with fake process and JSON boundaries."""
import unittest
from unittest.mock import patch

from panasonic_posture.windows.hardware.probe import parse_sample, probe, SensorProbeError


def sample(**changes):
    value = dict(version=1, device='sensor-1', minimum_report_interval_ms=10,
                 timestamp='2026-11-08T12:00:00.0000000+00:00', x=0., y=0., z=-1.)
    value.update(changes)
    return value


class WindowsProbeTests(unittest.TestCase):
    def test_normalizes_g_without_changing_axis_signs(self):
        result = parse_sample(sample(x=.25, y=-.5, z=-1.))
        self.assertEqual(result['acceleration_g'], [.25, -.5, -1.])
        self.assertAlmostEqual(result['acceleration_m_s2'][0], 2.4516625)
        self.assertAlmostEqual(result['acceleration_m_s2'][1], -4.903325)
        self.assertAlmostEqual(result['acceleration_m_s2'][2], -9.80665)

    def test_rejects_missing_identity_and_untrusted_values(self):
        for changes in ({'version': True}, {'device': ''}, {'timestamp': None},
                        {'x': True}, {'y': float('nan')}, {'z': float('inf')},
                        {'x': 10**500},
                        {'minimum_report_interval_ms': -1}):
            with self.subTest(changes=changes), self.assertRaises(SensorProbeError):
                parse_sample(sample(**changes))

    def test_non_windows_and_unbounded_request_do_not_start_a_process(self):
        with patch('panasonic_posture.windows.hardware.probe.subprocess.run') as run:
            for count in (0, 101, True):
                with self.assertRaises(SensorProbeError):
                    probe(samples=count)
            with patch('panasonic_posture.windows.hardware.probe.sys.platform', 'linux'):
                with self.assertRaises(SensorProbeError):
                    probe(samples=1)
        run.assert_not_called()

if __name__ == '__main__':
    unittest.main()
