"""Enforce the platform boundaries on imports actually used by the package."""

import ast
from importlib.util import resolve_name
from pathlib import Path
import sys
import tomllib
import unittest


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src/panasonic_posture"

# Each domain can also import its own modules and the shared implementation.
DEPENDENCIES = {
    "linux": {
        "app": {"ui"},
        "contracts": set(),
        "hardware": {"contracts"},
        "service": {"contracts", "hardware"},
        "session": {"contracts"},
        "ui": {"contracts", "session"},
    },
    "windows": {
        "app": {"common"},
        "common": set(),
        "hardware": {"common", "ipc"},
        "ipc": {"common"},
        "service": {"common", "hardware", "ipc"},
        "session": {"common", "hardware", "ipc"},
        "ui": {"app", "common", "ipc"},
    },
}


def imports(path, modules):
    package = ".".join(path.parent.relative_to(SOURCE.parent).parts)
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            yield base
            # "from .. import service" names a module, but "import Target" may name a class.
            for alias in node.names:
                child = f"{base}.{alias.name}"
                if child in modules:
                    yield child


class PlatformImportTests(unittest.TestCase):
    def test_platform_packages_have_only_the_declared_domains(self):
        for platform, domains in DEPENDENCIES.items():
            with self.subTest(platform=platform):
                root = SOURCE / platform
                self.assertEqual({p.name for p in root.glob("*.py")}, {"__init__.py"})
                self.assertEqual({p.relative_to(root).parts[0] for p in root.glob("*/**/*.py")},
                                 set(domains))

    def test_static_imports_respect_platform_and_domain_boundaries(self):
        paths = sorted(SOURCE.rglob("*.py"))
        modules = {".".join(p.relative_to(SOURCE.parent).with_suffix("").parts).removesuffix(".__init__")
                   for p in paths}
        for path in paths:
            relative = path.relative_to(SOURCE)
            platform = relative.parts[0]
            with self.subTest(file=relative):
                for name in set(imports(path, modules)):
                    root, *parts = name.split(".")
                    if root != "panasonic_posture":
                        if platform == "frontend":
                            self.assertIn(root, sys.stdlib_module_names)
                        if platform == "windows":
                            self.assertNotEqual(root, "gi")
                        continue
                    self.assertIn(name, modules)
                    if not parts or parts[0] not in DEPENDENCIES:
                        continue
                    self.assertEqual(parts[0], platform, name)
                    if len(parts) > 1 and len(relative.parts) > 2:
                        domain = relative.parts[1]
                        self.assertIn(parts[1], DEPENDENCIES[platform][domain] | {domain}, name)

    def test_linux_wheel_exposes_the_ui_probe_and_dbus_resources(self):
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(project["project"]["scripts"], {
            "panasonic-posture-manager": "panasonic_posture.linux.app.cli:launch_ui",
            "panasonic-posture-manager-probe": "panasonic_posture.linux.hardware.probe:main",
        })
        self.assertEqual(project["tool"]["setuptools"]["package-data"],
                         {"panasonic_posture.linux.contracts.resources": ["*.xml"]})
        self.assertTrue((SOURCE / "linux/contracts/resources/dbus.xml").is_file())
