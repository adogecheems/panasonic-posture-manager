"""Firmware evidence, module lifetime and one-use boot samples, without devices."""
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from tests._test_support import require_linux

require_linux()

from panasonic_posture.linux.hardware import boot_switch, firmware
from panasonic_posture.linux.service import boot_fold


def table(payload, signature=b'DSDT'):
    data = bytearray(signature + struct.pack('<I', 36 + len(payload)) + bytes(28) + payload)
    data[9] = -sum(data) % 256
    return bytes(data)


def package(op, body):
    size = len(body) + 2
    return op + bytes([0x40 | (size & 15), size >> 4]) + body


# Minimal AML fragments of the observed fold path. Firmware strings, DMI
# identifiers and the rest of the laptop's tables are deliberately absent.
def firmware_payload(*, relative=False):
    region = b'\x5b\x80ECR_\x03\x00\x0a\xff'
    field = package(b'\x5b\x81', b'ECR_\x01\x00\x40\x5aERB4\x08')
    getter = package(b'\x14', b'GJF1' + bytes.fromhex(
        '08 a0 1c 93 45 43 53 54 00 70 45 43 38 31 0a b4 60 a0 0c 93 60 '
        '0c ff ff ff ff 70 0a 02 60 a1 07 70 45 52 42 34 60 7a 7b 60 0a 02 00 01 60 a4 60'))
    update = package(b'\x14', b'UPBT' + bytes.fromhex(
        '0a 79 01 68 60 a0 0c 69 7d 56 42 44 53 60 56 42 44 53 a1 0d 7b '
        '56 42 44 53 80 60 00 56 42 44 53'))
    query = package(b'\x14', b'VGBS' + bytes.fromhex(
        '08 a0 4e 07 93 4f 4e 54 4d 00 70 47 4a 46 31 60 a0 16 93 60 01 '
        '7d 50 42 31 45 0a 08 50 42 31 45 55 50 42 54 0a 06 01 a1 1a 7b '
        '50 42 31 45 0e f7 ff ff ff ff ff ff ff 50 42 31 45 55 50 42 54 0a '
        '06 00 70 47 4a 46 31 60 a0 16 93 60 01 7d 50 42 31 45 0a 10 50 '
        '42 31 45 55 50 42 54 0a 07 01 a1 1a 7b 50 42 31 45 0e ef ff ff '
        'ff ff ff ff ff 50 42 31 45 55 50 42 54 0a 07 00 70 01 4f 4e 54 '
        '4d a4 56 42 44 53'))
    call = b'^^/\x04PCI0LPCBEC0_VGBS' if relative else b'\\/\x05_SB_PCI0LPCBEC0_VGBS'
    dispatch = package(b'\x14', b'_DSM\x04\xa4' + call)
    scope = (b'' if relative else b'\\') + b'/\x04_SB_PCI0LPCBEC0_'
    return (package(b'\x5b\x82', b'EC0_' + region + field + getter)
            + package(b'\x5b\x82', b'HIDD' + dispatch)
            + package(b'\x10', scope + query + update))


class FirmwareTests(unittest.TestCase):
    def setUp(self):
        self.tables = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dsdt = self.tables / 'DSDT'
        self.payload = firmware_payload()

    def supported(self):
        return firmware.supports_fold(self.tables, b'HIDD', b'\\_SB_.PCI0.LPCB.EC0_')

    def test_probe_follows_operands_without_model_or_manufacturer_names(self):
        for code in (self.payload, firmware_payload(relative=True),
                     self.payload.replace(b'ERB4', b'FLAG').replace(b'GJF1', b'FOLD')):
            with self.subTest(getter=code.find(b'FOLD')):
                self.dsdt.write_bytes(table(code))
                self.assertTrue(self.supported())

    def test_wrong_bit_field_region_polarity_or_link_never_grant_access(self):
        for reason, old, new in (
            ('bit', b'\x7a\x7b\x60\x0a\x02', b'\x7a\x7b\x60\x0a\x04'),
            ('offset', b'\x40\x5aERB4', b'\x48\x5aERB4'),
            ('width', b'ERB4\x08', b'ERB4\x01'),
            ('address space', b'ECR_\x03', b'ECR_\x01'),
            ('unrelated getter', b'\x70GJF1', b'\x70ABCD'),
            ('wrong dispatcher', b'EC0_VGBS', b'EC1_VGBS'),
            ('unrelated device', b'HIDD', b'HID2'),
            ('unrelated result', b'\xa4VBDS', b'\xa4ABCD'),
            ('polarity', b'UPBT\x0a\x06\x01', b'UPBT\x0a\x06\x00'),
            ('other return flag', b'UPBT\x0a\x06', b'UPBT\x0a\x05'),
        ):
            with self.subTest(reason=reason):
                self.assertIn(old, self.payload)
                self.dsdt.write_bytes(table(self.payload.replace(old, new)))
                self.assertFalse(self.supported())

    def test_malformed_truncated_or_ambiguous_tables_reject(self):
        data = table(self.payload)
        for bad in (data[:-1], data[:9]+bytes([data[9] ^ 1])+data[10:],
                    table(self.payload[:-2]), table(b'VGBS GJF1 ERB4'),
                    table(self.payload * 2)):
            with self.subTest(size=len(bad)):
                self.dsdt.write_bytes(bad)
                self.assertFalse(self.supported())
        self.dsdt.write_bytes(data)
        (self.tables / 'dynamic').mkdir()
        (self.tables / 'dynamic/SSDT1').write_bytes(table(self.payload, b'SSDT'))
        self.assertFalse(self.supported())

    def test_lookup_cannot_mix_a_dispatcher_and_an_unrelated_scope(self):
        before, name, body = self.payload.rpartition(b'LPCBEC0_')
        self.assertTrue(name)
        self.dsdt.write_bytes(table(before + b'LPCBEC1_' + body))
        self.assertFalse(self.supported())


class BootTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.sys = self.root / 'sys'
        self.runtime = self.root / 'run'
        self.runtime.mkdir(mode=0o700)
        self.io = self.write('kernel/debug/ec/ec0/io', bytes(0xb4) + b'\x80')
        self.io.chmod(0o400)
        self.write('module/intel_hid/parameters/enable_sw_tablet_mode', b'1\n')
        self.write('bus/platform/drivers/intel-hid/INT33D5:00/firmware_node/path', b'\\_SB_.HIDD\n')
        self.write('bus/acpi/devices/PNP0C09:00/path', b'\\_SB_.PCI0.LPCB.EC0_\n')
        self.write('firmware/acpi/tables/DSDT', table(firmware_payload()))
        self.write('class/input/event0/device/capabilities/sw', b'1\n')
        self.enterContext(patch.object(boot_switch, 'SYS', self.sys))
        self.enterContext(patch.object(boot_switch, 'RUNTIME', self.runtime))
        self.enterContext(patch.object(boot_switch, 'OWNER', os.getuid()))
        self.execs = []
        def kmod(*args):
            self.execs.append(args)
            if '--dry-run' in args:
                return 'insmod /lib/modules/test/kernel/drivers/acpi/ec_sys.ko.zst\n'
            if args[0] == 'rmmod':
                self.param.unlink()
                self.param.parent.rmdir()
                self.param.parent.parent.rmdir()
            else:
                self.param = self.write('module/ec_sys/parameters/write_support', b'N\n')
        self.enterContext(patch.object(boot_fold, '_kmod', side_effect=kmod))

    def write(self, name, value):
        path = self.sys / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)
        return path

    def test_read_exactly_one_byte_then_unload_and_consume_once(self):
        for byte, folded in ((0x80, True), (0x82, False)):
            with self.subTest(byte=byte):
                self.execs.clear()
                self.io.chmod(0o600)
                self.io.write_bytes(bytes(0xb4) + bytes([byte]))
                self.io.chmod(0o400)
                with patch('os.pread', wraps=os.pread) as read:
                    boot_fold.probe()
                    self.assertEqual(read.call_count, 1)
                    self.assertEqual(read.call_args.args[1:], (1, 0xb4))
                self.assertEqual(self.execs[-1], ('rmmod', 'ec_sys'))
                self.assertIs(boot_switch.take_boot_sample(), folded)
                self.assertIsNone(boot_switch.take_boot_sample())

    def test_no_module_access_without_unambiguous_capabilities(self):
        for name, value in (
            ('class/input/event0/device/capabilities/sw', b'2'),
            ('class/input/event0/device/capabilities/sw', b'invalid'),
            ('module/intel_hid/parameters/enable_sw_tablet_mode', b'2'),
            ('bus/acpi/devices/PNP0C09:01/path', b'\\_SB_.EC1_'),
            ('bus/acpi/devices/PNP0C09:00/path', b'\\_SB_.EC1_'),
            ('bus/platform/drivers/intel-hid/INT33D5:01/firmware_node/path', b'\\_SB_.HID2'),
            ('firmware/acpi/tables/DSDT', table(b'no usable mapping')),
        ):
            with self.subTest(name=name, value=value[-5:]):
                path = self.sys / name
                previous = path.read_bytes() if path.exists() else None
                self.write(name, value)
                boot_fold.main()
                self.assertFalse(self.execs)
                self.assertIsNone(boot_switch.take_boot_sample())
                if previous is None:
                    path.unlink()
                    path.parent.rmdir()
                    if path.parent.name == 'firmware_node':
                        path.parent.parent.rmdir()
                else:
                    path.write_bytes(previous)

    def test_different_acpi_device_names_with_the_same_capabilities(self):
        self.write('bus/acpi/devices/PNP0C09:00/path', b'\\_SB_.PCI0.LPCB.ECDV')
        self.write('bus/platform/drivers/intel-hid/INT33D5:00/firmware_node/path', b'\\_SB_.HID2')
        aml = firmware_payload().replace(b'EC0_', b'ECDV').replace(b'HIDD', b'HID2')
        self.write('firmware/acpi/tables/DSDT', table(aml))
        boot_fold.probe()
        self.assertIs(boot_switch.take_boot_sample(), True)

    def test_changing_the_intel_hid_source_invalidates_the_handoff(self):
        source = 'bus/platform/drivers/intel-hid/INT33D5:00/firmware_node/path'
        for replacement in (b'\\_SB_.HID2', b'\\_SB_.PCI0.HIDD'):
            with self.subTest(replacement=replacement):
                self.write(source, b'\\_SB_.HIDD')
                boot_fold.probe()
                self.write(source, replacement)
                self.assertIsNone(boot_switch.take_boot_sample())
                self.write(source, b'\\_SB_.HIDD')
                self.assertIsNone(boot_switch.take_boot_sample())

    def test_existing_module_is_never_unloaded_or_used_when_writable(self):
        for flag, expected in ((b'Y', None), (b'N', True)):
            with self.subTest(flag=flag):
                self.write('module/ec_sys/parameters/write_support', flag)
                boot_fold.main()
                self.assertIs(boot_switch.take_boot_sample(), expected)
                self.assertFalse(self.execs)

    def test_custom_load_plans_do_not_run(self):
        for plan in ('', 'install /other', 'insmod /kernel/drivers/acpi/ec_sys.ko write_support=1'):
            with self.subTest(plan=plan), patch.object(boot_fold, '_kmod', return_value=plan) as kmod:
                boot_fold.main()
                self.assertEqual(kmod.call_count, 1)
                self.assertIn('--dry-run', kmod.call_args.args)
                self.assertIsNone(boot_switch.take_boot_sample())

    def test_switch_registration_during_read_displaces_the_ec_sample(self):
        def new_switch(*args):
            self.write('class/input/event1/device/capabilities/sw', b'2')
            return b'\x00'
        with patch('os.pread', side_effect=new_switch):
            boot_fold.probe()
        self.assertEqual(self.execs[-1], ('rmmod', 'ec_sys'))
        self.assertIsNone(boot_switch.take_boot_sample())

    def test_termination_during_read_still_unloads_and_discards_sample(self):
        import signal
        def cancel(*args):
            self.assertIn(signal.SIGTERM, signal.pthread_sigmask(signal.SIG_BLOCK, ()))
            return b'\x00'
        with patch('os.pread', side_effect=cancel), patch('signal.sigpending', return_value={signal.SIGTERM}):
            boot_fold.probe()
        self.assertEqual(self.execs[-1], ('rmmod', 'ec_sys'))
        self.assertIsNone(boot_switch.take_boot_sample())

    def test_cleanup_failure_cannot_publish_sample(self):
        kmod = boot_fold._kmod.side_effect
        def fail_unload(*args):
            if args[0] == 'rmmod':
                raise OSError('module busy')
            return kmod(*args)
        with patch.object(boot_fold, '_kmod', side_effect=fail_unload):
            with self.assertLogs(boot_fold.__name__, level='WARNING') as logs:
                boot_fold.main()
        self.assertIn('module busy', logs.output[0])
        self.assertIsNone(boot_switch.take_boot_sample())

    def test_ec_file_must_be_read_only_even_when_module_claims_it_is(self):
        self.write('module/ec_sys/parameters/write_support', b'N')
        self.io.chmod(0o600)
        with patch('os.pread') as read:
            boot_fold.main()
            read.assert_not_called()
        self.assertFalse(self.execs)
        self.assertIsNone(boot_switch.take_boot_sample())

    def test_failure_does_not_leave_loaded_module_or_reuse_previous_sample(self):
        for failure in (OSError('read failed'), b'', b'\xff'):
            with self.subTest(failure=failure):
                boot_fold.probe()
                self.execs.clear()
                with patch('os.pread', side_effect=[failure]):
                    boot_fold.main()
                self.assertEqual(self.execs[-1], ('rmmod', 'ec_sys'))
                self.assertIsNone(boot_switch.take_boot_sample())

    def test_stale_or_insecure_handoff_is_never_a_posture(self):
        for case in ('expired', 'future', 'writable', 'bad data', 'wrong owner'):
            with self.subTest(case=case):
                with patch.object(boot_switch, 'now_ns', return_value=20_000_000_000):
                    boot_fold.probe()
                sample, = self.runtime.iterdir()
                now = {'expired': 40, 'future': 19}.get(case, 21)
                if case == 'writable':
                    sample.chmod(0o666)
                if case == 'bad data':
                    sample.write_bytes(b'laptop')
                with patch.object(boot_switch, 'now_ns', return_value=now * 10**9), \
                        patch.object(boot_switch, 'OWNER', -1 if case == 'wrong owner' else os.getuid()):
                    self.assertIsNone(boot_switch.take_boot_sample())
