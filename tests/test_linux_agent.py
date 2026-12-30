"""Tests for the session adapter state machine and the D-Bus client.

The adapter is driven with fake D-Bus/display/notification objects and a fake
clock; no real GNOME session, hardware or system bus is involved.
"""

import copy
import threading
import unittest
from concurrent.futures import Executor, Future
from unittest import mock

from tests._test_support import require_linux

require_linux()

from gi.repository import Gio, GLib

from panasonic_posture.linux.contracts import protocol, state_codec
from panasonic_posture.model import StateSnapshot, Target, dumps_state
from panasonic_posture.linux.contracts.protocol import ErrorCode
from panasonic_posture.linux.session.agent import Agent
from panasonic_posture.linux.session.client import SystemClient
from panasonic_posture.linux.session.display import DisplayError
from panasonic_posture.linux.session.notify import DesktopNotifier
from panasonic_posture.session.failures import ServiceError, FailureKind
from panasonic_posture.linux.session.dbus_errors import service_error
from panasonic_posture.session.runtime import SessionRuntime
from panasonic_posture.tasks import InlineExecutor


def make_state(
    generation=1,
    instance="instance-a",
    pending_notification=None,
    pending_prompt=None,
    error_code=None,
    target=None,
    session_connected=True,
):
    return StateSnapshot(
        instance=instance,
        generation=generation,
        pose="tent",
        manual="auto",
        tent_prompt=True,
        target=target
        or Target(mode="tent", tablet=True, rotation=180, disable_internal_input=True),
        pending_notification=pending_notification,
        pending_prompt=pending_prompt,
        error_code=error_code,
        error_detail=None,
        session_connected=session_connected,
    )


class Ticker:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class DeferredExecutor(Executor):
    """Hold submitted work until the test explicitly releases it."""

    def __init__(self):
        self.calls = []

    def submit(self, fn, /, *args, **kwargs):
        future = Future()
        self.calls.append((future, fn, args, kwargs))
        return future

    def run_next(self):
        future, fn, args, kwargs = self.calls.pop(0)
        try:
            future.set_result(fn(*args, **kwargs))
        except BaseException as error:
            future.set_exception(error)

    def shutdown(self, wait=True, *, cancel_futures=False):
        del wait, cancel_futures


class FakeSystemBus:
    """Minimal system bus: GetNameOwner/GetConnectionUnixUser for the adapter."""

    def __init__(self, owner=None, owner_uid=1000, error=None, uid_error=None):
        self.owner = owner
        self.owner_uid = owner_uid
        self.error = error
        self.uid_error = uid_error

    def call_sync(self, dest, path, iface, method, params, reply_type, flags, timeout, cancellable):
        if method == "GetNameOwner":
            if self.error is not None:
                raise self.error
            return GLib.Variant("(s)", (self.owner,))
        if method == "GetConnectionUnixUser":
            if self.uid_error is not None:
                raise self.uid_error
            return GLib.Variant("(u)", (self.owner_uid,))
        raise AssertionError(f"unexpected bus call {method}")


class FakeLoop:
    def __init__(self, events):
        self.events = events

    def run(self):
        self.events.append("run")

    def quit(self):
        self.events.append("quit")


class FakeClient:
    def __init__(self, state, events=None):
        self.state = state
        self.events = events
        self.updates = []
        self.update_error = None
        self.get_error = None
        self.confirmations = []
        self.stand_confirmations = []
        self.get_calls = 0

    def get_state(self):
        self.get_calls += 1
        if self.events is not None:
            self.events.append("get_state")
        if self.get_error is not None:
            raise self.get_error
        return copy.deepcopy(self.state)

    def session_update(self, generation, ready, error_code, error_detail):
        self.updates.append((generation, ready, error_code, error_detail))
        if self.update_error is not None:
            raise self.update_error

    def confirm_tent(self, epoch):
        self.confirmations.append(epoch)

    def confirm_stand(self, epoch):
        self.stand_confirmations.append(epoch)


class FakeDisplay:
    def __init__(self, errors=()):
        self.errors = list(errors)
        self.attempts = []
        self.applied = []
        self.restores = 0

    def apply(self, target):
        self.attempts.append(target)
        if self.errors:
            error = self.errors.pop(0)
            if error is not None:
                raise error
        self.applied.append(target)

    def restore(self, normal=False):
        self.restores += 1


class FakeNotifier:
    def __init__(self):
        self.sync_calls = []
        self.close_calls = 0
        self.notification = 0
        self.epoch = None
        self.prompt = None
        self.last_prompt = None

    def sync(self, epoch, prompt="tent", allow_retry=True, now=None):
        self.sync_calls.append((epoch, allow_retry))
        self.last_prompt = prompt

    def close(self):
        self.close_calls += 1
        self.notification = 0
        self.epoch = None
        self.prompt = None


class Harness:
    def __init__(self, state, *, locked=False, display=None, executor=None):
        self.clock = Ticker()
        self.lock_state = {"locked": locked}
        self.client = FakeClient(state)
        self.display = display or FakeDisplay()
        self.notifier = FakeNotifier()
        self.executor = executor if executor is not None else InlineExecutor()
        self.agent = Agent(
            uid=1000,
            clock=self.clock,
            screen_locked=lambda: self.lock_state["locked"],
            install_signals=False,
            executor=self.executor,
        )
        self.agent.attach(self.client, self.display, self.notifier)

    def tick(self, now=None):
        self.agent.tick(self.clock.now if now is None else now)

    def set_state(self, state):
        self.client.state = state


class AdapterTickTests(unittest.TestCase):
    def test_slow_desktop_calls_do_not_stop_session_heartbeats(self):
        harness = Harness(make_state(pending_notification=7, pending_prompt="tent"))
        started = threading.Event()
        release = threading.Event()
        shown = threading.Event()
        sync = harness.notifier.sync

        def record_prompt(*args):
            sync(*args)
            shown.set()

        harness.notifier.sync = record_prompt

        def query_lock():
            started.set()
            release.wait(5)
            return False

        notifier = DesktopNotifier(harness.notifier, query_lock, clock=harness.clock)
        harness.agent.attach(harness.client, harness.display, notifier)
        try:
            harness.tick()
            self.assertTrue(started.wait(2))
            first = len(harness.client.updates)
            for _ in range(7):
                harness.clock.advance(0.6)
                harness.tick()
            self.assertEqual(len(harness.client.updates), first + 7)
            self.assertTrue(all(update[1] for update in harness.client.updates))
            self.assertEqual(harness.notifier.sync_calls, [])
            harness.set_state(make_state(pending_notification=8, pending_prompt="stand"))
            harness.tick()
            release.set()
            self.assertTrue(shown.wait(2))
            self.assertEqual(harness.notifier.sync_calls, [(8, True)])
            self.assertEqual(harness.notifier.last_prompt, "stand")
        finally:
            release.set()
            harness.agent._cleanup()

    def test_laptop_suspend_resume_does_not_replay_an_old_tent_direction(self):
        from tests.test_linux_display import Harness as DisplayHarness

        desktop = DisplayHarness(transform=2, locked=True)
        desktop.display.apply(Target(mode="tent"))
        laptop = Target(mode="laptop", tablet=False, rotation=0)
        harness = Harness(make_state(target=laptop), display=desktop.display)
        harness.tick(0.0)
        self.assertTrue(harness.agent.ready)
        self.assertEqual(desktop.mutter.transform, 0)
        desktop.mutter.transforms.clear()

        for generation, connected in ((2, False), (3, True)):
            harness.set_state(make_state(
                generation=generation, target=Target(mode="unavailable"),
                session_connected=connected,
            ))
            harness.tick(generation * 0.1)
            self.assertFalse(harness.agent.ready)
            self.assertFalse(harness.client.updates[-1][1])
        harness.set_state(make_state(generation=4, target=laptop))
        harness.tick(0.4)

        self.assertTrue(harness.agent.ready)
        self.assertEqual(desktop.mutter.transform, 0)
        self.assertEqual(desktop.mutter.transforms, [])
        self.assertEqual(desktop.journal.document["original_transform"], 0)

    def test_worker_completions_advance_without_waiting_for_timer(self):
        executor = DeferredExecutor()
        harness = Harness(make_state(), executor=executor)
        callbacks = []

        with mock.patch.object(GLib, "idle_add", side_effect=callbacks.append):
            harness.tick()
            for _ in range(2):  # GetState and the display transaction
                executor.run_next()
                self.assertEqual(len(callbacks), 1)
                self.assertEqual(executor.calls, [])
                self.assertFalse(callbacks.pop(0)())

            # The display was applied, but the target changed before readback.
            self.assertEqual(harness.client.updates, [])
            laptop = Target(mode="laptop", tablet=False, rotation=0)
            harness.set_state(make_state(generation=2, target=laptop))
            for _ in range(10):
                if not executor.calls:
                    break
                executor.run_next()
                self.assertEqual(len(callbacks), 1)
                self.assertFalse(callbacks.pop(0)())

        self.assertEqual(harness.display.applied, [make_state().target, laptop])
        self.assertEqual(harness.client.updates, [(2, True, "", "")])
        self.assertEqual(executor.calls, [])
        self.assertEqual(callbacks, [])

    def test_lease_failure_stops_transactions_and_recovers(self):
        harness = Harness(make_state())
        harness.client.update_error = service_error(
            ErrorCode.INTERNAL, "denied", name="org.freedesktop.DBus.Error.AccessDenied"
        )
        harness.tick(0.0)
        self.assertEqual(len(harness.display.applied), 1)
        self.assertEqual(harness.display.restores, 1)
        self.assertGreaterEqual(harness.notifier.close_calls, 1)
        self.assertTrue(harness.agent.runtime.failure_active)
        calls_after_failure = harness.client.get_calls
        # Inside the backoff window no display work and no service calls happen.
        harness.tick(1.0)
        self.assertEqual(harness.client.get_calls, calls_after_failure)
        self.assertEqual(len(harness.display.applied), 1)
        # Recover: the probe succeeds, the state is re-read and the target reapplied.
        harness.client.update_error = None
        harness.tick(protocol.DISPLAY_RETRY_BASE_SECONDS + 0.1)
        self.assertFalse(harness.agent.runtime.failure_active)
        self.assertEqual(len(harness.display.applied), 2)
        self.assertTrue(harness.agent.ready)
        self.assertEqual(harness.client.updates[-1], (1, True, "", ""))

    def test_lease_recovery_probes_current_generation_before_applying(self):
        harness = Harness(make_state())
        harness.client.update_error = service_error(ErrorCode.ACCESS_DENIED, "session-lease-busy")
        harness.tick(0.0)
        harness.set_state(make_state(generation=2))

        def update(generation, ready, code, detail):
            # The service returns success for stale reports without checking lease ownership.
            if generation == harness.client.state.generation:
                raise harness.client.update_error

        harness.client.session_update = update
        harness.tick(2.0)

        self.assertTrue(harness.agent.runtime.failure_active)
        self.assertEqual(len(harness.display.applied), 1)

    def test_lease_recovery_does_not_apply_after_probe_becomes_stale(self):
        for state in (make_state(generation=2), make_state(instance="instance-b")):
            with self.subTest(state=state):
                harness = Harness(make_state())
                harness.client.update_error = service_error(ErrorCode.ACCESS_DENIED, "session-lease-busy")
                harness.tick(0.0)

                def update(generation, ready, code, detail):
                    if ready:
                        raise harness.client.update_error
                    harness.set_state(state)

                harness.client.session_update = update
                harness.tick(protocol.DISPLAY_RETRY_BASE_SECONDS)
                self.assertTrue(harness.agent.runtime.failure_active)
                self.assertEqual(len(harness.display.applied), 1)

    def test_identity_rejection_immediately_restores_display(self):
        for port, error in (
            ("get_error", service_error(ErrorCode.ACCESS_DENIED, "inactive-session", name=protocol.DBUS_ERROR)),
            ("update_error", service_error(ErrorCode.INTERNAL, "not-session-adapter")),
        ):
            with self.subTest(port=port):
                harness = Harness(make_state())
                harness.tick(0.0)
                self.assertTrue(harness.agent.ready)
                setattr(harness.client, port, error)
                harness.tick(0.6)
                self.assertFalse(harness.agent.ready)
                self.assertEqual(harness.display.restores, 1)

    def test_transient_bus_failure_restores_only_after_grace(self):
        for port in ("get_error", "update_error"):
            for persistent in (False, True):
                with self.subTest(port=port, persistent=persistent):
                    harness = Harness(make_state())
                    harness.tick(0.0)
                    error = service_error(ErrorCode.INTERNAL, "timed out",
                                          name="org.freedesktop.DBus.Error.NoReply")
                    setattr(harness.client, port, error)
                    harness.tick(0.6)
                    if not persistent:
                        setattr(harness.client, port, None)
                    for moment in (1.2, 1.9, 2.7, 3.5):
                        harness.tick(moment)
                    self.assertTrue(harness.agent.ready)
                    self.assertEqual(harness.display.restores, 0)
                    harness.tick(4.2)
                    self.assertEqual(harness.display.restores, int(persistent))
                    self.assertEqual(harness.agent.ready, not persistent)

    def test_persistent_lease_rejection_does_not_overflow_or_prevent_recovery(self):
        harness = Harness(make_state())
        harness.client.update_error = service_error(ErrorCode.ACCESS_DENIED, "inactive")
        # A blocked session can exceed the float exponent limit with uncapped doubling.
        for attempt in range(1025):
            harness.tick(attempt * protocol.DISPLAY_RETRY_MAX_SECONDS)
        self.assertEqual(len(harness.display.applied), 1)
        harness.client.update_error = None
        harness.tick(1025 * protocol.DISPLAY_RETRY_MAX_SECONDS)
        self.assertTrue(harness.agent.ready)

    def test_tick_guard_keeps_the_glib_source_alive(self):
        harness = Harness(make_state())
        runtime = harness.agent.runtime
        original_tick = runtime.tick
        runtime.tick = mock.Mock(side_effect=RuntimeError("boom"))
        with self.assertLogs("panasonic_posture.linux.session.agent", level="ERROR"):
            self.assertIs(harness.agent._tick(), GLib.SOURCE_CONTINUE)
        # The next tick works again.
        runtime.tick = original_tick
        self.assertIs(harness.agent._tick(), GLib.SOURCE_CONTINUE)
        self.assertEqual(len(harness.display.applied), 1)

    def test_only_our_own_display_error_allows_retry(self):
        for generation, code, retry in (
            (1, ErrorCode.DISPLAY_TRANSFORM, True),
            (2, ErrorCode.DISPLAY_TRANSFORM, True),
            (1, ErrorCode.RELAY_EXITED, False),
        ):
            with self.subTest(generation=generation, code=code):
                display = FakeDisplay(errors=[DisplayError(ErrorCode.DISPLAY_TRANSFORM, "readback-mismatch")])
                harness = Harness(make_state(), display=display)
                harness.tick(0.0)
                self.assertEqual(harness.client.updates[-1], (
                    1, False, ErrorCode.DISPLAY_TRANSFORM, "readback-mismatch",
                ))
                harness.tick(0.5)
                self.assertEqual(len(display.attempts), 1)
                harness.set_state(make_state(generation=generation, error_code=code))
                harness.tick(protocol.DISPLAY_RETRY_BASE_SECONDS + 0.1)
                self.assertEqual(len(display.applied), int(retry))
                self.assertEqual(harness.agent.ready, retry)

    def test_daemon_error_restores_display_and_waits_for_recovery(self):
        harness = Harness(make_state())
        harness.tick(0.0)
        self.assertTrue(harness.agent.ready)
        harness.display.restore = mock.Mock(side_effect=[
            DisplayError(ErrorCode.DISPLAY_UNAVAILABLE, "compositor busy"), None,
        ])
        harness.set_state(make_state(generation=2, error_code=ErrorCode.RELAY_EXITED))
        harness.tick(0.6)
        self.assertFalse(harness.agent.ready)
        harness.tick(1.2)
        harness.display.restore.assert_called_once()
        harness.tick(0.6 + protocol.DISPLAY_RETRY_BASE_SECONDS)
        self.assertEqual(harness.display.restore.call_count, 2)
        self.assertEqual(len(harness.display.attempts), 1)
        harness.set_state(make_state(generation=2))
        harness.tick(1 + protocol.DISPLAY_RETRY_BASE_SECONDS)
        self.assertEqual(len(harness.display.applied), 2)
        self.assertTrue(harness.agent.ready)

    def test_locked_screen_closes_prompt_and_does_not_show(self):
        harness = Harness(make_state(pending_notification=7), locked=True)
        harness.tick(0.0)
        self.assertTrue(harness.agent.locked)
        self.assertEqual(harness.notifier.sync_calls, [])
        self.assertGreaterEqual(harness.notifier.close_calls, 1)


class AgentLifecycleTests(unittest.TestCase):
    def build_agent(self, events, own_name, system_bus=None):
        harness = Harness(make_state())
        harness.client.events = events

        def build(agent):
            events.append("build")
            agent.attach(harness.client, harness.display, harness.notifier)

        loop = FakeLoop(events)
        agent = Agent(
            system_bus=system_bus if system_bus is not None else FakeSystemBus(),
            session_bus=object(),
            uid=1000,
            own_name=own_name,
            unown_name=lambda token: events.append("unown"),
            loop_factory=lambda: loop,
            timeout_add=lambda _ms, _callback: events.append("timer"),
            install_signals=False,
            screen_locked=lambda: False,
            executor=InlineExecutor(),
            build=build,
        )
        return agent, harness

    def test_bus_name_is_acquired_before_display_and_first_tick(self):
        events = []
        names = []

        def own_name(bus, name, flags, acquired, lost):
            events.append("own")
            names.append(name)
            acquired(bus, name)
            return 7

        agent, harness = self.build_agent(events, own_name)
        code = agent.serve()
        self.assertEqual(code, 0)
        self.assertLess(events.index("own"), events.index("build"))
        self.assertLess(events.index("build"), events.index("timer"))
        self.assertLess(events.index("timer"), events.index("get_state"))
        self.assertLess(events.index("get_state"), events.index("run"))
        self.assertEqual(len(harness.display.applied), 1)
        self.assertIn("unown", events)
        self.assertEqual(names, [protocol.session_name(1000)])

    def test_only_a_verified_same_user_duplicate_exits_cleanly(self):
        denied = GLib.Error.new_literal(
            domain=Gio.dbus_error_quark(),
            code=Gio.DBusError.NAME_HAS_NO_OWNER,
            message="GDBus.Error:org.freedesktop.DBus.Error.NameHasNoOwner: no owner",
        )

        def own_name(bus, name, flags, acquired, lost):
            lost(bus, name)
            return 7

        for reason, bus, exit_code in (
            ("same user", FakeSystemBus(owner=":1.42", owner_uid=1000), 0),
            ("other user", FakeSystemBus(owner=":1.99", owner_uid=2000), 1),
            ("no owner", FakeSystemBus(error=denied), 1),
            ("unknown user", FakeSystemBus(owner=":1.42", uid_error=denied), 1),
        ):
            with self.subTest(reason=reason):
                events = []
                agent, harness = self.build_agent(events, own_name, system_bus=bus)
                self.assertEqual(agent.serve(), exit_code)
                self.assertNotIn("build", events)
                self.assertNotIn("run", events)
                self.assertIn("unown", events)
                self.assertEqual(harness.display.applied, [])

    def test_losing_the_name_after_acquiring_exits_with_failure(self):
        events = []

        def own_name(bus, name, flags, acquired, lost):
            events.append("own")
            acquired(bus, name)
            lost(bus, name)
            return 7

        agent, _harness = self.build_agent(events, own_name)
        self.assertEqual(agent.serve(), 1)
        self.assertIn("quit", events)
        self.assertNotIn("run", events)


class NotificationActionTests(unittest.TestCase):
    def test_only_current_default_actions_confirm_and_close(self):
        for prompt, notification, action, epoch, expected in (
            ("tent", 42, "default", 7, "tent"),
            ("stand", 42, "default", 7, "stand"),
            ("tent", 41, "default", 7, None),
            ("tent", 42, "default", None, None),
            ("stand", 42, "stand", 7, None),
            ("tent", 42, "open-settings", 7, None),
        ):
            with self.subTest(prompt=prompt, notification=notification, action=action, epoch=epoch):
                harness = Harness(make_state())
                harness.notifier.notification = 42
                harness.notifier.prompt = prompt
                harness.notifier.epoch = epoch
                harness.agent._on_action(
                    None, None, None, None, None, GLib.Variant("(us)", (notification, action))
                )
                client = harness.client
                self.assertEqual(client.confirmations, [7] if expected == "tent" else [])
                self.assertEqual(client.stand_confirmations, [7] if expected == "stand" else [])
                self.assertEqual(harness.notifier.close_calls, int(expected is not None))


class SystemClientTests(unittest.TestCase):
    def test_identical_replies_share_decoding_but_not_mutable_state(self):
        bus = mock.Mock()
        client = SystemClient(bus)
        state = make_state()
        bus.call_sync.return_value = GLib.Variant("(s)", (dumps_state(state),))
        with mock.patch.object(state_codec, "parse_state_snapshot",
                               wraps=state_codec.parse_state_snapshot) as decode:
            client.get_state().session_connected = False
            self.assertTrue(client.get_state().session_connected)
            self.assertEqual(bus.call_sync.call_count, 2)
            self.assertEqual(decode.call_count, 1)
            state.touch_wake = 3
            bus.call_sync.return_value = GLib.Variant("(s)", (dumps_state(state),))
            self.assertEqual(client.get_state().touch_wake, 3)
            bus.call_sync.return_value = GLib.Variant("(s)", ("{}",))
            with self.assertRaises(ServiceError):
                client.get_state()
            self.assertEqual(decode.call_count, 3)

    def test_old_state_version_is_rejected(self):
        bus = mock.Mock()
        bus.call_sync.return_value = GLib.Variant("(s)", ('{"version":1}',))
        client = SystemClient(bus)
        with self.assertRaises(ServiceError) as caught:
            client.get_state()
        self.assertEqual(caught.exception.code, ErrorCode.INTERNAL)

    def test_dbus_error_is_split_into_stable_code(self):
        error = GLib.Error.new_literal(
            domain=Gio.dbus_error_quark(),
            code=Gio.DBusError.SERVICE_UNKNOWN,
            message=(
                "GDBus.Error:work.mmoe.panasonic.Posture.Error: "
                "display-transform-not-applied: readback-mismatch"
            ),
        )
        bus = mock.Mock()
        bus.call_sync.side_effect = error
        client = SystemClient(bus)
        with self.assertRaises(ServiceError) as caught:
            client.get_state()
        self.assertEqual(caught.exception.code, ErrorCode.DISPLAY_TRANSFORM)
        self.assertEqual(caught.exception.detail, "readback-mismatch")
        self.assertEqual(caught.exception.name, protocol.DBUS_ERROR)

    def test_access_denied_keeps_the_dbus_error_name(self):
        error = GLib.Error.new_literal(
            domain=Gio.dbus_error_quark(),
            code=Gio.DBusError.ACCESS_DENIED,
            message="GDBus.Error:org.freedesktop.DBus.Error.AccessDenied: not allowed",
        )
        bus = mock.Mock()
        bus.call_sync.side_effect = error
        client = SystemClient(bus)
        with self.assertRaises(ServiceError) as caught:
            client.session_update(1, True, "", "")
        self.assertEqual(caught.exception.name, "org.freedesktop.DBus.Error.AccessDenied")
        self.assertEqual(caught.exception.kind, FailureKind.REJECTED)
        self.assertEqual(caught.exception.code, ErrorCode.INTERNAL)


class SlowDisplayLeaseTests(unittest.TestCase):
    def make_runtime(self, *, lease_executor=None):
        self.client = FakeClient(make_state())
        self.display = FakeDisplay()
        self.executor = DeferredExecutor()
        runtime = SessionRuntime(
            self.client, self.display, None,
            executor=self.executor,
            lease_executor=lease_executor or InlineExecutor(),
        )
        runtime.tick(0.0)
        self.executor.run_next()
        runtime.tick(0.1)
        return runtime

    def finish_tasks(self, runtime, now):
        for _ in range(12):
            if not self.executor.calls:
                return
            self.executor.run_next()
            runtime.drain_completed_tasks(now)
        self.fail("session work did not settle")

    def test_heartbeat_uses_current_target_and_stale_display_is_not_acknowledged(self):
        for change in ({"generation": 2}, {"instance": "instance-b"}):
            with self.subTest(change=change):
                runtime = self.make_runtime()
                self.client.state = make_state(
                    target=Target(mode="stand", tablet=True, rotation=0), **change
                )
                runtime.tick(0.7)
                self.assertEqual(self.client.updates[-1][0], self.client.state.generation)
                self.assertFalse(self.client.updates[-1][1])
                self.finish_tasks(runtime, 0.8)
                self.assertEqual(self.display.applied[-1].mode, "stand")
                self.assertEqual(runtime.instance, self.client.state.instance)
                self.assertEqual(runtime.generation, self.client.state.generation)
                self.assertEqual(sum(update[1] for update in self.client.updates), 1)

    def test_display_completion_waits_for_inflight_heartbeat_before_ready(self):
        leases = DeferredExecutor()
        runtime = self.make_runtime(lease_executor=leases)
        runtime.tick(0.7)
        self.assertEqual(len(leases.calls), 1)
        self.executor.run_next()
        runtime.tick(0.8)
        self.assertFalse(runtime.ready)
        self.assertEqual(self.executor.calls, [])
        leases.run_next()
        runtime.drain_completed_tasks(0.9)
        self.finish_tasks(runtime, 1.0)
        self.assertEqual(self.client.updates, [(1, False, "", ""), (1, True, "", "")])

    def test_continuous_heartbeat_failure_stops_slow_transaction(self):
        runtime = self.make_runtime()
        self.client.get_error = service_error(ErrorCode.INTERNAL, "transport timeout")
        for now in (0.7, 1.3, 1.9, 2.5, 3.1, 3.8):
            runtime.tick(now)
        self.assertTrue(runtime.failure_active)
        self.finish_tasks(runtime, 3.9)
        self.assertEqual(self.display.restores, 1)
        self.assertFalse(runtime.ready)


class HardwareHandoffTests(unittest.TestCase):
    def waiting(self):
        state = make_state(target=Target(mode="unavailable"))
        state.hardware = False
        state.posture_pending = True
        return state

    def test_native_reset_is_corrected_during_wait_before_ready(self):
        from tests.test_linux_display import Harness as DisplayHarness

        desktop = DisplayHarness(transform=2, locked=False)
        h = Harness(self.waiting(), display=desktop.display)
        h.tick(0.0)
        desktop.mutter.transform = 0
        h.tick(0.2)
        self.assertEqual(desktop.mutter.transform, 2)
        self.assertTrue(desktop.settings.value)
        self.assertTrue(all(not update[1] for update in h.client.updates))
        h.set_state(make_state(generation=2))
        h.tick(0.3)
        self.assertTrue(h.client.updates[-1][1])
        self.assertEqual(desktop.mutter.transforms, [2])

    def test_wait_rechecks_direction_without_extending_deadline(self):
        h = Harness(self.waiting())
        h.display.hold_orientation = mock.Mock()
        h.tick(0.0)
        h.tick(0.05)  # Completion must not spin an unbounded hold/read loop.
        h.display.hold_orientation.assert_called_once()
        h.tick(0.2)
        self.assertEqual(h.display.hold_orientation.call_count, 2)
        h.tick(1.9)
        self.assertEqual(h.display.hold_orientation.call_count, 3)
        self.assertTrue(all(not update[1] for update in h.client.updates))
        h.tick(2.01)
        h.tick(2.2)
        self.assertEqual(h.display.hold_orientation.call_count, 3)
        self.assertEqual([t.mode for t in h.display.applied], ["unavailable"])

    def test_lost_sensor_or_hardware_cancels_wait_in_same_generation(self):
        for field, value in (("posture_pending", False), ("sensor_error", "lost"),
                             ("hardware", None), ("session_connected", False)):
            with self.subTest(field=field):
                h = Harness(self.waiting())
                h.display.hold_orientation = mock.Mock()
                h.tick(0.0)
                setattr(h.client.state, field, value)
                h.tick(0.1)
                self.assertEqual([t.mode for t in h.display.applied], ["unavailable"])

    def test_failed_hold_restores_instead_of_reporting_ready(self):
        h = Harness(self.waiting())
        h.display.hold_orientation = mock.Mock(side_effect=DisplayError(
            ErrorCode.DISPLAY_LOCK, "lock failed"))
        h.tick(0.0)
        self.assertFalse(h.client.updates[-1][1])
        h.tick(1.0)
        self.assertGreater(h.display.restores, 0)

    def test_shutdown_and_rejected_lease_restore_during_hold(self):
        for reject in (False, True):
            with self.subTest(reject=reject):
                h = Harness(self.waiting())
                h.display.hold_orientation = mock.Mock()
                h.tick(0.0)
                if reject:
                    h.client.update_error = service_error(ErrorCode.ACCESS_DENIED, "inactive")
                    h.tick(0.7)
                    self.assertTrue(h.agent.runtime.failure_active)
                else:
                    h.agent.runtime.close()
                self.assertGreater(h.display.restores, 0)
                self.assertFalse(h.agent.ready)


if __name__ == "__main__":
    unittest.main()
