"""Version, release notes and installation metadata shipped to users."""

import re
import runpy
import unittest
from pathlib import Path

from panasonic_posture import __version__
from panasonic_posture.build_info import display_version

ROOT = Path(__file__).resolve().parents[1]


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


class ReleaseMetadataTests(unittest.TestCase):
    def test_release_version_agrees_across_runtime_docs_and_packages(self):
        # Use the same preflight as the builders for the project, AUR and runtime.
        release = runpy.run_path(str(ROOT / "packaging/common/release_version.py"))
        version = release["release_version"]()
        self.assertEqual(version, __version__)
        for filename, label in (
            ("README.en.md", "Current version: "),
            ("README.ja.md", "現在のバージョン："),
            ("po/zh_CN.po", "Project-Id-Version: panasonic-posture-manager "),
            ("po/ja.po", "Project-Id-Version: panasonic-posture-manager "),
        ):
            with self.subTest(file=filename):
                self.assertRegex(read(filename), re.escape(label + version) + r"(?![.\d-])")

    def test_aur_metadata_matches_the_tag_and_does_not_run_the_test_suite(self):
        recipe = read("packaging/linux/aur/PKGBUILD")
        info = read("packaging/linux/aur/.SRCINFO")
        release = re.search(r"^pkgrel=(\S+)$", recipe, re.MULTILINE)[1]
        self.assertIn(f"pkgrel = {release}", [line.strip() for line in info.splitlines()])
        self.assertRegex(info, rf"(?m)^\s*source = .*#tag=v{re.escape(__version__)}$")
        self.assertNotRegex(recipe, r"(?m)^\s*(?:function\s+check\b|check\s*\(|make\s+check\b)")

    def test_build_label_is_display_only_and_tied_to_this_release(self):
        valid = f"{__version__}-build12"
        self.assertEqual(display_version(valid), valid)
        self.assertEqual(display_version(), __version__)
        for raw in (f"{__version__}-build0", f"{__version__}-build-1", "0.0.0-build1", valid + "\n", ""):
            with self.subTest(label=raw):
                self.assertEqual(display_version(raw), __version__)

    def test_current_release_has_notes_in_both_languages(self):
        notes = read(f"docs/releases/v{__version__}.md")
        chinese, english = notes.split("\n## English\n")
        self.assertTrue(chinese.startswith("## 简体中文\n"))
        self.assertRegex(chinese.removeprefix("## 简体中文\n"), r"[\u4e00-\u9fff]")
        self.assertRegex(english, r"[A-Za-z]{2,}")
