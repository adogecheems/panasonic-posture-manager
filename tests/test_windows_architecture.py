"""Import-boundary checks for the refactored Windows layers."""
from pathlib import Path
import subprocess
import sys
import unittest

SOURCE = Path(__file__).resolve().parents[1] / 'src'


class WindowsArchitectureTests(unittest.TestCase):
    def test_unprivileged_and_background_imports_remain_isolated(self):
        # Check transitive imports in fresh interpreters. Static domain
        # boundaries are covered by test_platform_imports.
        for entry, excluded in (
            ('ipc.client', ('panasonic_posture.windows.service', 'panasonic_posture.windows.session')),
            ('service.runtime', ('panasonic_posture.windows.ui', 'panasonic_posture.windows.session')),
            ('ui.launcher', ('panasonic_posture.windows.ui.app', 'qfluentwidgets', 'qframelesswindow')),
        ):
            with self.subTest(entry=entry):
                script = (
                    f"import sys\nsys.path.insert(0, {str(SOURCE)!r})\n"
                    f"import panasonic_posture.windows.{entry}\n"
                    f"assert not set({excluded!r}).intersection(sys.modules)"
                )
                result = subprocess.run(
                    [sys.executable, '-S', '-c', script],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
