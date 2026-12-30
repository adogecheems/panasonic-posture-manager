"""Observable display writes, lease receipts and hardware handoff deadlines."""

from concurrent.futures import Future
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from panasonic_posture.contracts import ErrorCode
from panasonic_posture.model import HardwareStatus, StateSnapshot, Target
from panasonic_posture.session.failures import (
    DisplayError, FailureKind, ServiceError, TRANSIENT_CONTROL_DETAIL,
)
from panasonic_posture.session.runtime import SessionRuntime
from panasonic_posture.tasks import InlineExecutor


class PausableExecutor(InlineExecutor):
    """Delay one worker without blocking the test's virtual clock."""

    def __init__(self):
        self.paused = False
        self.pending = []

    def submit(self, fn, /, *args):
        if not self.paused:
            return super().submit(fn, *args)
        future = Future()
        self.pending.append((future, fn, args))
        return future

    def run_next(self):
        future, fn, args = self.pending.pop(0)
        try:
            future.set_result(fn(*args))
        except Exception as error:
            future.set_exception(error)

    def cancel_pending(self):
        for future, _, _ in self.pending:
            future.cancel()


class RefreshTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.state = StateSnapshot(
            instance="fixture", generation=1, session_connected=True, supported=True,
            hardware=False, hardware_status=HardwareStatus.OK, target=Target(mode="tablet"),
        )
        self.client = SimpleNamespace(get_state=lambda: self.state, session_update=self.update)
        self.display = SimpleNamespace(
            apply=lambda target: self.events.append(("apply", target.mode)),
            restore=lambda: self.events.append(("restore",)),
            hold_orientation=lambda: self.events.append(("hold",)),
            needs_refresh=lambda target: target.mode == "tablet",
            refresh=lambda state: self.events.append(("refresh", state.generation)),
        )

    def update(self, generation, ready, code, detail):
        self.events.append(("feedback", generation, ready))
        if generation == self.state.generation:
            self.state = replace(self.state, error_code=code or None)

    def start(self, *, executor=None, lease_executor=None, **options):
        runtime = SessionRuntime(
            self.client, self.display, None, display_refresh=self.display,
            executor=executor or InlineExecutor(), lease_executor=lease_executor or InlineExecutor(),
            **options,
        )
        self.addCleanup(runtime.close)
        runtime.tick(0)
        return runtime

    def test_ready_receipt_precedes_rate_limited_refresh(self):
        runtime = self.start()
        runtime.tick(0)
        runtime.tick(0)
        self.assertEqual(self.events, [
            ("apply", "tablet"), ("feedback", 1, True), ("refresh", 1),
        ])
        runtime.tick(0.2)
        self.assertEqual(self.events.count(("refresh", 1)), 2)
        self.state = replace(self.state, generation=2, target=Target(mode="tent"))
        runtime.tick(0.3)
        runtime.tick(0.5)
        self.assertEqual(self.events[-2:], [("apply", "tent"), ("feedback", 2, True)])

    def test_refresh_failure_withdraws_success_before_restore_then_clears_echoed_error(self):
        runtime = self.start()
        refresh = self.display.refresh
        self.display.refresh = Mock(side_effect=DisplayError(ErrorCode.DISPLAY_UNAVAILABLE))
        runtime.tick(0.2)
        self.assertEqual(self.events[-2:], [("feedback", 1, False), ("restore",)])
        self.assertEqual(self.state.error_code, ErrorCode.DISPLAY_UNAVAILABLE)
        self.display.refresh = refresh
        self.events.clear()
        now = runtime.retry_at + 0.01
        runtime.tick(now)
        self.assertIn(("feedback", 1, True), self.events)
        self.assertIsNone(self.state.error_code)
        runtime.tick(now + 0.2)
        self.assertEqual(self.events[-1], ("refresh", 1))
        self.assertTrue(runtime.ready)

    def test_failed_apply_releases_previous_posture_before_retrying(self):
        runtime = self.start()
        self.state = replace(self.state, generation=2, target=Target(mode="laptop"))
        self.display.apply = Mock(side_effect=[DisplayError(ErrorCode.DISPLAY_LAYOUT), None])
        self.display.restore = Mock(side_effect=OSError("panel unavailable"))
        runtime.tick(0.2)
        self.assertEqual(self.events[-1], ("feedback", 2, False))
        self.assertEqual(self.state.error_code, ErrorCode.DISPLAY_LAYOUT)
        self.display.restore.assert_called_once_with()
        runtime.tick(0.3)
        self.display.restore.assert_called_once_with()

        self.display.restore.side_effect = None
        now = runtime.retry_at + 0.1
        runtime.tick(now)
        self.assertEqual(self.display.restore.call_count, 2)
        self.assertEqual(self.display.apply.call_count, 1)
        self.assertFalse(runtime.ready)
        runtime.tick(now + 0.1)
        self.assertEqual(self.events[-1], ("feedback", 2, True))
        self.assertIsNone(self.state.error_code)

    def test_transient_control_loss_during_apply_preserves_ownership(self):
        runtime = self.start()
        self.events.clear()
        self.state = replace(self.state, generation=2, target=Target(mode="stand"))
        self.display.apply = Mock(side_effect=[
            DisplayError(ErrorCode.DISPLAY_UNAVAILABLE, TRANSIENT_CONTROL_DETAIL), None,
        ])
        runtime.tick(0.2)
        self.assertEqual(self.events, [])
        runtime.tick(0.8)
        self.assertEqual(self.events, [("feedback", 2, True)])

    def test_refresh_discarded_when_the_target_changes_during_the_write(self):
        def change_target(state):
            self.state = replace(state, generation=2, target=Target(mode="stand"))

        runtime = self.start()
        self.events.clear()
        self.display.refresh = change_target
        runtime.tick(0.2)
        self.assertEqual(self.events, [("apply", "stand"), ("feedback", 2, True)])

    def test_busy_display_renews_without_claiming_success_and_restores_on_denial(self):
        executor = PausableExecutor()
        runtime = self.start(executor=executor)
        self.addCleanup(executor.cancel_pending)
        executor.paused = True
        runtime.tick(0.2)
        executor.run_next()  # Read the snapshot and leave the display refresh pending.
        runtime.drain_completed_tasks(0.2)
        self.events.clear()
        runtime.tick(1.3)
        self.assertEqual(self.events, [("feedback", 1, False)])
        self.client.session_update = Mock(side_effect=ServiceError(kind=FailureKind.REJECTED))
        runtime.tick(2.6)
        self.assertFalse(runtime.ready)
        self.assertNotIn(("restore",), self.events)
        executor.paused = False
        while executor.pending:
            executor.run_next()
        runtime.drain_completed_tasks(2.6)
        self.assertEqual(self.events, [("feedback", 1, False), ("refresh", 1), ("restore",)])

    def test_keepalive_reads_on_idle_lease_channel_without_an_extra_receipt(self):
        lease = PausableExecutor()
        lease.paused = True
        self.client.get_state = Mock(return_value=self.state)
        runtime = self.start(lease_executor=lease, lease_keepalive=True)
        for now in (0.2, 3.1):
            runtime.tick(now)
            before = list(self.events)
            self.client.get_state.reset_mock()
            lease.run_next()
            self.client.get_state.assert_called_once_with()
            self.assertFalse(lease.pending)
            self.assertEqual(self.events, before)

    def test_unavailable_restore_retries_a_failure_but_never_confirms_ready(self):
        self.state = replace(self.state, target=Target(mode="unavailable"))
        apply = self.display.apply = Mock(side_effect=[DisplayError(ErrorCode.DISPLAY_UNAVAILABLE), None])
        runtime = self.start()
        self.assertTrue(runtime.retry_display)
        now = runtime.retry_at + 0.1
        runtime.tick(now)
        runtime.tick(now + 1)
        self.assertEqual(apply.call_count, 2)
        self.assertFalse(runtime.ready)
        self.assertFalse(any(e[2] for e in self.events if e[0] == "feedback"))

    def test_handoff_wait_does_not_restart_on_bad_reads_or_pending_posture(self):
        pending = replace(self.state, posture_pending=True, target=Target(mode="unavailable"))
        self.state = pending
        runtime = self.start(defer_hardware_handoff=True)
        self.state = replace(pending, hardware=None, hardware_status=HardwareStatus.READ_ERROR,
                             posture_pending=False)
        runtime.tick(1)
        self.state = pending
        runtime.tick(1.9)
        self.assertTrue(self.events)
        self.assertTrue(all(event == ("hold",) for event in self.events))
        runtime.tick(2)
        self.assertIn(("apply", "unavailable"), self.events)
        for now in (2.1, 4.2, 7):
            runtime.tick(now)
        self.assertEqual(self.events.count(("apply", "unavailable")), 1)
        self.assertFalse(any(e[2] for e in self.events if e[0] == "feedback"))
        self.state = replace(self.state, generation=2, posture_pending=False, target=Target(mode="stand"))
        runtime.tick(7.1)
        self.assertEqual(self.events[-2:], [("apply", "stand"), ("feedback", 2, True)])

    def test_release_waits_once_whether_the_first_target_is_settled_or_pending(self):
        initial = self.state
        for pending in (True, False):
            with self.subTest(pending=pending):
                self.events = []
                self.state = replace(initial, hardware=not pending, posture_pending=pending,
                                     target=Target(mode="unavailable" if pending else "hardware"))
                runtime = self.start(defer_hardware_handoff=True)
                self.assertIn(("hold",) if pending else ("apply", "hardware"), self.events)
                self.state = replace(self.state, generation=2, hardware=False, posture_pending=False,
                                     target=Target(mode="tent"))
                self.events.clear()
                runtime.tick(0.2)
                runtime.tick(1.9)
                self.assertIn(("hold",), self.events)
                self.assertNotIn(("apply", "tent"), self.events)
                self.assertFalse(runtime.ready)
                runtime.tick(2.01 if pending else 2.21)
                self.assertEqual(self.events.count(("apply", "tent")), 1)
                self.assertEqual(self.events[-1], ("feedback", 2, True))

    def test_physical_reentry_cancels_the_wait_and_the_next_release_gets_a_new_deadline(self):
        pending = replace(self.state, posture_pending=True, target=Target(mode="unavailable"))
        self.state = pending
        runtime = self.start(defer_hardware_handoff=True)
        self.state = replace(pending, generation=2, hardware=True, posture_pending=False,
                             target=Target(mode="hardware"))
        runtime.tick(1)
        self.assertEqual(self.events[-2:], [("apply", "hardware"), ("feedback", 2, True)])
        self.state = replace(pending, generation=3)
        runtime.tick(1.5)
        runtime.tick(2.1)
        self.assertEqual(self.events[-1], ("hold",))
        runtime.tick(3.5)
        self.assertIn(("apply", "unavailable"), self.events)

    def test_transient_control_loss_during_hold_does_not_restore_or_withdraw(self):
        self.state = replace(self.state, posture_pending=True, target=Target(mode="unavailable"))
        self.display.hold_orientation = Mock(side_effect=DisplayError(
            ErrorCode.DISPLAY_UNAVAILABLE, TRANSIENT_CONTROL_DETAIL))
        runtime = self.start(defer_hardware_handoff=True)
        self.display.hold_orientation.assert_called_once()
        self.assertFalse(self.events)
        self.display.hold_orientation.side_effect = None
        runtime.tick(0.6)
        self.assertEqual(self.display.hold_orientation.call_count, 2)
        self.assertFalse(self.events)
