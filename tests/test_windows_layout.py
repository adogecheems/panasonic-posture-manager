"""Windows installed bundle layout calculations."""
from pathlib import Path
import unittest

from panasonic_posture.windows.common.layout import distribution_root


class WindowsLayoutTests(unittest.TestCase):
    def test_installed_module_resolves_above_the_app_tree(self):
        module = Path('app/panasonic_posture/windows/hardware/machine_profile.py')
        self.assertEqual(distribution_root(module), Path.cwd().resolve())

    def test_unrelated_module_layout_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'product layout'):
            distribution_root('other/project/windows/domain/module.py')


if __name__ == '__main__':
    unittest.main()
