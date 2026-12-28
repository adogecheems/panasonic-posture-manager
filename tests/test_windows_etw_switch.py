"""ETW physical-switch parsing and fail-closed behavior."""
import struct
import ctypes as C
from types import SimpleNamespace
import unittest

from panasonic_posture.model import HardwareStatus
from panasonic_posture.windows.hardware.etw_switch import (
    ACPI_LAPTOP_NOTIFY, ACPI_TABLET_NOTIFY, AcpiPhysicalSwitch,
    _EventHeader, _EventRecord, _Guid, HID_EVENT_FILTER_GUID, parse_acpi_notification,
    WindowsHidEventFilterBackend,
)


class FakeBackend:
    def __init__(self):
        self.callback = None
        self.started = False
        self.closed = False
        self.failure = None

    def start(self, callback):
        self.callback = callback
        self.started = True

    def close(self):
        self.closed = True

    def emit(self, *words):
        self.callback(struct.pack('<' + 'I' * len(words), *words))


class PayloadTests(unittest.TestCase):
    def test_metadata_and_unknown_extensions_never_supply_a_transition(self):
        for words in ((0xCC, 0xCA), (0xCD, 0xCB), (0xC0, 0xCC, 0xCA), (0xCC, 0xCD)):
            with self.subTest(words=words):
                self.assertIsNone(parse_acpi_notification(struct.pack('<' + 'I'*len(words), *words)))

    def test_only_the_subscribed_provider_can_publish_event_115(self):
        backend = object.__new__(WindowsHidEventFilterBackend)
        backend.provider_guid = HID_EVENT_FILTER_GUID
        received = []
        backend._callback_ref = received.append
        record = _EventRecord()
        payload = struct.pack('<II', 0xC0, 0xCC)
        buffer = C.create_string_buffer(payload)
        record.UserData = C.addressof(buffer)
        record.UserDataLength = len(payload)
        record.EventHeader.EventDescriptor.Id = 115
        backend._on_record(C.pointer(record))
        self.assertEqual(received, [])
        record.EventHeader.ProviderId = _Guid.parse(HID_EVENT_FILTER_GUID)
        backend._on_record(C.pointer(record))
        self.assertEqual(received, [payload])

    def test_consumer_return_invalidates_physical_source_unless_stopping(self):
        for stopping, result in ((False, 0), (False, 5), (True, 0), (True, 1223)):
            with self.subTest(stopping=stopping, result=result):
                backend = object.__new__(WindowsHidEventFilterBackend)
                backend._consumer_handle = C.c_uint64(1)
                backend._advapi = SimpleNamespace(ProcessTrace=lambda *args: result)
                backend._started = not stopping
                backend._failure = None
                switch = AcpiPhysicalSwitch(backend)
                switch._started = True
                switch._ingest(struct.pack('<II', 0xc0, ACPI_LAPTOP_NOTIFY))
                backend._process()
                self.assertEqual(switch.query(),
                    (False, HardwareStatus.OK) if stopping else (None, HardwareStatus.READ_ERROR))

    def test_windows_x64_etw_layout_assumptions(self):
        self.assertEqual(C.sizeof(_EventHeader), 80)
        self.assertEqual(C.sizeof(_EventRecord), 112)

    def test_only_unambiguous_acpi_transition_is_accepted(self):
        self.assertTrue(parse_acpi_notification(
            struct.pack('<II', 0xC0, ACPI_TABLET_NOTIFY)))
        self.assertFalse(parse_acpi_notification(
            struct.pack('<II', 0xC0, ACPI_LAPTOP_NOTIFY)))
        for payload in (b'', b'\xcc', struct.pack('<II', 0xC0, 0xCF),
                        struct.pack('<III', 0xC0, ACPI_TABLET_NOTIFY, ACPI_LAPTOP_NOTIFY)):
            with self.subTest(payload=payload):
                self.assertIsNone(parse_acpi_notification(payload))

    def test_real_provider_message_prefix_is_not_mistaken_for_state(self):
        tablet = (
            'Received ACPI Notification\0\0'.encode('utf-16-le')
            + struct.pack('<I', ACPI_TABLET_NOTIFY)
        )
        laptop = (
            'Received ACPI Notification\0\0'.encode('utf-16-le')
            + struct.pack('<I', ACPI_LAPTOP_NOTIFY)
        )
        self.assertTrue(parse_acpi_notification(tablet))
        self.assertFalse(parse_acpi_notification(laptop))
        for value in (0xCA, 0xCB):
            self.assertIsNone(parse_acpi_notification(
                'Received ACPI Notification\0\0'.encode('utf-16-le')
                + struct.pack('<I', value)))


class PhysicalSwitchTests(unittest.TestCase):
    def test_generic_mode_requires_a_real_event_before_admission(self):
        backend = FakeBackend()
        reads = []
        switch = AcpiPhysicalSwitch(
            backend,
            initial_reader=lambda: reads.append(True) or False,
            trusted_startup_baseline=False,
        )
        switch.start()
        switch.bootstrap()
        switch.finalize_bootstrap(False)
        self.assertEqual(reads, [])
        for words in ((0xC0, 0xCA), (0xC0, 0xCB), (0xC0, 0xCC, 0xCD)):
            backend.emit(*words)
            self.assertEqual(switch.query(), (None, HardwareStatus.ABSENT))
        backend.emit(0xC0, ACPI_TABLET_NOTIFY)
        self.assertEqual(switch.query(), (True, HardwareStatus.OK))
        backend.emit(0xC0, ACPI_LAPTOP_NOTIFY)
        self.assertEqual(switch.query(), (False, HardwareStatus.OK))
        switch.invalidate()
        self.assertEqual(switch.query(), (None, HardwareStatus.ABSENT))
        backend.emit(0xC0, ACPI_LAPTOP_NOTIFY)
        self.assertEqual(switch.query(), (False, HardwareStatus.OK))
        switch.close()

    def test_permission_failure_does_not_publish_a_physical_state(self):
        class Denied(FakeBackend):
            def start(self, callback):
                raise PermissionError('not LocalSystem')

        backend = Denied()
        switch = AcpiPhysicalSwitch(backend)
        switch.start()
        self.assertEqual(switch.query(), (None, HardwareStatus.PERMISSION))


if __name__ == '__main__':
    unittest.main()
