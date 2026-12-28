"""Windows application payload assembly, independent of portable ZIP policy."""
import codecs
import importlib.util
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('windows_build', ROOT / 'packaging/windows/scripts/build.py')
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


def runtime_inputs(root):
    """Small on-disk runtime shared by application and MSI staging tests."""
    runtime, dependencies = root / 'python', root / 'dependencies'
    for name in ('python.exe', 'pythonw.exe', 'LICENSE.txt', 'Lib/os.py', 'Lib/a&b.py'):
        path = runtime / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    for name in (
        'PyQt6/__init__.py', 'qfluentwidgets/__init__.py', 'qframelesswindow/__init__.py',
        'Qt-1.dist-info/licenses/LICENSE', 'winrt/_winrt.cp313-win_amd64.pyd',
        'pywin32_system32/pywintypes312.dll', 'pywin32_system32/pythoncom312.dll',
        *builder.WINRT_REQUIRED_FILES, *builder.PYWIN32_REQUIRED_FILES,
    ):
        path = dependencies / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    return runtime, dependencies


class WindowsPackagingTests(unittest.TestCase):
    def test_packaged_powershell_with_non_ascii_is_utf8_bom(self):
        for script in sorted((ROOT / 'packaging/windows').rglob('*.ps1')):
            with self.subTest(script=script.relative_to(ROOT).as_posix()):
                source = script.read_bytes()
                if not source.isascii():
                    self.assertTrue(
                        source.startswith(codecs.BOM_UTF8),
                        'Windows PowerShell 5.1 must recognize non-ASCII '
                        'script source as UTF-8',
                    )

    def test_unchecked_bytecode_tracks_source_edits_between_builds(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'module.py'
            installed = 'app/module.py'
            for contents in (b'VALUE = 1', b'VALUE = 2'):
                with self.subTest(contents=contents):
                    source.write_bytes(contents)
                    compiled = builder._compiled_bytecode(source, installed)
                    self.assertEqual(compiled[8:16], importlib.util.source_hash(contents))
            source.write_bytes(b'VALUE =')
            with self.assertRaisesRegex(ValueError, 'cannot compile packaged source'):
                builder._compiled_bytecode(source, installed)

    def test_payload_contains_resources_licenses_and_isolated_runtimes(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime, dependencies = runtime_inputs(Path(directory))
            (dependencies / 'PyQt6-6.8.1.dist-info').mkdir()
            for path in (
                runtime / 'Lib/site-packages/host_secret.py',
                runtime / 'Scripts/pip.exe',
                runtime / 'Lib/turtledemo/turtle.py',
                runtime / 'Lib/idlelib/idle_test/test_private.py',
                dependencies / 'win32com/test/test_private.py',
                dependencies / 'win32com/demos/demo.py',
                dependencies / 'qfluentwidgets/tests/test_private.py',
                dependencies / 'PyQt6/Qt6/qml/Unused/asset.png',
            ):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            files = builder.application_files(runtime, dependencies)
            for name in ('postures/laptop.svg', 'branding/lets-note-window-icon.png',
                         'icons/work.mmoe.panasonic.PostureManager.png'):
                self.assertEqual(files['data/assets/' + name], ROOT / 'data/assets/common' / name)
            for name in (
                'app/panasonic_posture/windows/ui/posture.xml',
                'runtime/Lib/site-packages/winrt/windows/ui/notifications/_table.pywinrt',
                'runtime/Lib/site-packages/winrt/windows/data/xml/dom/_table.pywinrt',
                'runtime/Lib/site-packages/Qt-1.dist-info/licenses/LICENSE',
                'runtime/Lib/site-packages/win32/win32api.pyd',
                'runtime/Lib/site-packages/win32comext/shell/shell.pyd',
                'runtime/Lib/site-packages/pywin32_system32/pywintypes312.dll',
                'data/assets/icons/work.mmoe.panasonic.PostureManager.ico',
            ):
                self.assertIn(name, files)
            self.assertFalse(any(name.startswith('data/assets/installer/') for name in files))
            self.assertEqual(
                files['runtime/Lib/site-packages/PyQt6-6.8.1.dist-info/LICENSE'],
                ROOT / 'packaging/windows/dependencies/PyQt6-LICENSE',
            )
            for fragment in ('host_secret', 'pip.exe', '/qml/', '/test/', '/tests/', '/demos/',
                             '/turtledemo/', '/idle_test/', 'app/panasonic_posture/linux/'):
                with self.subTest(excluded=fragment):
                    self.assertFalse(any(fragment in name for name in files))
            self.assertLess(max(map(len, files)), 240)
            project_bytecode = (
                'app/panasonic_posture/windows/ui/__pycache__/'
                f'launcher.{sys.implementation.cache_tag}.pyc'
            )
            ui_bytecode = (
                'runtime/Lib/site-packages/qfluentwidgets/'
                f'__pycache__/__init__.{sys.implementation.cache_tag}.pyc'
            )
            self.assertIn(project_bytecode, files)
            self.assertIn(ui_bytecode, files)
            for name in files:
                if name.endswith('.pyc'):
                    source = importlib.util.source_from_cache(str(Path(name)))
                    self.assertIn(Path(source).as_posix(), files)
            compiled = files[project_bytecode]
            self.assertIsInstance(compiled, bytes)
            self.assertEqual(
                int.from_bytes(compiled[4:8], 'little'),
                1,  # Unchecked hash flag: never consult source mtime at runtime.
            )
            self.assertIn(b'../app', files['runtime/python._pth'])
            self.assertIn(b'Lib/site-packages', files['runtime/python._pth'])
            self.assertEqual(files['runtime/python-hardware._pth'],
                             b'Lib\nDLLs\n../app\n')

    def test_incomplete_payload_is_rejected_before_staging(self):
        for missing, reason in (
            ('python/pythonw.exe', 'runtime is missing'),
            ('dependencies/Qt-1.dist-info/licenses/LICENSE', 'license metadata is missing'),
            ('dependencies/winrt/windows/ui/notifications/_table.pywinrt', 'WinRT'),
            ('dependencies/win32/win32api.pyd', 'missing pywin32'),
            ('dependencies/pywin32_system32/pywintypes312.dll', 'missing pywin32'),
        ):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                runtime, dependencies = runtime_inputs(root)
                (root / missing).unlink()
                with patch.object(builder, 'sys', SimpleNamespace(platform='win32')):
                    with self.assertRaisesRegex(ValueError, reason):
                        builder.application_files(runtime, dependencies)
