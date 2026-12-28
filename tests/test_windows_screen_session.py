"""Windows session bridge publication and cancellation ordering."""
from concurrent.futures import ThreadPoolExecutor
import time
from types import SimpleNamespace
import unittest

from panasonic_posture.model import StateSnapshot
from panasonic_posture.session.failures import ServiceError
from panasonic_posture.windows.session.bridge import SessionBridge


class BridgeTests(unittest.TestCase):
    def test_close_rejects_receipt_accepted_before_snapshot_publication(self):
        bridge = SessionBridge(StateSnapshot(), lambda: True)
        engine = SimpleNamespace(session_update=lambda *args, **kwargs: True)
        with ThreadPoolExecutor(max_workers=1) as worker:
            request = worker.submit(bridge.session_update, 0, False)
            deadline = time.monotonic() + 2
            while bridge._requests.empty() and time.monotonic() < deadline: time.sleep(.001)
            bridge.drain(engine, 'owner-fixture')
            bridge.close()
            with self.assertRaises(ServiceError): request.result(timeout=2)

    def test_successful_receipt_is_not_returned_before_the_updated_snapshot_is_published(self):
        bridge = SessionBridge(StateSnapshot(session_connected=False), lambda: True)
        engine = SimpleNamespace(session_update=lambda *args, **kwargs: True)
        with ThreadPoolExecutor(max_workers=1) as worker:
            def receipt_then_read():
                bridge.session_update(0, False)
                return bridge.get_state().session_connected
            request = worker.submit(receipt_then_read)
            deadline = time.monotonic() + 2
            while bridge._requests.empty() and time.monotonic() < deadline: time.sleep(.001)
            bridge.drain(engine, 'owner-fixture')
            self.assertFalse(request.done(), 'success must follow the accepted-state publication')
            bridge.publish(StateSnapshot(session_connected=True))
            self.assertTrue(request.result(timeout=2))
        bridge.close()

    def test_native_startup_role_rejects_other_sessions_without_requiring_unlock(self):
        from unittest.mock import patch
        from panasonic_posture.windows.session.screen_session import require_native_user
        security = SimpleNamespace(require_unprivileged=lambda: None,
            process_identity=lambda pid: SimpleNamespace(session_id=1),
            kernel=SimpleNamespace(WTSGetActiveConsoleSessionId=lambda: 1))
        with patch('panasonic_posture.windows.common.security.WindowsSecurity', return_value=security):
            require_native_user()
            for console in (0, 0xffffffff, 2):
                security.kernel.WTSGetActiveConsoleSessionId = lambda: console
                with self.assertRaises(PermissionError): require_native_user()

    def test_bridge_only_mutates_engine_when_owner_drains_and_discards_cancelled_requests(self):
        calls = []
        bridge = SessionBridge(StateSnapshot(), lambda: True)
        engine = SimpleNamespace(session_update=lambda *args, **kw: calls.append(args) or True)
        with ThreadPoolExecutor(max_workers=1) as worker:
            request = worker.submit(bridge.session_update, 3, True)
            deadline = time.monotonic() + 2
            while bridge._requests.empty() and time.monotonic() < deadline: time.sleep(.001)
            self.assertEqual(calls, [])
            bridge.drain(engine, 'owner-fixture')
            bridge.publish(StateSnapshot())
            request.result(timeout=2)
            expired = worker.submit(bridge.session_update, 4, True)
            with self.assertRaises(ServiceError): expired.result(timeout=2)
            bridge.drain(engine, 'owner-fixture')
            self.assertEqual(len(calls), 1)
            pending = worker.submit(bridge.session_update, 5, True)
            while bridge._requests.empty() and time.monotonic() < deadline + 2: time.sleep(.001)
            bridge.close()
            with self.assertRaises(ServiceError): pending.result(timeout=2)
        with self.assertRaises(ServiceError): bridge.get_state()

if __name__ == '__main__': unittest.main()
