"""Build and release regressions exercised on temporary inputs."""

import hashlib
import io
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from textwrap import dedent

from panasonic_posture import __version__

ROOT = Path(__file__).resolve().parents[1]
LINUX = ROOT / "packaging/linux"


class DistributionPackagingTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'linux', 'Debian packaging requires Linux')
    def test_deb_build_isolates_wheel_and_preserves_unrelated_outputs_on_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = root / 'packaging/linux/scripts'
            scripts.mkdir(parents=True)
            shutil.copyfile(ROOT / 'packaging/linux/scripts/build-deb.sh', scripts / 'build-deb.sh')
            for name in ('Makefile', 'pyproject.toml', 'LICENSE', 'README.md'):
                shutil.copyfile(ROOT / name, root / name)
            (root / 'LICENSE').chmod(0o755)
            shutil.copytree(ROOT / 'po', root / 'po')
            existing = ('build/lib/stale.py', 'dist/windows/previous.msi',
                        'dist/panasonic_posture_manager-1.2.3-old.whl',
                        'src/panasonic_posture/__init__.py')
            for name in existing:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('preserve me', encoding='utf-8')

            # Stop at staging after checking the wheel chosen by the real build script.
            commands = root / 'bin'
            commands.mkdir()
            (commands / 'dpkg').write_text('#!/bin/sh\necho amd64\n')
            (commands / 'python3').write_text('''#!/bin/sh
if [ "$1" != -m ]; then echo 1.2.3; exit 0; fi
test "$2" = build && test -f src/panasonic_posture/__init__.py || exit 1
test -f LICENSE && test ! -x LICENSE || exit 1
test ! -f build/lib/stale.py || exit 1
mkdir -p dist
echo fresh > dist/panasonic_posture_manager-1.2.3-new.whl
''')
            for program in commands.iterdir():
                program.chmod(0o755)
            (scripts / 'stage-install-tree.sh').write_text('grep -qx fresh "$2" && exit 42\n')
            result = subprocess.run(
                ['bash', str(scripts / 'build-deb.sh')], cwd=root,
                env=dict(os.environ, PATH=f"{commands}:{os.environ['PATH']}",
                         MAKEFLAGS='', CC='true', MSG_FMT='true'),
                text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(result.returncode, 42, result.stdout + result.stderr)
            self.assertTrue(os.access(root / 'LICENSE', os.X_OK))
            for name in existing:
                with self.subTest(name=name):
                    self.assertEqual((root / name).read_text(), 'preserve me')

    def test_staged_linux_assets_match_shared_sources(self):
        bash = shutil.which('bash')
        if bash is None and sys.platform == 'win32':
            candidate = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Git/bin/bash.exe'
            bash = str(candidate) if candidate.is_file() else None
        if bash is None:
            self.skipTest('Bash is unavailable')
        # Exercise the real staging script. Only the wheel installer and its
        # prerequisite build outputs are fixtures; no package is installed.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copytree(ROOT / 'data', root / 'data')
            shutil.copytree(LINUX, root / 'packaging/linux')
            for name in ('backend/linux/relay', 'locale/zh_CN/LC_MESSAGES/panasonic-posture-manager.mo',
                         'locale/ja/LC_MESSAGES/panasonic-posture-manager.mo',
                         'fixture.whl', 'LICENSE'):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('#!/usr/bin/env bash\nexit 0\n', encoding='utf-8', newline='\n')
                path.chmod(0o755)
            installer = root / 'fixture-bin/python3'
            installer.parent.mkdir()
            installer.write_text('''#!/usr/bin/env bash
if [[ $1 == -c ]]; then exit 1; fi
while [[ $# -gt 0 ]]; do
  if [[ $1 == --destdir ]]; then shift; destdir=$1; fi
  shift
done
mkdir -p "$destdir/usr/bin"
for name in panasonic-posture-manager panasonic-posture-manager-probe; do
  printf '#!/usr/local/bin/python\\n' > "$destdir/usr/bin/$name"
done
''', encoding='utf-8', newline='\n')
            installer.chmod(0o755)
            command = 'PATH="$PWD/fixture-bin:$PATH" bash packaging/linux/scripts/stage-install-tree.sh stage fixture.whl'
            result = subprocess.run([bash, '-c', command], cwd=root, text=True,
                                    capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            units = root / 'stage/usr/lib/systemd/system'
            for name in ('panasonic-posture-manager.service', 'panasonic-posture-manager-fold.service'):
                with self.subTest(unit=name):
                    self.assertEqual((units / name).read_bytes(), (LINUX / 'systemd' / name).read_bytes())
            for name in ('panasonic-posture-manager', 'panasonic-posture-manager-probe'):
                entry = root / 'stage/usr/bin' / name
                self.assertEqual(entry.read_bytes().splitlines()[0], b'#!/usr/bin/python3')
            for language in ('zh_CN', 'ja'):
                catalog = Path(language) / 'LC_MESSAGES/panasonic-posture-manager.mo'
                self.assertEqual(
                    (root / 'stage/usr/share/locale' / catalog).read_bytes(),
                    (root / 'locale' / catalog).read_bytes(),
                )
            assets = root / 'stage/usr/share/panasonic-posture-manager/assets'
            sources = ROOT / 'data/assets/common'
            expected = {path.relative_to(sources) for path in sources.rglob('*') if path.is_file()}
            self.assertEqual({path.relative_to(assets) for path in assets.rglob('*') if path.is_file()}, expected)
            for name in expected:
                self.assertEqual((assets / name).read_bytes(), (sources / name).read_bytes())
            self.assertEqual(
                (root / 'stage/usr/share/icons/hicolor/512x512/apps/work.mmoe.panasonic.PostureManager.png').read_bytes(),
                (sources / 'icons/work.mmoe.panasonic.PostureManager.png').read_bytes(),
            )

    def test_boot_fold_check_is_optional_and_isolates_module_access(self):
        name = 'panasonic-posture-manager-fold.service'
        daemon = (LINUX / 'systemd/panasonic-posture-manager.service').read_text().splitlines()
        self.assertIn(f'Wants={name}', daemon)
        self.assertTrue(any(line.startswith('After=') and name in line[6:].split() for line in daemon))
        self.assertFalse(any(line.startswith('Requires=') and name in line for line in daemon))
        self.assertIn('ReadWritePaths=-/run/panasonic-posture-manager-fold', daemon)
        self.assertIn('CapabilityBoundingSet=', daemon)
        self.assertIn('ProtectKernelModules=yes', daemon)
        self.assertNotIn('ec_sys', (LINUX / 'modules-load.d/uinput.conf').read_text().split())

        helper = (LINUX / 'systemd' / name).read_text().splitlines()
        for setting in (
            'Type=oneshot', 'CapabilityBoundingSet=CAP_SYS_MODULE', 'NoNewPrivileges=yes',
            'PrivateDevices=yes', 'ProtectSystem=strict', 'UMask=0077',
            'RuntimeDirectory=panasonic-posture-manager-fold', 'RuntimeDirectoryMode=0700',
            'RuntimeDirectoryPreserve=yes',
            'ExecStart=/usr/bin/python3 -B -s -P -m panasonic_posture.linux.service.boot_fold',
        ):
            with self.subTest(setting=setting):
                self.assertIn(setting, helper)
        self.assertNotIn('RemainAfterExit=yes', helper)
        for recipe in ('aur/PKGBUILD', 'rpm/panasonic-posture-manager.spec.in'):
            with self.subTest(recipe=recipe):
                self.assertIn(f'/usr/lib/systemd/system/{name}', (LINUX / recipe).read_text())

    def test_arch_payload_requires_only_the_linux_xml_resources(self):
        from tests.package.linux.check_package import PackageAcceptance, PYTHON_PAYLOAD

        prefix = f'{PYTHON_PAYLOAD}/panasonic_posture/'
        source = ROOT / 'src/panasonic_posture'
        dbus = 'linux/contracts/resources/dbus.xml'
        toast = 'windows/ui/posture.xml'
        for name, resources, error in (
            ('Linux resource only', {dbus: source / dbus}, None),
            ('Missing D-Bus resource', {}, dbus),
            ('Unexpected Windows toast', {dbus: source / dbus, toast: source / toast}, toast),
            ('Altered D-Bus resource', {dbus: source / toast}, 'differs from source'),
        ):
            with self.subTest(name=name):
                checker = PackageAcceptance(
                    ROOT / 'unused.pkg.tar.zst', source_root=ROOT, previous=None, install=False)
                checker.files = {prefix + path: resource for path, resource in resources.items()}
                with redirect_stderr(io.StringIO()):
                    checker.check_xml_resources(prefix)
                if error is None:
                    self.assertEqual(checker.errors, [])
                else:
                    self.assertEqual(len(checker.errors), 1)
                    self.assertIn(error, checker.errors[0])

    def test_exported_aur_source_pins_the_build_commit_and_validates_inputs(self):
        pin_source = runpy.run_path(str(LINUX / 'scripts/pin_aur_source.py'))['pin_source']
        recipe = (LINUX / 'aur/PKGBUILD').read_text(encoding='utf-8')
        commit = 'a' * 40
        pinned = pin_source(recipe, commit)
        self.assertIn(f'#commit={commit}', pinned)
        self.assertEqual(pinned.replace(f'#commit={commit}', '#tag=v${pkgver}'), recipe)
        for invalid in ('main', 'v2.5.0', '', 'a' * 39):
            with self.subTest(commit=invalid), self.assertRaises(ValueError):
                pin_source(recipe, invalid)
        with self.assertRaises(ValueError):
            pin_source('no source declaration', commit)

    @unittest.skipUnless(sys.platform == "linux", "AUR packaging requires Linux")
    def test_generated_aur_package_is_bound_to_the_release_archive(self):
        srcinfo = (LINUX / "aur/.SRCINFO").read_text(encoding="utf-8")
        pkgrel = next(line.split()[-1] for line in srcinfo.splitlines() if line.strip().startswith("pkgrel "))
        for tag in (f"v{__version__}", "v0.0.0"):
            with self.subTest(tag=tag), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "metadata"
                archive = f"panasonic-posture-manager-{__version__}-{pkgrel}-x86_64.pkg.tar.zst"
                package = Path(directory) / archive
                package.write_bytes(b"verified arch package")
                result = subprocess.run(
                    [LINUX / "scripts/generate-aur-bin.sh", tag, package, output],
                    capture_output=True, text=True, timeout=30,
                )
                if tag == "v0.0.0":
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("does not match release", result.stderr)
                    self.assertFalse(output.exists())
                    continue
                self.assertEqual(result.returncode, 0, result.stderr)
                recipe = (output / "PKGBUILD").read_text(encoding="utf-8")
                self.assertIn(f"pkgver={__version__}", recipe)
                self.assertIn(f"pkgrel={pkgrel}", recipe)
                self.assertIn(hashlib.sha256(package.read_bytes()).hexdigest(), recipe)
                self.assertTrue((output / "panasonic-posture-manager-bin.install").is_file())

    @unittest.skipUnless(shutil.which("bash") and shutil.which("sha256sum"),
                         "Bash and sha256sum are required for release checksums")
    def test_release_checksums_require_all_six_installers(self) -> None:
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        step = workflow.split("      - name: Create checksums\n", 1)[1]
        step = step.split("      - name:", 1)[0]
        script = dedent(step.split("        run: |\n", 1)[1])
        installers = ("arch.pkg.tar.zst", "debian.deb", "fedora.rpm",
                      "windows-en-US.msi", "windows-zh-CN.msi", "windows-ja-JP.msi")
        for locale_present in (True, False):
            with self.subTest(japanese_installer=locale_present), tempfile.TemporaryDirectory() as directory:
                assets = Path(directory) / "release-assets"
                assets.mkdir()
                names = installers if locale_present else installers[:-1]
                for name in names:
                    (assets / name).write_bytes(name.encode())
                result = subprocess.run(["bash", "-c", script], cwd=directory,
                                        capture_output=True, text=True, timeout=10)
                sums = assets / "SHA256SUMS"
                if locale_present:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertCountEqual(
                        sums.read_text(encoding="utf-8").splitlines(),
                        [f"{hashlib.sha256(name.encode()).hexdigest()}  {name}" for name in names],
                    )
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(sums.exists())
