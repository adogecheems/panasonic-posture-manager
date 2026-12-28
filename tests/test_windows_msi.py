"""Windows MSI payload, service registration and release-source contracts."""
import hashlib
import importlib.util
import io
import json
import ntpath
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from panasonic_posture.windows.app.identity import APP_USER_MODEL_ID
from tests.test_windows_packaging import runtime_inputs

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    'windows_msi_build', ROOT / 'packaging/windows/scripts/build_msi.py'
)
msi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(msi)


class MsiPayloadTests(unittest.TestCase):
    def test_notification_header_registers_the_prepared_rectangular_logo(self):
        root = ET.parse(ROOT / 'packaging/windows/msi/Package.wxs').getroot()
        component = next(e for e in root.iter()
                         if e.tag.endswith('Component') and e.get('Id') == 'NotificationIdentity')
        self.assertEqual(component.get('Bitness'), 'always64')
        key = next(e for e in component if e.tag.endswith('RegistryKey'))
        self.assertEqual(key.get('Root'), 'HKLM')
        self.assertEqual(key.get('Key'), rf'Software\Classes\AppUserModelId\{APP_USER_MODEL_ID}')
        # MSI removes its own values, without deleting unrelated Shell metadata.
        self.assertIsNone(key.get('ForceDeleteOnUninstall'))
        values = {e.get('Name'): e for e in key if e.tag.endswith('RegistryValue')}
        icon = values['IconUri']
        relative = 'data/assets/icons/work.mmoe.panasonic.PostureManager-square.png'
        self.assertEqual(icon.get('Value'), '[INSTALLFOLDER]' + relative.replace('/', '\\'))
        self.assertEqual(icon.get('KeyPath'), 'yes')
        self.assertEqual(values['DisplayName'].get('Value'), '!(loc.ProductName)')
        feature = next(e for e in root.iter() if e.tag.endswith('Feature'))
        self.assertTrue(any(e.tag.endswith('ComponentRef') and e.get('Id') == 'NotificationIdentity'
                            for e in feature))
        groups = self.roles
        self.assertEqual(groups['main'][relative], ROOT / 'data/assets/windows/icons' / Path(relative).name)

    def test_finish_launch_is_optional_unelevated_and_only_for_install(self):
        root = ET.parse(ROOT / 'packaging/windows/msi/Package.wxs').getroot()
        actions = {e.get('Id'): e for e in root.iter() if e.tag.endswith('CustomAction')}
        launch = actions['LaunchFrontend']
        self.assertEqual(launch.get('DllEntry'), 'WixUnelevatedShellExec')
        self.assertEqual(launch.get('Execute'), 'immediate')
        self.assertEqual(launch.get('Impersonate'), 'yes')
        self.assertEqual(launch.get('Return'), 'check')
        properties = {e.get('Id'): e.get('Value') for e in root.iter() if e.tag.endswith('Property')}
        self.assertEqual(actions['SetFrontendLaunchTarget'].get('Property'), 'WixUnelevatedShellExecTarget')
        target = actions['SetFrontendLaunchTarget'].get('Value')
        for directory in (r'C:\Program Files\PanasonicPostureManager',
                          'D:\\应用\\PanasonicPostureManager\\'):
            with self.subTest(directory=directory):
                self.assertEqual(
                    ntpath.normpath(target.replace('[INSTALLFOLDER]', directory)),
                    ntpath.join(directory, 'LaunchFrontend.lnk'),
                )
        self.assertEqual(properties['WIXUI_EXITDIALOGOPTIONALCHECKBOX'], '1')
        self.assertEqual(properties['WIXUI_EXITDIALOGOPTIONALCHECKBOXTEXT'], '!(loc.LaunchFrontendText)')
        publish = next(e for e in root.iter() if e.tag.endswith('Publish') and e.get('Value') == 'LaunchFrontend')
        self.assertEqual(publish.get('Dialog'), 'PostureExitDialog')
        self.assertEqual(publish.get('Control'), 'Finish')
        self.assertEqual(publish.get('Event'), 'DoAction')
        self.assertEqual(publish.get('Condition'), 'WIXUI_EXITDIALOGOPTIONALCHECKBOX = 1 AND NOT Installed AND NOT REMOVE')
        self.assertEqual(publish.get('Order'), '2')
        prepare = next(e for e in root.iter() if e.tag.endswith('Publish') and e.get('Value') == 'SetFrontendLaunchTarget')
        self.assertEqual(prepare.get('Order'), '1')
        self.assertEqual(prepare.get('Condition'), publish.get('Condition'))
        for sequence in root.iter():
            if sequence.tag.endswith(('InstallExecuteSequence', 'InstallUISequence')):
                self.assertFalse(any(e.get('Action') == 'LaunchFrontend' for e in sequence))

    def setUp(self):
        # Exercise orchestration with a fake Windows host and subprocess runner;
        # patch only the builder's sys reference, never pathlib's host platform.
        host = SimpleNamespace(**vars(sys))
        host.platform = 'win32'
        self.enterContext(patch.object(msi, 'sys', host))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    @classmethod
    def setUpClass(cls):
        # The runtime and dependencies are read-only inputs to all builds.
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.runtime, cls.dependencies = runtime_inputs(root)
        cls.roles = msi.payload_files(cls.runtime, cls.dependencies)

    def test_payload_contains_runtime_and_excludes_manual_service_helpers(self):
        for name, source in {
            'configure-slate-device.ps1': 'service/configure-slate-device.ps1',
            'hardware-service.ps1': 'service/hardware-service.ps1',
            'repair-start-menu-shortcut.ps1': 'msi/repair-start-menu-shortcut.ps1',
        }.items():
            with self.subTest(script=name):
                self.assertEqual(self.roles['service'][name], ROOT / 'packaging/windows' / source)
                self.assertNotIn(name, self.roles['main'])
        payload = self.root / 'payload'
        manifest = msi.stage_payload(payload, self.runtime, self.dependencies)
        main = manifest['main']
        service = manifest['service']
        self.assertIn('launch.py', main)
        self.assertIn('app/panasonic_posture/windows/ipc/client.py', main)
        self.assertNotIn('runtime/python-hardware.exe', main)
        self.assertIn('runtime/python-hardware.exe', service)
        self.assertIn('runtime/python-hardware._pth', service)
        self.assertIn('app/panasonic_posture/windows/service/daemon.py', service)
        self.assertIn('configure-slate-device.ps1', service)
        self.assertIn('hardware-service.ps1', service)
        self.assertIn('data/profiles/cfqv8.json', service)
        self.assertIn('data/profiles/cfqv9.json', service)
        self.assertIn('data/profiles/cfqv1.json', service)
        for role in (main, service):
            self.assertIn('po/zh_CN.po', role)
            self.assertIn('po/ja.po', role)
            self.assertFalse(any('/' not in name and name.endswith('.cmd') for name in role))
        self.assertNotIn('data/profiles/cfqv8.json', main)
        for role, expected in manifest.items():
            self.assertEqual(
                json.loads(
                    (payload / role / 'MANIFEST.json').read_text(encoding='utf-8')
                ),
                expected,
            )
            for name, digest in expected.items():
                self.assertEqual(
                    hashlib.sha256((payload / role / name).read_bytes()).hexdigest(),
                    digest,
                )

    def test_generated_components_are_deterministic_and_register_the_service(self):
        groups = self.roles
        first = msi.render_components(groups)
        second = msi.render_components(groups)
        self.assertEqual(first, second)
        root = ET.fromstring(first)
        self.assertTrue(root.tag.endswith('Wix'))
        parents = {
            child: parent
            for parent in root.iter()
            for child in parent
        }
        shortcuts = {element.get('Id'): element for element in root.iter()
                     if element.tag.endswith('}Shortcut')}
        for key, directory, name, advertised in (
            ('ApplicationStartMenuShortcut', 'ProgramMenuFolder', msi.APPLICATION_DISPLAY_NAME, 'yes'),
            ('ApplicationLaunchShortcut', 'INSTALLFOLDER', 'LaunchFrontend', 'no'),
        ):
            with self.subTest(shortcut=key):
                shortcut = shortcuts[key]
                self.assertTrue(parents[shortcut].tag.endswith('File'))
                self.assertEqual(parents[shortcut].get('Id'), 'ServicePythonwExe')
                self.assertIsNone(shortcut.get('Target'))
                self.assertEqual(shortcut.get('Directory'), directory)
                self.assertEqual(shortcut.get('Arguments'), '-B -I "[#LaunchScript]"')
                self.assertEqual(shortcut.get('WorkingDirectory'), 'INSTALLFOLDER')
                self.assertEqual(shortcut.get('Name'), name)
                self.assertEqual(shortcut.get('Advertise'), advertised)
        start_menu = shortcuts['ApplicationStartMenuShortcut']
        self.assertEqual(start_menu.get('Description'), '!(loc.ShortcutDescription)')
        properties = {prop.get('Key'): prop.get('Value') for prop in start_menu.findall('{*}ShortcutProperty')}
        self.assertEqual(properties['System.AppUserModel.ID'], APP_USER_MODEL_ID)
        service = next(
            element for element in root.iter()
            if element.tag.endswith('ServiceInstall')
        )
        self.assertEqual(service.get('DisplayName'), '!(loc.ServiceDisplayName)')
        self.assertEqual(service.get('Description'), '!(loc.ServiceDescription)')
        self.assertEqual(service.get('Name'), 'PanasonicPostureManagerHardware')
        self.assertEqual(service.get('Account'), 'LocalSystem')
        self.assertEqual(service.get('Arguments'), '-B -I -m panasonic_posture.windows.service.daemon --serve')
        self.assertEqual(service.get('Start'), 'auto')
        control = next(
            element for element in root.iter()
            if element.tag.endswith('ServiceControl')
        )
        self.assertEqual(control.get('Stop'), 'both')
        self.assertEqual(control.get('Remove'), 'uninstall')
        self.assertEqual(control.get('Wait'), 'yes')
        self.assertIsNone(control.get('Start'))

    def test_component_sources_match_the_single_staged_payload(self):
        groups = {'main': {'launch.py': b'main'}, 'service': {'daemon.py': b'service'}}
        with patch.object(msi, 'payload_files', return_value=groups) as payload:
            path = msi.generate_components(self.root, self.runtime, self.dependencies)
        payload.assert_called_once_with(self.runtime, self.dependencies)
        root = self.root / 'payload'
        self.assertCountEqual(
            [element.get('Source') for element in ET.parse(path).iter()
             if element.tag.endswith('}File')],
            ['$(var.PayloadDir)\\' + str(file.relative_to(root)).replace('/', '\\')
             for file in root.rglob('*') if file.is_file()],
        )

    def test_per_machine_upgrade_and_service_location(self):
        package = ET.parse(ROOT / 'packaging/windows/msi/Package.wxs').find('{*}Package')
        self.assertEqual(package.get('Scope'), 'perMachine')
        self.assertEqual(package.get('ProductCode'), '$(var.ProductCode)')
        self.assertEqual(package.get('UpgradeCode'), '7C0319E4-768D-4C48-A41C-25F0D677EA89')
        self.assertEqual(package.find('{*}MajorUpgrade').get('IgnoreLanguage'), 'yes')
        self.assertEqual(package.find('{*}Launch').get('Condition'),
                         'Installed OR (VersionNT64 AND WINDOWS_BUILD >= 10240)')
        folders = package.find("{*}StandardDirectory[@Id='ProgramFiles64Folder']")
        self.assertEqual(folders.find("{*}Directory[@Id='SERVICEINSTALLFOLDER']").get('Name'),
                         'PanasonicPostureManagerService')
        self.assertEqual(package.find('.//{*}WixUI').get('InstallDirectory'), 'INSTALLFOLDER')

    def test_install_and_uninstall_schedule_protected_writes(self):
        package = ET.parse(ROOT / 'packaging/windows/msi/Package.wxs').find('{*}Package')
        sequence = {a.get('Action'): a for a in package.findall('{*}InstallExecuteSequence/{*}Custom')}
        self.assertEqual(sequence['EnforceMainPath'].get('After'), 'CostFinalize')
        self.assertEqual(sequence['LocalizeStartMenu'].get('After'), 'CreateShortcuts')
        self.assertEqual(sequence['RepairStartMenuShortcut'].get('After'), 'LocalizeStartMenu')
        self.assertEqual(sequence['RollbackSlate'].get('Before'), 'ConfigureSlate')
        self.assertEqual(sequence['ConfigureSlate'].get('After'), 'InstallFiles')
        self.assertEqual(sequence['ConfigureHardwareService'].get('After'), 'InstallServices')
        self.assertEqual(sequence['RestoreSlate'].get('Before'), 'RemoveFiles')
        self.assertEqual(sequence['RestoreSlate'].get('Condition'),
                         'REMOVE~="ALL" AND NOT UPGRADINGPRODUCTCODE')
        for name, script, action in (
            ('ConfigureSlate', 'ServiceSlateConfigScript', 'Install'),
            ('ConfigureHardwareService', 'ServiceHardwareServiceScript', 'Configure'),
            ('RestoreSlate', 'ServiceSlateConfigScript', 'Remove'),
            ('RollbackSlate', 'ServiceSlateConfigScript', 'Remove'),
        ):
            with self.subTest(name=name):
                step = package.find(f"{{*}}CustomAction[@Id='{name}']")
                self.assertEqual(step.get('Impersonate'), 'no')
                if name == 'RollbackSlate':
                    self.assertEqual(step.get('Execute'), 'rollback')
                else:
                    self.assertEqual(step.get('Execute'), 'deferred')
                    self.assertEqual(step.get('Return'), 'check')
                command = package.find(f"{{*}}SetProperty[@Id='{name}']")
                self.assertEqual(command.get('Before'), name)
                self.assertIn('[System64Folder]WindowsPowerShell', command.get('Value'))
                self.assertIn(f'-File "[#{script}]" -Action {action}', command.get('Value'))

    def test_localized_installers_have_encodable_product_names_and_licenses(self):
        for culture, name in (
            ('en-US', msi.APPLICATION_DISPLAY_NAME),
            ('zh-CN', '松下二合一平板电脑姿态管理工具'),
            ('ja-JP', 'パナソニック 2-in-1 タブレット姿勢管理ツール'),
        ):
            with self.subTest(culture=culture):
                localization, license_rtf = msi.culture_files(culture)
                self.assertTrue(license_rtf.is_file())
                root = ET.parse(localization).getroot()
                self.assertEqual(root.get('Culture'), culture)
                self.assertEqual(root.find("{*}String[@Id='ProductName']").get('Value'), name)
                if culture == 'ja-JP':
                    self.assertEqual(root.get('Codepage'), '932')
                    for item in root.findall('{*}String'):
                        text = item.get('Value')
                        self.assertEqual(text.encode('cp932').decode('cp932'), text)

    def test_main_path_actions_complete_and_guard_the_selected_location(self):
        source = ROOT / 'packaging/windows/msi/main-path-actions.js'
        # WSH cannot exercise the MSI property setter. A two-argument call causes installer error 1720.
        self.assertNotRegex(source.read_text(encoding='utf-8'), r'\.Property\([^)]*,')
        cscript = shutil.which('cscript.exe')
        if sys.platform != 'win32' or cscript is None:
            self.skipTest('Windows Script Host is unavailable')
        result = subprocess.run(
            [cscript, '//nologo', '//E:JScript', str(source), '--self-test'],
            check=False,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn('self-test passed', result.stdout)

    def test_failed_msi_build_preserves_the_existing_artifact(self):
        version = msi.project_version()
        output = self.root / 'output'
        output.mkdir()
        original = output / msi.artifact_name(version, 'zh-CN')
        original.write_bytes(b'existing')

        commands = []

        def fail(command, **options):
            commands.append(command)
            self.assertIn('WixToolset.UI.wixext', command)
            self.assertIn('WixToolset.Util.wixext', command)
            return None

        with self.assertRaisesRegex(OSError, 'WiX did not create'):
            msi.build(
                output,
                self.runtime,
                self.dependencies,
                version=version,
                runner=fail,
            )
        self.assertEqual(original.read_bytes(), b'existing')
        command = commands[0]
        self.assertIn('zh-CN', command)
        self.assertIn(f'ProductCode={msi.product_code(version)}', command)
        self.assertTrue(any('Setup.zh-CN.wxl' in part for part in command))
        self.assertTrue(any('LICENSE.zh-CN.rtf' in part for part in command))
        self.assertEqual(
            msi.artifact_name(version, 'zh-CN'),
            f'panasonic-posture-manager-{version}-zh-CN-windows-x64.msi',
        )
        self.assertEqual(
            msi.artifact_name(version, 'en-US'),
            f'panasonic-posture-manager-{version}-en-US-windows-x64.msi',
        )
        self.assertNotEqual(
            msi.product_code('2.4.0'),
            msi.product_code('2.4.1'),
        )

    def test_installation_test_builds_have_a_visible_suffix(self):
        self.assertEqual(
            msi.artifact_name('2.4.0', 'zh-CN', test_build=7),
            'panasonic-posture-manager-2.4.0-build7-zh-CN-windows-x64.msi',
        )
        self.assertEqual(msi.test_build_label('2.4.0', 7), '2.4.0-build7')
        self.assertEqual(msi.installer_version('2.4.0', 7), '2.4.0.7')
        self.assertNotEqual(
            msi.product_code('2.4.0'),
            msi.product_code('2.4.0', test_build=7),
        )
        self.assertNotEqual(
            msi.product_code('2.4.0', test_build=7),
            msi.product_code('2.4.0', test_build=8),
        )
        for invalid in (0, -1, 65536, True, '7'):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    msi.test_build_label('2.4.0', invalid)
                with self.assertRaises(ValueError):
                    msi.product_code('2.4.0', test_build=invalid)

    def test_next_installation_test_build_ignores_other_releases(self):
        output = self.root / 'numbered-output'
        self.assertEqual(msi.next_test_build(output, '2.4.0'), 1)
        output.mkdir()
        for name in (
            msi.artifact_name('2.4.0', 'zh-CN', test_build=2),
            msi.artifact_name('2.4.0', 'en-US', test_build=5),
            msi.artifact_name('2.4.0', 'ja-JP', test_build=7),
            msi.artifact_name('2.4.0', 'zh-CN'),
            msi.artifact_name('2.4.1', 'zh-CN', test_build=20),
        ):
            (output / name).write_bytes(b'msi')
        self.assertEqual(msi.next_test_build(output, '2.4.0'), 8)
        (output / msi.artifact_name('2.4.0', 'zh-CN', 65535)).touch()
        with self.assertRaises(ValueError):
            msi.next_test_build(output, '2.4.0')

    def test_localized_build_shares_payload_and_identity_and_validates_each_msi(self):
        version = msi.project_version()
        cultures = ('zh-CN', 'en-US', 'ja-JP')
        commands = []

        def runner(command, **options):
            commands.append(command)
            if command[1] != 'build':
                return
            if len(commands) == 1:
                sources = [Path(element.get('Source'))
                           for element in ET.parse(command[-1]).iter()
                           if element.tag.endswith('}File') and element.get('Name') == 'BUILD-VERSION']
                self.assertEqual(len(sources), 2)
                for source in sources:
                    self.assertEqual(source.read_text(encoding='ascii'), f'{version}-build7\n')
            Path(command[command.index('-o') + 1]).write_bytes(b'msi')

        with patch.object(msi, 'payload_files', wraps=msi.payload_files) as payload:
            packages = msi.build_many(
                self.root / 'localized', self.runtime, self.dependencies,
                version=version, cultures=cultures, test_build=7, wix='wix-fixture', runner=runner,
            )
        payload.assert_called_once_with(self.runtime, self.dependencies)
        self.assertEqual([c[1] for c in commands], ['build', 'msi'] * len(cultures))
        self.assertEqual(len(packages), len(cultures))
        for culture, package, command, validate in zip(
                cultures, packages, commands[::2], commands[1::2], strict=True):
            with self.subTest(culture=culture):
                self.assertEqual(package.name,
                                 f'panasonic-posture-manager-{version}-build7-{culture}-windows-x64.msi')
                self.assertEqual(package.read_bytes(), b'msi')
                self.assertTrue(package.with_suffix('.msi.sha256').is_file())
                self.assertEqual(command[0], 'wix-fixture')
                self.assertEqual(command[-1], commands[0][-1])
                self.assertEqual(command[command.index('-culture') + 1], culture)
                self.assertIn(f'ProductVersion={version}.7', command)
                self.assertIn(f'ProductCode={msi.product_code(version, test_build=7)}', command)
                self.assertEqual(validate[2], 'validate')
                self.assertEqual(validate[-1], command[command.index('-o') + 1])

    def test_second_culture_validation_failure_preserves_both_existing_packages(self):
        output = self.root / 'localized'
        output.mkdir()
        originals = [output / msi.artifact_name(msi.project_version(), culture)
                     for culture in ('zh-CN', 'en-US')]
        for path in originals:
            path.write_bytes(b'previous')

        def runner(command, **options):
            if command[1] == 'build':
                Path(command[command.index('-o') + 1]).write_bytes(b'new')
            elif 'en-US' in command[-1]:
                raise subprocess.CalledProcessError(1, command)

        with self.assertRaises(subprocess.CalledProcessError):
            msi.build_many(output, self.runtime, self.dependencies,
                           cultures=('zh-CN', 'en-US'), runner=runner)
        self.assertEqual([path.read_bytes() for path in originals],
                         [b'previous', b'previous'])

    def test_preflight_rejects_incompatible_runtime_and_missing_wix(self):
        identity = msi.runtime_identity()
        for key, value in (('bits', 32), ('magic', 'invalid'),
                           ('platform', 'linux'), ('version', [0, 0]),
                           ('machine', 'arm64')):
            with self.subTest(key=key):
                incompatible = dict(identity, **{key: value})
                with self.assertRaisesRegex(ValueError, 'runtime'):
                    msi.check_environment(self.runtime, 'wix', runner=lambda *a, **k:
                                          SimpleNamespace(stdout=json.dumps(incompatible)))
        with patch.object(msi.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(ValueError, 'WiX'):
                msi.check_environment(self.runtime, 'missing', runner=lambda *a, **k:
                                      SimpleNamespace(stdout=json.dumps(identity)))

    def test_preflight_accepts_matching_runtime_and_reports_probe_failures(self):
        commands = []

        def runner(command, **options):
            commands.append((command, options))
            return SimpleNamespace(stdout=json.dumps(msi.runtime_identity()))

        with patch.object(msi.shutil, 'which', return_value='wix.exe'):
            msi.check_environment(self.runtime, 'wix', runner=runner)
        self.assertEqual(commands[0][0][1:3], ['-I', '-S'])
        self.assertEqual(commands[0][1]['timeout'], 15)
        for error in (FileNotFoundError(), subprocess.TimeoutExpired('python', 15),
                      subprocess.CalledProcessError(1, 'python'), ValueError()):
            with self.subTest(error=type(error).__name__):
                with self.assertRaisesRegex(ValueError, 'cannot inspect'):
                    with patch.object(msi.subprocess, 'run', side_effect=error) as run:
                        msi.check_environment(self.runtime, 'wix', runner=run)

    def test_cli_all_allocates_one_test_build_and_check_only_does_not_build(self):
        with patch.object(msi, 'check_environment'), \
                patch.object(msi, 'next_test_build', return_value=8) as number, \
                patch.object(msi, 'build_many', return_value=[]) as build:
            self.assertEqual(msi.main(['--dependencies', str(self.dependencies),
                                      '--culture', 'all', '--test-build']), 0)
        number.assert_called_once()
        self.assertEqual(build.call_args.kwargs['test_build'], 8)
        self.assertEqual(set(build.call_args.kwargs['cultures']), {'zh-CN', 'en-US', 'ja-JP'})
        with patch.object(msi, 'check_environment'), \
                patch.object(msi, 'payload_files') as payload, \
                patch.object(msi, 'build_many') as build:
            self.assertEqual(msi.main(['--dependencies', str(self.dependencies),
                                      '--check-environment']), 0)
        payload.assert_called_once()
        build.assert_not_called()

    def test_cli_zero_is_not_an_automatic_build_number(self):
        with patch.object(msi, 'check_environment'), \
                patch.object(msi, 'build_many') as build, \
                patch('sys.stderr', new_callable=io.StringIO) as errors, \
                self.assertRaises(SystemExit):
            msi.main(['--dependencies', str(self.dependencies), '--test-build', '0'])
        self.assertIn('1 to 65535', errors.getvalue())
        build.assert_not_called()

    def test_invalid_culture_sets_fail_before_preparing_payload(self):
        for cultures in ((), ('zh-CN', 'zh-CN'), ('unknown',)):
            with self.subTest(cultures=cultures):
                with patch.object(msi, 'payload_files') as payload:
                    with self.assertRaises(ValueError):
                        msi.build_many(self.root / 'output', self.runtime,
                                       self.dependencies, cultures=cultures)
                payload.assert_not_called()


if __name__ == '__main__':
    unittest.main()
