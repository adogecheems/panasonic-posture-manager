"""Physical indicator reads, qualified display writes and recovery."""
import ctypes as C
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from panasonic_posture.model import HardwareStatus, StateSnapshot, Target
from panasonic_posture.contracts import ErrorCode
from panasonic_posture.session.failures import DisplayError, ServiceError
from panasonic_posture.windows.hardware.convertible_slate import (
    NativeSlateDevice,
    SlateError,
    SlateDeviceAbsent,
    SlateNotifier,
    slate_instance_matches,
)
from panasonic_posture.windows.session.display import QualifiedDisplay, SessionHardwareQuery
from panasonic_posture.windows.hardware.slate_journal import SlateJournal


class FakeContext:
    def __init__(self):
        self.available = True

    def control_available(self):
        return self.available


class FakeDisplay:
    def __init__(self):
        self.calls = []

    def apply(self, target):
        self.calls.append(('apply', target.mode))

    def restore(self, normal=False):
        self.calls.append(('restore', normal))


class SlateNotifierTests(unittest.TestCase):
    def test_every_write_and_clear_is_blocked_until_the_physical_source_is_healthy(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = SlateJournal(Path(directory) / 'slate.json')
            journal.save(False, True)
            device = mock.Mock()
            device.read.return_value = True
            notifier = SlateNotifier(device, journal, hardware_query=lambda: (None, HardwareStatus.ABSENT))
            for action in (lambda: notifier.sync_mode('laptop'), notifier.release):
                with self.assertRaises(SlateError):
                    action()
            device.set.assert_not_called()
            self.assertIsNotNone(journal.load())

    def test_failed_release_keeps_the_journal_until_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = SlateJournal(Path(directory) / 'slate.json')
            device = mock.Mock()
            device.read.return_value = False
            device.set.return_value = True
            notifier = SlateNotifier(device, journal, hardware_query=lambda: (False, HardwareStatus.OK))
            notifier.sync_mode('tent')
            device.set.side_effect = SlateError('write failed')
            with self.assertRaises(SlateError):
                notifier.release()
            self.assertIsNotNone(journal.load())
            device.set.side_effect = None
            device.set.reset_mock()
            notifier.close()
            device.set.assert_called_once_with(False)
            self.assertIsNone(journal.load())

    def test_session_query_accepts_only_a_known_healthy_boolean(self):
        query = SessionHardwareQuery(lambda: StateSnapshot(hardware=True, hardware_status=HardwareStatus.OK))
        self.assertEqual(query(), (True, HardwareStatus.OK))
        for state in (StateSnapshot(hardware=None, hardware_status=HardwareStatus.ABSENT),
                      StateSnapshot(hardware=None, hardware_status=HardwareStatus.READ_ERROR),
                      StateSnapshot(hardware=1, hardware_status=HardwareStatus.OK)):
            self.assertEqual(SessionHardwareQuery(lambda state=state: state)(),
                             (None, HardwareStatus.READ_ERROR if state.hardware_status == HardwareStatus.OK
                              else state.hardware_status))

    def test_queries_only_retry_transport_failures_within_the_handoff_budget(self):
        recovered = StateSnapshot(hardware=False, hardware_status=HardwareStatus.OK)
        load = mock.Mock(side_effect=[OSError('disconnected'), recovered])
        self.assertEqual(SessionHardwareQuery(load, sleep=mock.Mock())(), (False, HardwareStatus.OK))

        for error in (TimeoutError(), ServiceError(ErrorCode.DISPLAY_UNAVAILABLE), OSError()):
            with self.subTest(error=type(error)):
                load = mock.Mock(side_effect=error)
                sleep = mock.Mock()
                self.assertEqual(SessionHardwareQuery(load, sleep=sleep)(),
                                 (None, HardwareStatus.READ_ERROR))
                if type(error) is OSError:
                    self.assertGreater(load.call_count, 1)
                    self.assertLess(sum(call.args[0] for call in sleep.call_args_list), 2)
                else:
                    load.assert_called_once_with()
                    sleep.assert_not_called()


class NativeSlateDeviceTests(unittest.TestCase):
    def discover(self, devices, *, read_only=True, interface=True, irq_status=0):
        """Exercise native enumeration with synthetic ACPI properties."""
        device = object.__new__(NativeSlateDevice)
        device.read_only = read_only
        device.SetupDiGetClassDevsW = mock.Mock(return_value=1)
        device.SetupDiDestroyDeviceInfoList = mock.Mock()
        last_error = 0

        def enumerate_device(handle, index, info):
            nonlocal last_error
            if index >= len(devices):
                last_error = 259
                return False
            info._obj.dev_inst = index
            return True

        def identity(handle, info, buffer, length, size):
            buffer.value = devices[info._obj.dev_inst][0]
            return True

        def properties(handle, info, key, kind, buffer, length, size, flags):
            nonlocal last_error
            index = info._obj.dev_inst
            pid = key._obj.property_id
            if pid == 16:
                kind._obj.value = 0x12
                value = C.create_unicode_buffer(fr'\Device\PDO-{index}')
                size._obj.value = C.sizeof(value)
                C.memmove(buffer, value, size._obj.value)
                return True
            values = devices[index][{3: 1, 4: 2}[pid]]
            if isinstance(values, int):
                last_error = values
                return False
            kind._obj.value = 0x2012
            data = values if isinstance(values, bytes) else (
                '\0'.join(values) + '\0\0').encode('utf-16-le')
            size._obj.value = len(data)
            if length < len(data):
                last_error = 122
                return False
            C.memmove(buffer, data, len(data))
            return True

        def interfaces(guid, instance, buffer, length, flags):
            self.assertEqual(guid._obj.data1, 0x317FC439)
            self.assertEqual(flags, 0)
            if interface:
                buffer.value = 'active-interface'
            return 0

        def allocated(config, node, flags):
            self.assertEqual(flags, 2)
            config._obj.value = 101
            return 0

        def interrupt(resource, config, kind, other, flags):
            self.assertEqual((config.value, kind, other, flags), (101, 4, None, 0))
            resource._obj.value = 102
            return irq_status

        device.CM_Get_First_Log_Conf = allocated
        device.CM_Get_Next_Res_Des = interrupt
        device.CM_Free_Log_Conf_Handle = mock.Mock(return_value=0)
        device.CM_Free_Res_Des_Handle = mock.Mock(return_value=0)
        device.SetupDiEnumDeviceInfo = enumerate_device
        device.SetupDiGetDeviceInstanceIdW = identity
        device.SetupDiGetDevicePropertyW = properties
        device.CM_Get_Device_Interface_ListW = interfaces
        with mock.patch('ctypes.get_last_error', lambda: last_error, create=True):
            try:
                return device._physical_device_object_name(r'ACPI\INT33D3')
            finally:
                device.SetupDiDestroyDeviceInfoList.assert_called_once_with(1)
                if device.CM_Free_Log_Conf_Handle.called:
                    self.assertEqual(device.CM_Free_Log_Conf_Handle.call_args.args[0].value, 101)
                    self.assertEqual(device.CM_Free_Res_Des_Handle.called, irq_status == 0)

    def test_indicator_discovery_uses_hardware_ids_and_standard_acpi_capability(self):
        unrelated = (r'ACPI\OTHER\0', [r'ACPI\INT33D30'], b'\0\0')
        for candidate in (
            (r'ACPI\VEN_INT&DEV_33D3\0', ['other', r'acpi\int33d3'], 1168),
            (r'ACPI\VEND0001\0', [r'ACPI\VEND0001'], [r'ACPI\PNP0C60']),
            (r'ACPI\VEND0002\0', 1168, ['*PNP0C60']),
            (r'ACPI\PNP0C60\0', [r'ACPI\PNP0C60'], 1168),
            (r'ACPI\OTHER\0', ['x' * 100] * 6 + [r'ACPI\INT33D3'], 1168),
        ):
            with self.subTest(candidate=candidate):
                self.assertEqual(self.discover([unrelated, candidate]), r'\Device\PDO-1')
                with self.assertRaises(SlateDeviceAbsent):
                    self.discover([candidate], read_only=False)

    def test_a_software_only_interface_is_not_a_physical_switch(self):
        candidate = (r'ACPI\VEND0001\0', 1168, [r'ACPI\PNP0C60'])
        with self.assertRaises(SlateDeviceAbsent):
            self.discover([candidate], irq_status=15)  # CR_NO_MORE_RES_DES
        with self.assertRaises(SlateError) as caught:
            self.discover([candidate], irq_status=51)  # CR_ACCESS_DENIED
        self.assertNotIsInstance(caught.exception, SlateDeviceAbsent)

    def test_no_partial_ids_foreign_buses_or_docking_indicators(self):
        with self.assertRaises(SlateDeviceAbsent):
            self.discover([
                (r'ACPI\OTHER\0', [r'ACPI\INT33D30'], [r'ACPI\PNP0C600']),
                (r'ACPI\DOCK\0', 1168, ['*PNP0C70']),
                (r'USB\OTHER\0', [r'ACPI\INT33D3'], ['*PNP0C60']),
            ])

    def test_discovery_errors_are_not_absence_and_cannot_enable_event_fallback(self):
        standard = (r'ACPI\OTHER\0', 1168, [r'ACPI\PNP0C60'])
        for candidates, interface in (
            ([standard], False),
            ([standard, (r'ACPI\INT33D3\1', 1168, 1168)], True),
            ([(r'ACPI\OTHER\0', 5, 1168)], True),
            ([(r'ACPI\OTHER\0', 1168, 5)], True),
            ([(r'ACPI\OTHER\0', b'\0\xfe\xff', 1168)], True),
            ([(r'ACPI\OTHER\0', '\0ACPI\\INT33D3\0\0'.encode('utf-16-le'), 1168)], True),
            ([(r'ACPI\OTHER\0', 'ACPI\\INT33D3\0'.encode('utf-16-le'), 1168)], True),
        ):
            with self.subTest(candidates=candidates, interface=interface):
                with self.assertRaises(SlateError) as caught:
                    self.discover(candidates, interface=interface)
                self.assertNotIsInstance(caught.exception, SlateDeviceAbsent)

    def test_discovery_distinguishes_absence_from_ambiguity(self):
        for instances, error in (((), SlateDeviceAbsent),
                                 ((r'ACPI\INT33D3\a', r'ACPI\INT33D3\b'), SlateError)):
            with self.subTest(instances=instances):
                device = object.__new__(NativeSlateDevice)
                device.SetupDiGetClassDevsW = mock.Mock(return_value=1)
                device.SetupDiEnumDeviceInfo = lambda handle, index, info: index < len(instances)
                device.SetupDiDestroyDeviceInfoList = mock.Mock()
                identities = iter(instances)

                def identity(handle, info, buffer, length, size):
                    buffer.value = next(identities)
                    return True

                device.SetupDiGetDeviceInstanceIdW = identity
                with mock.patch('ctypes.get_last_error', return_value=259, create=True):
                    with self.assertRaises(error) as caught:
                        device._physical_device_object_name(r'ACPI\INT33D3')
                if instances:
                    self.assertNotIsInstance(caught.exception, SlateDeviceAbsent)
                device.SetupDiDestroyDeviceInfoList.assert_called_once_with(1)

    def test_physical_reader_requests_only_generic_read(self):
        device = object.__new__(NativeSlateDevice)
        device.read_only = True
        device.CreateFileW = mock.Mock(return_value=123)
        self.assertEqual(device._open_pdo(r'\Device\PDO-test'), 123)
        self.assertEqual(device.CreateFileW.call_args.args[1], 0x80000000)

    def test_slate_capability_uses_the_unique_hardware_id_not_one_instance(self):
        for instance in (
            r"ACPI\INT33D3\2&DABA3FF&0",
            r"ACPI\INT33D3\2&OTHERFIRMWARE&0",
            r"acpi\int33d3\different",
        ):
            with self.subTest(instance=instance):
                self.assertTrue(slate_instance_matches(instance))
        for instance in (
            "",
            r"ACPI\INT33D30\2&DABA3FF&0",
            r"ACPI\INT33D4\2&DABA3FF&0",
            r"PCI\INT33D3\2&DABA3FF&0",
        ):
            with self.subTest(instance=instance):
                self.assertFalse(slate_instance_matches(instance))
        self.assertFalse(slate_instance_matches(r"ACPI\INT33D3\x", ""))

    def test_verified_raw_bytes_map_zero_to_slate_one_to_laptop(self):
        device = object.__new__(NativeSlateDevice)
        device._raw_read = lambda: 0
        self.assertTrue(device.read())
        device._raw_read = lambda: 1
        self.assertFalse(device.read())

    def test_toggle_refuses_more_than_one_write_and_surfaces_readback_mismatch(self):
        device = object.__new__(NativeSlateDevice)
        writes = []
        device.handle = 1
        device._raw_read = lambda: 1
        device.sleep = lambda _: None

        def write(handle, data, size, count, overlapped):
            del handle, data, size, overlapped
            writes.append(True)
            count._obj.value = 1
            return 1

        device.WriteFile = write
        with self.assertRaises(SlateError):
            device.set(True)
        self.assertEqual(len(writes), 1)


class QualifiedDisplayTests(unittest.TestCase):
    def test_native_rotation_after_settling_allows_one_correction_then_rolls_back(self):
        for recovered in (True, False):
            with self.subTest(recovered=recovered):
                display = FakeDisplay()
                failure = DisplayError(ErrorCode.DISPLAY_LOCK, 'rotation-lock-took-over')
                display.verify_software_target = mock.Mock(side_effect=[failure, None if recovered else failure])
                proxy = QualifiedDisplay(display, FakeContext(), service_registry=True, settle=lambda _: None)
                target = Target(mode='tent')
                expected = [('apply', 'tent')] * 2
                if recovered:
                    proxy.apply(target)
                else:
                    with self.assertRaises(DisplayError):
                        proxy.apply(target)
                    expected.append(('restore', False))
                self.assertEqual(display.calls, expected)

    def test_unqualified_session_cannot_rotate_the_display(self):
        display, context = FakeDisplay(), FakeContext()
        context.available = False
        with self.assertRaises(DisplayError) as caught:
            QualifiedDisplay(display, context, service_registry=True).apply(Target(mode='tent'))
        self.assertEqual(caught.exception.code, ErrorCode.DISPLAY_UNAVAILABLE)
        self.assertEqual(display.calls, [])

    def test_transient_context_blip_fails_softly_without_restore_or_release(self):
        display, context = FakeDisplay(), FakeContext()
        context.available = False
        context.snapshot = lambda: dict(
            suspended=False, error=None, display_on=True, control_available=False,
            presence_stale=True,
            presence=dict(session_id=1, console_session_id=1, active=True, locked=False),
        )
        slate = mock.Mock()
        proxy = QualifiedDisplay(display, context, slate, settle=lambda delay: None)
        with self.assertRaises(DisplayError) as caught:
            proxy.apply(Target(mode='tent'))
        self.assertEqual(caught.exception.detail, 'native-session-control-transient')
        self.assertEqual(display.calls, [])
        slate.release.assert_not_called()
