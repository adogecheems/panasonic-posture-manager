"""Keep platform payloads separate and shared artwork unambiguous."""

from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class RepositoryLayoutTests(unittest.TestCase):
    def test_payloads_live_under_their_platform_or_role(self):
        for folder, roles in {
            "packaging": {"common", "linux", "windows"},
            "packaging/windows": {"scripts", "dependencies", "msi", "service", "dev"},
            "data/assets": {"common", "windows"},
            "data/assets/common": {"branding", "icons", "postures"},
            "tests/integration": {"linux"},
            "tests/package": {"linux"},
            "tests/manual": {"linux", "windows"},
        }.items():
            with self.subTest(folder=folder):
                root = ROOT / folder
                payloads = {
                    path.relative_to(root).parts[0] for path in root.rglob("*")
                    if path.is_file() and "__pycache__" not in path.parts
                }
                self.assertEqual(payloads, roles)

    def test_native_sources_are_platform_specific(self):
        root = ROOT / "backend"
        self.assertEqual({p.relative_to(root).parts[0] for p in root.rglob("*.[ch]")},
                         {"linux", "windows"})

    def test_windows_artwork_does_not_shadow_or_duplicate_shared_files(self):
        common = ROOT / "data/assets/common"
        windows = ROOT / "data/assets/windows"
        shared = {path.relative_to(common): path.read_bytes()
                  for path in common.rglob("*") if path.is_file()}
        for path in windows.rglob("*"):
            if path.is_file():
                with self.subTest(path=path):
                    self.assertNotIn(path.relative_to(windows), shared)
                    self.assertNotIn(path.read_bytes(), shared.values())
