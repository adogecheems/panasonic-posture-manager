"""Tests for posture-prompt notifications (fake notification bus)."""

import unittest
from unittest.mock import Mock, patch

from tests._test_support import require_linux

require_linux()

from gi.repository import Gio, GLib

from panasonic_posture.linux.session.notify import DesktopNotifier, RETRY_DELAYS, Notifier


class FakeReply:
    def __init__(self, value):
        self._value = value

    def unpack(self):
        return self._value


class FakeNotificationBus:
    def __init__(self, capabilities=("actions", "body")):
        self.calls = []
        self.capabilities = list(capabilities)
        self.fail = {}
        self.next_id = 100

    def call_sync(self, dest, path, iface, method, params, reply_type, flags, timeout, cancellable):
        self.calls.append((method, params))
        failures = self.fail.get(method, 0)
        if failures:
            self.fail[method] = failures - 1
            raise GLib.Error.new_literal(
                domain=Gio.dbus_error_quark(),
                code=Gio.DBusError.SERVICE_UNKNOWN,
                message="GDBus.Error:org.freedesktop.Notifications.Error: unavailable",
            )
        if method == "GetCapabilities":
            return FakeReply((self.capabilities,))
        if method == "Notify":
            self.next_id += 1
            return FakeReply((self.next_id,))
        if method == "CloseNotification":
            return FakeReply(())
        raise AssertionError(method)

    def methods(self):
        return [method for method, _params in self.calls]


class Ticker:
    """Deterministic monotonic clock."""

    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class DesktopNotifierTests(unittest.TestCase):
    def setUp(self):
        self.clock = Ticker()
        self.bus = FakeNotificationBus()
        self.query = Mock(return_value=False)
        self.queue = []
        with patch("panasonic_posture.linux.session.notify.thread_executor") as worker:
            worker.return_value.submit.side_effect = self.queue.append
            self.desktop = DesktopNotifier(
                Notifier(self.bus, lambda text: text, clock=self.clock),
                self.query, clock=self.clock,
            )

    def sync(self, epoch, prompt="tent"):
        self.desktop.sync(epoch, prompt)
        while self.queue:
            self.queue.pop(0)()

    def test_idle_never_queues_work_and_active_prompts_recheck_the_lock(self):
        for tick in range(600):
            self.clock.now = tick / 10
            self.desktop.sync(None)
            self.assertFalse(self.queue)
        self.query.assert_not_called()

        self.sync(7)
        self.sync(7)
        self.query.assert_called_once_with()
        self.assertEqual(self.desktop.epoch, 7)
        self.query.return_value = True
        self.clock.advance(1)
        self.sync(7)
        self.assertIsNone(self.desktop.epoch)
        self.clock.advance(1)
        self.sync(None)
        self.assertEqual(self.query.call_count, 2)
        self.desktop.sync(None)
        self.assertFalse(self.queue)

    def test_quick_interruption_preserves_resume_delay_but_close_resets_it(self):
        self.sync(7)
        self.desktop.sync(None)
        self.sync(7)
        self.assertIsNone(self.desktop.epoch)
        self.assertEqual(self.query.call_count, 2)
        self.clock.advance(1)
        self.sync(7)
        self.assertEqual(self.desktop.epoch, 7)
        self.sync(None)
        self.desktop.close()
        self.sync(7)
        self.assertEqual(self.bus.methods().count("Notify"), 3)

    def test_interruption_keeps_failed_delivery_backoff(self):
        self.bus.fail["Notify"] = 1
        self.sync(7)
        self.sync(None)
        self.sync(7)
        self.assertEqual(self.bus.methods().count("Notify"), 1)
        self.clock.advance(RETRY_DELAYS[0])
        self.sync(7)
        self.assertEqual(self.desktop.epoch, 7)

    def test_interruption_during_lock_query_discards_stale_unlocked_reply(self):
        def query():
            if self.query.call_count == 1:
                self.desktop.sync(None)
                self.desktop.sync(7)
                return False
            return True

        self.query.side_effect = query
        self.sync(7)
        self.assertFalse(self.bus.calls)
        self.assertTrue(self.desktop.locked)
        self.query.side_effect = None
        self.sync(8, "stand")
        self.assertEqual(self.desktop.epoch, 8)


class NotifierTests(unittest.TestCase):
    def setUp(self):
        self.bus = FakeNotificationBus()
        self.clock = Ticker()
        self.notifier = Notifier(
            self.bus, lambda text: text, clock=self.clock, timeout_ms=10
        )

    def test_dismissal_suppresses_same_prompt_after_posture_interruption(self):
        self.notifier.sync(7)
        self.notifier.notification_closed(self.notifier.notification, 2)
        self.notifier.sync(None)
        self.notifier.sync(7)
        self.clock.advance(2)
        self.notifier.sync(7)
        self.assertEqual(self.bus.methods().count('Notify'), 1)
        self.notifier.sync(8)
        self.assertEqual(self.bus.methods().count('Notify'), 2)

    def test_stale_close_does_not_dismiss_replacement(self):
        self.notifier.sync(7)
        old = self.notifier.notification
        self.notifier.sync(7, prompt="stand")
        self.assertIn("CloseNotification", self.bus.methods())
        self.assertEqual(self.notifier.prompt, "stand")
        current = self.notifier.notification
        self.notifier.notification_closed(old, 2)
        self.assertNotEqual(old, current)
        self.assertEqual(self.notifier.notification, current)

    def test_expiry_and_programmatic_close_allow_posture_reappearance(self):
        for reason in (1, 3):
            with self.subTest(reason=reason):
                self.notifier.close()
                self.notifier.sync(7)
                identifier = self.notifier.notification
                self.notifier.notification_closed(identifier, reason)
                self.notifier.sync(None)
                before = self.bus.methods().count('Notify')
                self.notifier.sync(7)
                self.clock.advance(2)
                self.notifier.sync(7)
                self.assertEqual(self.bus.methods().count('Notify'), before + 1)

    def test_interrupted_prompt_requires_continuous_confirmability(self):
        self.notifier.sync(7, now=0)
        for now in (0.1, 0.5, 1.0, 1.5):
            self.notifier.sync(None, now=now)
            self.notifier.sync(7, now=now + 0.1)
        self.assertEqual(self.bus.methods().count("Notify"), 1)
        self.notifier.sync(7, now=2.6)
        self.assertEqual(self.notifier.epoch, 7)
        self.notifier.sync(7, now=10)
        self.assertEqual(self.bus.methods().count("Notify"), 2)

    def test_resumed_notification_failure_keeps_retry_backoff(self):
        self.notifier.sync(7, now=0)
        self.notifier.sync(None, now=0.1)
        self.notifier.sync(7, now=0.2)
        self.bus.fail["Notify"] = 1
        self.notifier.sync(7, now=1.3)
        self.assertEqual(self.bus.methods().count("Notify"), 2)
        self.assertIsNone(self.notifier.epoch)
        self.notifier.sync(None, now=1.4)
        self.notifier.sync(7, now=1.5)
        self.assertEqual(self.bus.methods().count("Notify"), 2)
        self.notifier.sync(7, now=2.4)
        self.assertEqual(self.bus.methods().count("Notify"), 3)
        self.assertEqual(self.notifier.epoch, 7)

    def test_notifications_offer_only_a_default_click_action(self):
        for prompt in ("tent", "stand"):
            with self.subTest(prompt=prompt):
                bus = FakeNotificationBus()
                notifier = Notifier(bus, lambda text: text)
                notifier.sync(7, prompt=prompt)
                method, parameters = bus.calls[-1]
                self.assertEqual(method, "Notify")
                _, _, icon, title, _, actions, hints, timeout = parameters.unpack()
                self.assertIn(prompt, title)
                self.assertEqual(icon, "work.mmoe.panasonic.PostureManager")
                self.assertEqual(actions, ["default", ""])
                self.assertIn("desktop-entry", hints)
                self.assertEqual(hints["urgency"], 2)
                self.assertEqual(parameters.get_child_value(6).lookup_value("urgency", None).get_type_string(), "y")
                self.assertEqual(timeout, 0)

    def test_capabilities_without_actions_direct_users_to_the_app(self):
        self.bus.capabilities = ["body"]
        self.notifier.sync(3, now=self.clock())
        _method, parameters = self.bus.calls[-1]
        self.assertEqual(parameters.unpack()[5], [])
        self.assertEqual(parameters.unpack()[4], "Open the app and confirm on the Current posture page.")
        self.assertEqual(parameters.unpack()[7], 0)
        self.assertEqual(parameters.unpack()[6]["urgency"], 2)

    def test_retries_are_bounded_and_epoch_abandoned(self):
        self.bus.fail["Notify"] = 100
        times = [0.0]
        self.notifier.sync(7, now=times[-1])
        for delay in RETRY_DELAYS:
            times.append(times[-1] + delay)
            self.notifier.sync(7, now=times[-1])
        # Initial attempt + three retries.
        self.assertEqual(self.bus.methods().count("Notify"), 1 + len(RETRY_DELAYS))
        self.bus.fail.clear()
        self.notifier.sync(None, now=times[-1])
        self.clock.advance(100)
        self.notifier.sync(7, now=self.clock())
        self.assertEqual(self.bus.methods().count("Notify"), 1 + len(RETRY_DELAYS))
        self.notifier.sync(8, now=self.clock())
        self.assertEqual(self.notifier.epoch, 8)
