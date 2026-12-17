"""Tests for posture-prompt notifications (fake notification bus)."""

import math
import unittest

from tests._test_support import require_linux

require_linux()

from gi.repository import Gio, GLib

from panasonic_posture.controller import Controller
from panasonic_posture.model import SensorReading
from panasonic_posture.linux.session.notify import RETRY_DELAYS, Notifier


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


class NotifierTests(unittest.TestCase):
    def setUp(self):
        self.bus = FakeNotificationBus()
        self.clock = Ticker()
        self.notifier = Notifier(
            self.bus, lambda text: text, clock=self.clock, timeout_ms=10
        )
        self.notifications = []

    # -- successes --------------------------------------------------------

    def test_successful_notify_records_shown_epoch_only_after_call(self):
        self.assertIsNone(self.notifier.shown_epoch)
        self.notifier.sync(7, now=self.clock())
        self.assertEqual(self.notifier.shown_epoch, 7)
        self.assertEqual(self.notifier.epoch, 7)
        self.assertEqual(self.notifier.notification, 101)
        self.assertIn("Notify", self.bus.methods())
        self.assertEqual(self.bus.methods()[-1], "Notify")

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
        self.notifier.sync(8)
        current = self.notifier.notification
        self.notifier.notification_closed(old, 2)
        self.assertEqual(self.notifier.notification, current)
        self.notifier.sync(None)
        self.notifier.sync(8)
        self.clock.advance(2)
        self.notifier.sync(8)
        self.assertEqual(self.bus.methods().count('Notify'), 3)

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

    def test_shown_epoch_is_not_notified_twice(self):
        self.notifier.sync(7, now=self.clock())
        self.clock.advance(10)
        self.notifier.sync(7, now=self.clock())
        self.assertEqual(self.bus.methods().count("Notify"), 1)

    def test_crossing_vertical_restores_interrupted_tent_notification(self):
        controller = Controller()

        def sample(pitch):
            self.clock.advance(0.1)
            angle = math.radians(pitch)
            now = self.clock()
            reading = SensorReading(
                vector=(0.0, -9.8 * math.sin(angle), -9.8 * math.cos(angle)),
                stamp=now,
                source="iio",
            )
            controller.update(now, reading, hardware=False)
            self.notifier.sync(controller.pending_notification, now=now)

        def settle(pitch):
            for _ in range(25):
                sample(pitch)

        settle(0)
        settle(80)
        epoch = controller.pending_notification
        self.assertIsNotNone(epoch)
        self.assertEqual(self.notifier.epoch, epoch)

        for count, pitch in enumerate((100, 80), start=2):
            sample(90)
            self.assertIsNone(controller.pending_notification)
            self.assertFalse(controller.confirm_tent(epoch))
            self.assertEqual(self.notifier.notification, 0)
            self.assertIsNone(self.notifier.epoch)
            settle(pitch)
            self.assertEqual(controller.pending_notification, epoch)
            self.assertEqual(self.bus.methods().count("Notify"), count)
            self.assertEqual(self.notifier.epoch, epoch)

        settle(0)
        settle(100)
        self.assertNotEqual(controller.pending_notification, epoch)
        self.assertEqual(self.notifier.epoch, controller.pending_notification)
        self.assertEqual(self.bus.methods().count("Notify"), 4)

    def test_interrupted_prompt_requires_continuous_confirmability(self):
        for prompt in ("tent", "stand"):
            with self.subTest(prompt=prompt):
                self.setUp()
                self.notifier.sync(7, prompt=prompt, now=0)
                for now in (0.1, 0.5, 1.0, 1.5):
                    self.notifier.sync(None, now=now)
                    self.notifier.sync(7, prompt=prompt, now=now + 0.1)
                    self.assertEqual(self.notifier.notification, 0)
                    self.assertIsNone(self.notifier.epoch)
                self.assertEqual(self.bus.methods().count("Notify"), 1)
                self.notifier.sync(7, prompt=prompt, now=2.6)
                self.assertEqual(self.bus.methods().count("Notify"), 2)
                self.assertEqual(self.notifier.epoch, 7)
                self.notifier.sync(7, prompt=prompt, now=10)
                self.assertEqual(self.bus.methods().count("Notify"), 2)

    def test_new_prompt_does_not_inherit_interruption_delay(self):
        self.notifier.sync(7, now=0)
        self.notifier.sync(None, now=0.1)
        self.notifier.sync(8, now=0.2)
        self.assertEqual(self.notifier.epoch, 8)

    def test_close_resets_interruption_delay(self):
        self.notifier.sync(7, now=0)
        self.notifier.sync(None, now=0.1)
        self.notifier.close()
        self.notifier.sync(7, now=0.2)
        self.assertEqual(self.notifier.epoch, 7)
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

    def test_cached_samples_do_not_publish_a_premature_tent_notification(self):
        controller = Controller()

        def update(now, pitch, stamp):
            angle = math.radians(pitch)
            controller.update(now, SensorReading(
                vector=(0.0, -9.8 * math.sin(angle), -9.8 * math.cos(angle)),
                stamp=stamp, source="iio",
            ), hardware=False)
            self.notifier.sync(controller.pending_notification, now=now)

        for tick in range(21):
            update(tick * 0.1, 0, tick * 0.1)
        update(2.1, 80, 2.1)
        update(2.2, 80, 2.2)
        for tick in range(23, 41):
            update(tick * 0.1, 80, 2.2)
        self.assertNotIn("Notify", self.bus.methods())
        # The next real observation still shows movement, not a stable tent.
        update(4.1, 100, 4.1)
        self.assertNotIn("Notify", self.bus.methods())
        for tick in range(42, 66):
            update(tick * 0.1, 100, tick * 0.1)
        self.assertEqual(self.bus.methods().count("Notify"), 1)
        self.assertEqual(self.notifier.epoch, controller.pending_notification)

    def test_notification_payload_carries_tent_action(self):
        self.notifier.sync(7, now=self.clock())
        method, parameters = self.bus.calls[-1]
        self.assertEqual(method, "Notify")
        (app_name, replaces, icon, summary, body, actions, hints, timeout) = parameters.unpack()
        self.assertEqual(replaces, 0)
        self.assertEqual(icon, "work.mmoe.panasonic.PostureManager")
        self.assertEqual(actions, ["default", "Enable tent mode", "tent", "Enable tent mode"])
        self.assertIn("desktop-entry", hints)
        self.assertEqual(hints["urgency"], 2)
        urgency = parameters.get_child_value(6).lookup_value("urgency", None)
        self.assertEqual(urgency.get_type_string(), "y")
        self.assertEqual(timeout, 0)
        self.assertTrue(app_name)
        self.assertEqual(summary, "Tent mode is available")
        self.assertEqual(body, "Tap to enable tent mode")

    def test_capabilities_without_actions_skip_the_button(self):
        self.bus.capabilities = ["body"]
        self.notifier.sync(3, now=self.clock())
        _method, parameters = self.bus.calls[-1]
        self.assertEqual(parameters.unpack()[5], [])
        self.assertEqual(parameters.unpack()[4], "Confirm on the app’s home page.")
        self.assertEqual(parameters.unpack()[7], 0)
        self.assertEqual(parameters.unpack()[6]["urgency"], 2)

    def test_notification_payload_carries_stand_action(self):
        self.notifier.sync(7, prompt="stand", now=self.clock())
        method, parameters = self.bus.calls[-1]
        self.assertEqual(method, "Notify")
        (_app_name, _replaces, _icon, summary, body, actions, hints, timeout) = (
            parameters.unpack()
        )
        self.assertEqual(self.notifier.prompt, "stand")
        self.assertEqual(summary, "Stand mode is available")
        self.assertEqual(body, "Tap to enable stand mode")
        self.assertEqual(actions, ["default", "Enable stand mode", "stand", "Enable stand mode"])
        self.assertEqual(hints["urgency"], 2)
        self.assertEqual(timeout, 0)

    def test_prompt_kind_change_replaces_notification_at_same_epoch(self):
        self.notifier.sync(7, prompt="tent", now=self.clock())
        self.notifier.sync(7, prompt="stand", now=self.clock())
        self.assertIn("CloseNotification", self.bus.methods())
        self.assertEqual(self.notifier.prompt, "stand")
        self.assertEqual(self.bus.methods().count("Notify"), 2)

    def test_new_epoch_replaces_old_notification(self):
        self.notifier.sync(7, now=self.clock())
        self.notifier.sync(8, now=self.clock())
        self.assertIn("CloseNotification", self.bus.methods())
        self.assertEqual(self.notifier.shown_epoch, 8)
        self.assertEqual(self.notifier.notification, 102)

    # -- failures and retries --------------------------------------------

    def test_failed_notification_is_not_recorded_and_retries_with_backoff(self):
        self.bus.fail["Notify"] = 10
        self.notifier.sync(7, now=self.clock())
        self.assertIsNone(self.notifier.shown_epoch)
        self.assertEqual(self.notifier.epoch, None)
        self.assertEqual(self.notifier.notification, 0)
        attempts = self.bus.methods().count("Notify")
        self.assertEqual(attempts, 1)

        # Before the backoff expires nothing happens.
        self.clock.advance(RETRY_DELAYS[0] / 2)
        self.notifier.sync(7, now=self.clock())
        self.assertEqual(self.bus.methods().count("Notify"), 1)

        # After 1 s the second attempt is made; then 2 s, then 4 s.
        self.clock.advance(RETRY_DELAYS[0])
        self.notifier.sync(7, now=self.clock())
        self.assertEqual(self.bus.methods().count("Notify"), 2)
        self.clock.advance(RETRY_DELAYS[1])
        self.notifier.sync(7, now=self.clock())
        self.assertEqual(self.bus.methods().count("Notify"), 3)

    def test_retry_that_succeeds_records_shown_epoch(self):
        self.bus.fail["Notify"] = 1
        self.notifier.sync(7, now=self.clock())
        self.assertIsNone(self.notifier.shown_epoch)
        self.notifier.sync(None, now=self.clock())
        self.notifier.sync(7, now=self.clock())
        self.assertEqual(self.bus.methods().count("Notify"), 1)
        self.clock.advance(RETRY_DELAYS[0])
        self.notifier.sync(7, now=self.clock())
        self.assertEqual(self.notifier.shown_epoch, 7)

    def test_retries_are_bounded_and_epoch_abandoned(self):
        self.bus.fail["Notify"] = 100
        times = [0.0]
        self.notifier.sync(7, now=times[-1])
        for delay in RETRY_DELAYS:
            times.append(times[-1] + delay)
            self.notifier.sync(7, now=times[-1])
        # Initial attempt + three retries.
        self.assertEqual(self.bus.methods().count("Notify"), 1 + len(RETRY_DELAYS))
        self.notifier.sync(None, now=times[-1])
        self.clock.advance(100)
        self.notifier.sync(7, now=self.clock())
        self.assertEqual(self.bus.methods().count("Notify"), 1 + len(RETRY_DELAYS))

    def test_allow_retry_false_suppresses_retries(self):
        self.bus.fail["Notify"] = 1
        self.notifier.sync(7, now=self.clock(), allow_retry=False)
        self.clock.advance(10)
        self.notifier.sync(7, now=self.clock(), allow_retry=False)
        self.assertEqual(self.bus.methods().count("Notify"), 1)

    def test_new_epoch_resets_backoff(self):
        self.bus.fail["Notify"] = 1
        self.notifier.sync(7, now=self.clock())
        self.notifier.sync(8, now=self.clock())
        self.assertIn("Notify", self.bus.methods())
        self.assertEqual(self.bus.methods()[-1], "Notify")
        self.assertEqual(self.notifier.shown_epoch, 8)

    # -- close ------------------------------------------------------------

    def test_close_clears_epochs_and_allows_reprompt(self):
        self.notifier.sync(7, now=self.clock())
        self.notifier.close()
        self.assertEqual(self.notifier.notification, 0)
        self.assertIsNone(self.notifier.epoch)
        self.assertIsNone(self.notifier.shown_epoch)
        self.assertIn("CloseNotification", self.bus.methods())
        self.clock.advance(1)
        self.notifier.sync(7, now=self.clock())
        self.assertEqual(self.notifier.shown_epoch, 7)
        self.assertEqual(self.bus.methods().count("Notify"), 2)

    def test_sync_none_closes_and_rearms_interrupted_prompt(self):
        self.notifier.sync(7, now=self.clock())
        self.notifier.sync(None, now=self.clock())
        self.assertIsNone(self.notifier.shown_epoch)
        self.assertEqual(self.notifier.notification, 0)
        self.assertIn("CloseNotification", self.bus.methods())

    def test_close_without_notification_is_safe(self):
        self.notifier.close()
        self.assertNotIn("CloseNotification", self.bus.methods())


if __name__ == "__main__":
    unittest.main()
