"""Wake-event publication: signal-only transport and runtime change detection."""
import unittest
import ctypes as C
import sys
from unittest.mock import Mock
from uuid import uuid4

from panasonic_posture.windows.common.security import HANDLE, I32

from panasonic_posture.model import HardwareStatus, StateSnapshot
from panasonic_posture.windows.ipc.wake import (
    WAIT_OBJECT_0,
    WAIT_TIMEOUT,
    WakeEvent,
)
from panasonic_posture.windows.service.runtime import HardwareRuntime


class WakeEventTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'win32', 'native event ACL requires Windows')
    def test_create_uses_a_null_dacl_instead_of_the_service_token_default(self):
        event = WakeEvent(name=f'PanasonicPostureManager.Wake.Test.{uuid4().hex}')
        event.create()
        self.addCleanup(event.close)
        descriptor, dacl = HANDLE(), HANDLE()
        api = event.security.advapi
        event.security._fn(api, 'GetSecurityDescriptorDacl', I32, HANDLE,
                           C.POINTER(I32), C.POINTER(HANDLE), C.POINTER(I32))
        error = api.GetSecurityInfo(event.handle, 6, 4, None, None, C.byref(dacl), None,
                                    C.byref(descriptor))
        self.assertEqual(error, 0)
        try:
            present, defaulted = I32(), I32()
            self.assertTrue(api.GetSecurityDescriptorDacl(
                descriptor, C.byref(present), C.byref(dacl), C.byref(defaulted)))
            self.assertTrue(present.value)
            self.assertIsNone(dacl.value)
        finally:
            event.kernel.LocalFree(descriptor)

    @unittest.skipUnless(sys.platform == 'win32', 'native named events require Windows')
    def test_named_event_roundtrip_auto_resets(self):
        # An unqualified name lands in the session-local namespace, so the
        # unprivileged test process can create it while the production name
        # uses Global\ for cross-session visibility.
        publisher = WakeEvent(name='PanasonicPostureManager.Wake.Test')
        publisher.create()
        self.addCleanup(publisher.close)
        watcher = WakeEvent(name='PanasonicPostureManager.Wake.Test')
        watcher.open()
        self.addCleanup(watcher.close)
        self.assertEqual(watcher.wait(0), WAIT_TIMEOUT)
        publisher.publish()
        self.assertEqual(watcher.wait(1000), WAIT_OBJECT_0)
        # The auto-reset event is consumed by one waiter.
        self.assertEqual(watcher.wait(0), WAIT_TIMEOUT)


class RuntimeWakeTests(unittest.TestCase):
    def test_publishes_once_per_state_change_and_closes(self):
        state = StateSnapshot(instance='test')
        wake, switch = Mock(), Mock()
        switch.query.return_value = False, HardwareStatus.OK
        runtime = HardwareRuntime(
            engine=Mock(state=state), switch=switch, sensor=Mock(), runtime=Mock(),
            server_factory=lambda admission: Mock(published_state=state),
            launcher_factory=Mock, supervisor_factory=Mock(return_value=Mock(closed=True)),
            power_factory=lambda callback: Mock(error=None), wake=wake,
        )
        try:
            runtime.start()
            wake.create.assert_called_once()
            runtime.poll()
            runtime.poll()
            wake.publish.assert_called_once()
            state.generation += 1
            runtime.poll()
            self.assertEqual(wake.publish.call_count, 2)
        finally:
            runtime.close()
        wake.close.assert_called_once()
