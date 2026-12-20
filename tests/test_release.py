"""Release metadata consistency checks."""

from __future__ import annotations

import re
import sys
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
CODE_ROOTS = (ROOT / "src", ROOT / "packaging", ROOT / "tests")
CODE_SUFFIXES = {".c", ".h", ".js", ".ps1", ".py", ".sh"}
INLINE_XML = re.compile(
    r"<\?xml\b|</?(?:arg|busconfig|Component(?:Group|Ref)?|Directory|"
    r"DirectoryRef|File|Fragment|interface|method|node|RemoveFolder|"
    r"ServiceControl|ServiceInstall|Shortcut(?:Property)?|signal|Wix)\b"
)
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from panasonic_posture import __version__  # noqa: E402
from panasonic_posture.build_info import display_version  # noqa: E402


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def match(pattern: str, text: str, label: str) -> str:
    found = re.search(pattern, text, re.MULTILINE)
    if found is None:
        raise AssertionError(f"cannot find {label}")
    return found.group(1)


class ReleaseMetadataTests(unittest.TestCase):
    def setUp(self) -> None:
        project = tomllib.loads(read("pyproject.toml"))
        self.project = project
        self.project_version = str(project["project"]["version"])
        self.pkgbuild = read("packaging/linux/aur/PKGBUILD")
        self.srcinfo = read("packaging/linux/aur/.SRCINFO")
        self.readme = read("README.md")

    def test_python_package_and_project_versions_match(self) -> None:
        self.assertEqual(self.project_version, __version__)

    def test_project_metadata_declares_both_supported_platforms(self) -> None:
        metadata = self.project["project"]
        classifiers = set(metadata["classifiers"])
        self.assertIn("Operating System :: Microsoft :: Windows", classifiers)
        self.assertIn("Operating System :: POSIX :: Linux", classifiers)
        self.assertIn("Windows 10/11", metadata["description"])
        self.assertIn("GNOME/KDE Plasma 6 Wayland", metadata["description"])

    def test_packaged_test_build_version_is_validated_and_display_only(self) -> None:
        self.assertEqual(
            display_version(f'{self.project_version}-build12'),
            f'{self.project_version}-build12',
        )
        self.assertEqual(display_version(), self.project_version)
        for invalid in (
            f'{self.project_version}-build0',
            f'{self.project_version}-build-1',
            '2.4.1-build12',
            f'{self.project_version}-build12\n',
            '',
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(display_version(invalid), self.project_version)

    def test_arch_package_version_and_source_tag_match(self) -> None:
        pkgver = match(r"^pkgver=(\S+)$", self.pkgbuild, "PKGBUILD pkgver")
        pkgrel = match(r"^pkgrel=(\S+)$", self.pkgbuild, "PKGBUILD pkgrel")
        srcinfo_version = match(
            r"^\s+pkgver = (\S+)$", self.srcinfo, ".SRCINFO pkgver"
        )
        srcinfo_pkgrel = match(
            r"^\s+pkgrel = (\S+)$", self.srcinfo, ".SRCINFO pkgrel"
        )
        srcinfo_tag = match(
            r"^\s+source = .*#tag=v(\S+)$",
            self.srcinfo,
            ".SRCINFO source tag",
        )
        self.assertIn("#tag=v${pkgver}", self.pkgbuild)
        self.assertEqual(pkgrel, srcinfo_pkgrel)
        self.assertEqual(
            {self.project_version, pkgver, srcinfo_version, srcinfo_tag},
            {self.project_version},
        )

    def test_ui_about_version_matches_release(self) -> None:
        settings_source = read(
            "src/panasonic_posture/linux/ui/settings.py"
        )
        self.assertIn("APP_VERSION = display_version()", settings_source)
        self.assertEqual(
            display_version(self.project_version),
            self.project_version,
        )

    def test_packaging_metadata_matches_the_release(self) -> None:
        self.assertIn(f"当前版本：{self.project_version}", self.readme)
        self.assertIn(f"**Current version: {self.project_version}**", read("README.en.md"))
        self.assertIn(f"現在のバージョン：{self.project_version}", read("README.ja.md"))
        for catalog in ("po/zh_CN.po", "po/ja.po"):
            with self.subTest(catalog=catalog):
                self.assertIn(
                    f'"Project-Id-Version: panasonic-posture-manager '
                    f'{self.project_version}\\n"',
                    read(catalog),
                )
        usage = read("MAINTENANCE.md")
        self.assertIn("panasonic-posture-manager", usage)
        self.assertIn("panasonic-posture-manager-bin", usage)

    def test_plasma_support_is_declared_experimental(self) -> None:
        self.assertIn("KDE Plasma 6", self.readme)
        self.assertIn("尚未实机验证", self.readme)
        self.assertIn("KDE Plasma 6 目前为实验性支持", self.readme)
        usage = read("MAINTENANCE.md")
        self.assertIn("KDE Plasma 6 Wayland 为实验性支持", usage)
        self.assertIn("尚未完成真实 Plasma 会话或真机验收", usage)

    def test_readme_avoids_maintainer_details(self) -> None:
        for detail in (
            "Wayland",
            "x86_64",
            "CFQV",
            "CF-QV",
            "MSI",
            "zh-CN",
            "en-US",
            "D-Bus",
            "RPC",
            "CSM",
            "ETW",
            "LocalSystem",
        ):
            with self.subTest(detail=detail):
                self.assertNotIn(
                    detail,
                    self.readme,
                    "README must describe user outcomes, not implementation details",
                )

    def test_current_release_has_notes_in_both_languages(self) -> None:
        notes = read(f"docs/releases/v{self.project_version}.md")
        chinese, english = notes.split("\n## English\n")
        self.assertTrue(chinese.startswith("## 简体中文\n"))
        self.assertRegex(chinese.removeprefix("## 简体中文\n"), r"[\u4e00-\u9fff]")
        self.assertRegex(english, r"[A-Za-z]{2,}")

    def test_release_inputs_exist(self) -> None:
        for relative in (
            "README.md",
            "LICENSE",
            "packaging/linux/aur/PKGBUILD",
            "packaging/linux/aur/.SRCINFO",
            "packaging/linux/aur/panasonic-posture-manager.install",
            "packaging/windows/scripts/build_msi.py",
            "packaging/windows/msi/Package.wxs",
            "packaging/windows/msi/LICENSE.rtf",
            "packaging/windows/msi/main-path-actions.js",
            "packaging/windows/msi/Setup.zh-CN.wxl",
            "packaging/windows/msi/Setup.en-US.wxl",
            "packaging/windows/msi/Setup.ja-JP.wxl",
            "src/panasonic_posture/linux/contracts/resources/dbus.xml",
            "MAINTENANCE.md",
        ):
            with self.subTest(relative=relative):
                self.assertTrue((ROOT / relative).is_file(), relative)

    def test_xml_documents_are_not_embedded_in_code(self):
        for root in CODE_ROOTS:
            for path in root.rglob("*"):
                if path.suffix.lower() not in CODE_SUFFIXES or not path.is_file():
                    continue
                with self.subTest(path=path.relative_to(ROOT)):
                    match = INLINE_XML.search(path.read_text(encoding="utf-8"))
                    self.assertIsNone(
                        match,
                        "XML documents belong in resource files or must be "
                        "constructed through the XML API",
                    )

    def test_release_placeholder_is_not_left_in_packaging(self) -> None:
        self.assertNotIn("TODO(RELEASE)", self.pkgbuild)


if __name__ == "__main__":
    unittest.main()
