"""Windows product-family profiles and capability-based fallback."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from panasonic_posture.windows.hardware.machine_profile import resolve_windows_profile
from panasonic_posture.windows.hardware.sensor import SensorError
from panasonic_posture.windows.service.application import create_hardware_runtime
from tests.test_windows_sensor import frame


class WindowsMachineProfileTests(unittest.TestCase):
    def test_known_families_and_generic_fallback(self):
        for vendor, product, expected in (
            ('Panasonic Corporation', 'CFQV8', 'cfqv8'),
            ('Panasonic Corporation', 'CF-QV8-TEST', 'cfqv8'),
            (' Panasonic Corporation ', ' CFQV9-1L ', 'cfqv9'),
            ('Panasonic Corporation', 'CFQV1ANY', 'cfqv1'),
            ('Another Vendor', 'Convertible-1', 'generic'),
        ):
            with self.subTest(product=product):
                profile = resolve_windows_profile((vendor, product))
                self.assertEqual(profile.id, expected)
                self.assertEqual(profile.vendor, vendor.strip())
                self.assertEqual(profile.product, product.strip())
                self.assertEqual(profile.support_tier, 'compatible' if expected == 'generic' else 'validated')
                self.assertEqual(profile.accel_name, '' if expected == 'generic' else 'accel_3d')

    def test_installed_profile_selects_and_transforms_only_its_own_sensor(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        (root / 'panel.json').write_text(json.dumps({
            'match': 'Convertible', 'accel_name': 'Panel',
            'mount_matrix': [.7071, -.7071, 0., .7071, .7071, 0., 0., 0., 1.],
        }), encoding='utf-8')
        for product in ('Convertible', 'Other'):
            with self.subTest(product=product):
                profile = resolve_windows_profile(('Vendor', product), profile_dirs=[root])
                runtime = create_hardware_runtime(runtime=Mock(), settings=object(),
                                                 profile=profile, wake=Mock())
                self.addCleanup(runtime.engine.shutdown)
                self.addCleanup(runtime.sensor.close)
                runtime.sensor.clock = lambda: 50.
                sample = frame(candidates=['base', 'sensor-1'], candidate_names=['Base', 'Panel'],
                               x=1., z=0.)
                if product == 'Other':
                    with self.assertRaises(SensorError):
                        runtime.sensor._publish(sample, 50., 1000.1)
                    self.assertFalse(runtime.sensor.info.ready)
                else:
                    runtime.sensor._publish(sample, 50., 1000.1)
                    self.assertEqual(runtime.sensor.info.device, 'sensor-1')
                    self.assertAlmostEqual(runtime.sensor.reading().vector[1], .7071 * 9.80665)

    def test_unreadable_identity_still_uses_the_generic_capability_path(self):
        with patch(
            'panasonic_posture.windows.hardware.machine_profile.read_machine_identity',
            side_effect=OSError('BIOS identity unavailable'),
        ):
            profile = resolve_windows_profile()
        self.assertEqual(profile.id, 'generic')
        self.assertEqual(profile.support_tier, 'compatible')
