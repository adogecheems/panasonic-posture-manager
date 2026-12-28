"""Physical indicator reads, qualified display writes and recovery."""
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


class FakeSlateDevice:
    def __init__(self, state=False):
        self.state = state
        self.sets = []
        self.closed = False
        self.fail_set = False

    def read(self):
        return self.state

    def set(self, slate):
        self.sets.append(slate)
        if self.fail_set:
            raise SlateError('write failed')
        changed = self.state != slate
        self.state = slate
        return changed

    def close(self):
        self.closed = True


class FakeContext:
    def __init__(self):
        self.available = True
        self.closed = False

    def control_available(self):
        return self.available

    def poll(self):
        pass

    def close(self):
        self.closed = True


class FakeDisplay:
    def __init__(self):
        self.calls = []
        self.fail = False

    def apply(self, target):
        self.calls.append(('apply', target.mode))
        if self.fail:
            raise DisplayError('display-transform-rejected')

    def hold_orientation(self):
        self.calls.append(('hold', None))

    def restore(self, normal=False):
        self.calls.append(('restore', normal))


def healthy(value=False):
    return lambda: (value, HardwareStatus.OK)


class SlateNotifierTests(unittest.TestCase):
    def test_corrupt_record_is_not_isolated_before_the_physical_gate_is_healthy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'slate.json'
            path.write_bytes(b'{')
            device = FakeSlateDevice(False)
            status = [HardwareStatus.ABSENT]
            notifier = SlateNotifier(device, SlateJournal(path),
                                     hardware_query=lambda: (False, status[0]))
            self.addCleanup(notifier.close)
            self.assertTrue(path.exists())
            notifier.release()  # An idempotent release must also remain read-only.
            with self.assertRaises(SlateError):
                notifier.sync_mode('tent')
            self.assertEqual(path.read_bytes(), b'{')
            self.assertEqual(device.sets, [])
            status[0] = HardwareStatus.OK
            notifier.sync_mode('tent')
            isolated = list(path.parent.glob('slate.json.corrupt-*'))
            self.assertEqual(len(isolated), 1)
            self.assertEqual(isolated[0].read_bytes(), b'{')
            self.assertTrue(device.state)

    def test_every_write_and_clear_is_blocked_until_the_physical_source_is_healthy(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = SlateJournal(Path(directory) / 'slate.json')
            journal.save(False, True)
            device = FakeSlateDevice(True)
            notifier = SlateNotifier(device, journal, hardware_query=lambda: (None, HardwareStatus.ABSENT))
            for action in (lambda: notifier.sync_mode('laptop'), notifier.release):
                with self.assertRaises(SlateError):
                    action()
            self.assertEqual(device.sets, [])
            self.assertIsNotNone(journal.load())

    def test_fold_and_stale_laptop_requests_never_interrupt_tablet_ownership(self):
        for recovered in (False, True):
            with self.subTest(recovered=recovered), tempfile.TemporaryDirectory() as directory:
                journal = SlateJournal(Path(directory) / 'slate.json')
                device = FakeSlateDevice(recovered)
                if recovered:
                    journal.save(False, True)
                notifier = SlateNotifier(device, journal, hardware_query=healthy(True))
                for mode in ('tent', 'stand', 'hardware', 'laptop'):
                    notifier.sync_mode(mode)
                    self.assertTrue(device.state)
                    self.assertNotIn(False, device.sets)
                    self.assertFalse(journal.load().original)
                notifier.close()
                self.assertFalse(device.state)
                self.assertIsNone(journal.load())

    def test_recovery_for_laptop_restores_and_clears_without_an_extra_flash(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = SlateJournal(Path(directory) / 'slate.json')
            journal.save(False, True)
            device = FakeSlateDevice(True)
            notifier = SlateNotifier(device, journal, hardware_query=healthy())
            self.assertFalse(notifier.sync_mode('laptop'))
            self.assertEqual(device.sets, [False, False])
            self.assertFalse(device.state)
            self.assertIsNone(journal.load())

    def test_failed_notification_preserves_a_recoverable_baseline(self):
        for recovered in (False, True):
            with self.subTest(recovered=recovered), tempfile.TemporaryDirectory() as directory:
                journal = SlateJournal(Path(directory) / 'slate.json')
                device = FakeSlateDevice(recovered)
                if recovered:
                    journal.save(False, True)
                notifier = SlateNotifier(device, journal, hardware_query=healthy(recovered))
                device.fail_set = True
                with self.assertRaises(SlateError):
                    notifier.sync_mode('hardware' if recovered else 'tent')
                self.assertFalse(journal.load().original)
                self.assertEqual(device.state, recovered)
                device.fail_set = False
                notifier.close()
                self.assertFalse(device.state)
                self.assertIsNone(journal.load())

    def test_an_unchanged_set_result_does_not_adopt_a_new_baseline(self):
        for persistent in (False, True):
            with self.subTest(persistent=persistent), tempfile.TemporaryDirectory() as directory:
                journal = SlateJournal(Path(directory) / 'slate.json') if persistent else None
                device = FakeSlateDevice(False)
                notifier = SlateNotifier(device, journal, hardware_query=healthy())
                device.state = True  # External state already matches the next target.
                self.assertFalse(notifier.sync_mode('tent'))
                notifier.release()
                self.assertFalse(device.state)
                if journal is not None:
                    self.assertIsNone(journal.load())

    def test_failed_release_keeps_the_journal_for_the_next_startup(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = SlateJournal(Path(directory) / 'slate.json')
            device = FakeSlateDevice(False)
            notifier = SlateNotifier(device, journal, hardware_query=healthy())
            notifier.sync_mode('tent')
            device.fail_set = True
            with self.assertRaises(SlateError):
                notifier.release()
            self.assertIsNotNone(journal.load())
            device.fail_set = False
            notifier.close()
            self.assertFalse(device.state)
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

    def test_device_toggle_is_conditional_and_read_back(self):
        device = object.__new__(NativeSlateDevice)
        state = [1]
        writes = []
        device.handle = 1
        device._raw_read = lambda: state[0]
        device.sleep = lambda _: None

        def write(handle, data, size, count, overlapped):
            del handle, data, size, overlapped
            writes.append(True)
            state[0] = 0
            count._obj.value = 1
            return 1

        device.WriteFile = write
        self.assertTrue(device.set(True))
        self.assertEqual(writes, [True])
        self.assertFalse(device.set(True))
        self.assertEqual(writes, [True])

    def test_verified_raw_bytes_map_zero_to_slate_one_to_laptop(self):
        device = object.__new__(NativeSlateDevice)
        device._raw_read = lambda: 0
        self.assertTrue(device.read())
        device._raw_read = lambda: 1
        self.assertFalse(device.read())

    def test_toggle_refuses_more_than_one_write_and_surfaces_readback_mismatch(self):
        device = object.__new__(NativeSlateDevice)
        writes = []
        sleeps = []
        device.handle = 1
        device._raw_read = lambda: 1
        device.sleep = sleeps.append

        def write(handle, data, size, count, overlapped):
            del handle, data, size, overlapped
            writes.append(True)
            count._obj.value = 1
            return 1

        device.WriteFile = write
        with self.assertRaises(SlateError):
            device.set(True)
        self.assertEqual(len(writes), 1)
        self.assertEqual(len(sleeps), 10)


class QualifiedDisplayTests(unittest.TestCase):
    def test_posture_publication_respects_display_handoff_order(self):
        for mode, order in (
            ('tent', ['notify', .5, 'apply']),
            ('stand', ['notify', .5, 'apply']),
            ('hardware', ['notify', 'apply']),
            ('laptop', ['apply', 'notify']),
        ):
            with self.subTest(mode=mode):
                events = []
                display, slate = FakeDisplay(), mock.Mock()
                display.apply = lambda target: events.append('apply')
                slate.sync_mode.side_effect = lambda mode: events.append('notify')
                QualifiedDisplay(display, FakeContext(), slate, settle=events.append).apply(Target(mode=mode))
                slate.sync_mode.assert_called_once_with(mode)
                self.assertEqual(events, order)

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

    def test_native_handoff_never_republishes_a_software_posture(self):
        for mode in ('laptop', 'tent'):
            with self.subTest(mode=mode):
                display, slate = FakeDisplay(), mock.Mock()
                if mode == 'laptop':
                    display.native_handoff_active = True
                else:
                    display.verify_software_target = mock.Mock(
                        side_effect=DisplayError(ErrorCode.DISPLAY_LOCK, 'physical-tablet-took-over'))
                QualifiedDisplay(display, FakeContext(), slate, settle=lambda _: None).apply(Target(mode=mode))
                self.assertEqual(display.calls, [('apply', mode)])
                slate.sync_mode.assert_called_with('hardware')
                slate.release.assert_not_called()

    def test_notification_failure_restores_display_and_releases_slate(self):
        slate = mock.Mock()
        slate.sync_mode.side_effect = SlateError('device unavailable')
        display, context = FakeDisplay(), FakeContext()
        proxy = QualifiedDisplay(
            display,
            context,
            slate,
            settle=lambda delay: None,
        )
        with self.assertRaises(DisplayError) as caught:
            proxy.apply(Target(mode='tent'))
        self.assertEqual(caught.exception.detail, 'convertible-slate-notification-failed')
        self.assertEqual(
            display.calls,
            [('restore', False)],
        )
        slate.release.assert_called_once_with()

    def test_display_failure_keeps_the_existing_slate_lease(self):
        slate = mock.Mock()
        display, context = FakeDisplay(), FakeContext()
        display.fail = True
        proxy = QualifiedDisplay(
            display,
            context,
            slate,
            settle=lambda delay: None,
        )
        with self.assertRaises(DisplayError):
            proxy.apply(Target(mode='tent'))
        self.assertEqual(display.calls, [('apply', 'tent'), ('restore', False)])
        slate.sync_mode.assert_called_once_with('tent')
        slate.release.assert_not_called()

    def test_unqualified_session_cannot_rotate_the_display(self):
        display, context = FakeDisplay(), FakeContext()
        context.available = False
        with self.assertRaises(DisplayError) as caught:
            QualifiedDisplay(display, context, service_registry=True).apply(Target(mode='tent'))
        self.assertEqual(caught.exception.code, ErrorCode.DISPLAY_UNAVAILABLE)
        self.assertEqual(display.calls, [])

    def test_session_loss_mid_apply_releases_the_slate_lease(self):
        display, context, slate = FakeDisplay(), FakeContext(), mock.Mock()
        display.apply = lambda _: setattr(context, 'available', False)
        with self.assertRaises(DisplayError):
            QualifiedDisplay(display, context, slate, settle=lambda _: None).apply(Target(mode='tent'))
        slate.release.assert_called_once_with()

    def test_restore_releases_slate_even_if_display_restore_fails(self):
        class Display(FakeDisplay):
            def restore(self, normal=False):
                super().restore(normal)
                raise DisplayError('display-identity-changed')

        slate = mock.Mock()
        with self.assertRaises(DisplayError):
            QualifiedDisplay(Display(), FakeContext(), slate).restore()
        slate.release.assert_called_once_with()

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
