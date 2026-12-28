"""Windows product-family profiles and capability-based fallback."""
import unittest
from unittest.mock import patch

from panasonic_posture.windows.hardware.machine_profile import resolve_windows_profile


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

    def test_unreadable_identity_still_uses_the_generic_capability_path(self):
        with patch(
            'panasonic_posture.windows.hardware.machine_profile.read_machine_identity',
            side_effect=OSError('BIOS identity unavailable'),
        ):
            profile = resolve_windows_profile()
        self.assertEqual(profile.id, 'generic')
        self.assertEqual(profile.support_tier, 'compatible')
