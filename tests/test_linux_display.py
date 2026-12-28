"""Tests for the session display transaction (fake Mutter bus / GSettings).

The pure planning helpers are tested directly; the transaction tests use fake
D-Bus/GSettings/journal objects so no real GNOME session is required.
"""

import unittest
from unittest.mock import patch

from tests._test_support import require_linux

require_linux()

from gi.repository import Gio, GLib

from panasonic_posture.model import Target
from panasonic_posture.linux.contracts.protocol import ErrorCode
from panasonic_posture.linux.session.display import (
    Display,
    DisplayError,
    internal_monitor,
    rotation_plan,
)


def _raise_dbus_error(*_args):
    raise dbus_error("org.freedesktop.DBus.Error.NoReply", "mutter gone")


def dbus_error(name, message="unavailable"):
    return GLib.Error.new_literal(
        domain=Gio.dbus_error_quark(),
        code=Gio.DBusError.SERVICE_UNKNOWN,
        message=f"GDBus.Error:{name}: {message}",
    )


def monitor_state(
    transform=0,
    serial=2,
    mirror=False,
    external=False,
    builtin=True,
    spec=("eDP-1", "AUO", "panel", "1"),
):
    inner = spec
    outer = ("HDMI-1", "Other", "screen", "2")
    modes = [("mode", 2880, 1920, 60.0, 2.0, [2.0], {"is-current": True})]
    monitors = [(inner, modes, {"is-builtin": True} if builtin else {})]
    if mirror or external:
        monitors.append((outer, modes, {}))
    logical = [(0, 0, 2.0, transform, True, [inner, outer] if mirror else [inner], {})]
    if external:
        logical.append((1440, 0, 2.0, 0, False, [outer], {}))
    return (serial, monitors, logical, {"layout-mode": 1})


class Reply:
    def __init__(self, value):
        self._value = value

    def unpack(self):
        return self._value


class FakeMutter:
    """Fake org.gnome.Mutter.DisplayConfig with an observable timeline."""

    def __init__(self, timeline, transform=0, fail_apply=0, apply_updates=True):
        self.timeline = timeline
        self.transform = transform
        self.monitor_spec = ("eDP-1", "AUO", "panel", "1")
        self.fail_apply = fail_apply
        self.apply_updates = apply_updates
        self.state_calls = 0
        self.apply_calls = 0
        self.transforms = []

    def call_sync(self, dest, path, iface, method, params, reply_type, flags, timeout, cancellable):
        self.timeline.append(method)
        if method == "GetCurrentState":
            self.state_calls += 1
            return Reply(
                monitor_state(
                    transform=self.transform,
                    serial=self.state_calls,
                    spec=self.monitor_spec,
                )
            )
        if method == "ApplyMonitorsConfig":
            self.apply_calls += 1
            if self.fail_apply:
                self.fail_apply -= 1
                raise dbus_error("org.freedesktop.DBus.Error.NoReply", "display busy")
            _serial, _method, rows, _props = params.unpack()
            self.transforms.append(rows[0][3])
            if self.apply_updates:
                self.transform = rows[0][3]
            return Reply(())
        raise AssertionError(f"unexpected Mutter call {method}")


class FakeSettings:
    """Fake Gio.Settings for org.gnome.settings-daemon.peripherals.touchscreen."""

    def __init__(self, timeline, locked=False, set_result=True, readback_override=None):
        self.timeline = timeline
        self.value = bool(locked)
        self.set_result = set_result
        self.readback_override = readback_override
        self.on_lock = None

    def get_boolean(self, key):
        if key != "orientation-lock":
            raise AssertionError(key)
        if self.readback_override is not None:
            return self.readback_override
        return self.value

    def set_boolean(self, key, value):
        if key != "orientation-lock":
            raise AssertionError(key)
        self.timeline.append(("lock", bool(value)))
        if not self.set_result:
            return False
        if self.readback_override is None:
            self.value = bool(value)
        if self.on_lock and value:
            self.on_lock()
        return True

    def sync(self):
        pass


class FakeJournal:
    def __init__(self, timeline, document=None):
        self.timeline = timeline
        self.document = document

    def load(self):
        self.timeline.append("journal:load")
        return self.document

    def save(self, document):
        self.timeline.append("journal:save")
        self.document = dict(document)

    def clear(self):
        self.timeline.append("journal:clear")
        self.document = None


def owned_journal(transform=0, original_transform=0, original_lock=False):
    return {
        "version": 1,
        "spec": ["eDP-1", "AUO", "panel", "1"],
        "original_transform": original_transform,
        "original_lock": original_lock,
        "written_lock": False,
        "written_transform": transform,
    }


class Harness:
    def __init__(
        self,
        transform=0,
        locked=False,
        document=None,
        mutter_fail_state=False,
        settings_kwargs=None,
        **mutter_kwargs,
    ):
        self.timeline = []
        self.mutter = FakeMutter(self.timeline, transform=transform, **mutter_kwargs)
        if mutter_fail_state:
            self.mutter.call_sync = _raise_dbus_error
        self.settings = FakeSettings(self.timeline, locked=locked, **(settings_kwargs or {}))
        self.journal = FakeJournal(self.timeline, document)
        self.display = Display(
            self.mutter,
            self.settings,
            self.journal,
            lambda text: text,
            sleep=lambda _seconds: None,
        )


class PurePlanTests(unittest.TestCase):
    def test_only_internal_rotation_changes(self):
        state = monitor_state(external=True)
        spec, current = internal_monitor(state)
        serial, rows, properties = rotation_plan(state, spec, 2)
        self.assertEqual(current, 0)
        self.assertEqual(serial, 2)
        self.assertEqual(rows[0][3], 2)
        self.assertEqual(rows[1][:5], state[2][1][:5])
        self.assertEqual(rows[1][5][0][0], "HDMI-1")
        self.assertEqual(properties["layout-mode"].unpack(), 1)

    def test_missing_builtin_is_rejected(self):
        state = monitor_state(builtin=False)
        with self.assertRaises(DisplayError) as caught:
            internal_monitor(state)
        self.assertEqual(caught.exception.code, ErrorCode.DISPLAY_IDENTITY)

    def test_portrait_external_layout_is_not_silently_rearranged(self):
        state = monitor_state(transform=1, external=True)
        spec, _ = internal_monitor(state)
        with self.assertRaises(DisplayError) as caught:
            rotation_plan(state, spec, 2)
        self.assertEqual(caught.exception.code, ErrorCode.DISPLAY_LAYOUT)

    def test_disconnected_internal_monitor_is_unavailable(self):
        state = monitor_state()
        with self.assertRaises(DisplayError) as caught:
            rotation_plan(state, ("DP-9", "X", "Y", "Z"), 0)
        self.assertEqual(caught.exception.code, ErrorCode.DISPLAY_UNAVAILABLE)


class ApplyTransactionTests(unittest.TestCase):
    def test_hold_rejects_replacement_panel_and_releases_global_lock(self):
        h = Harness(transform=2, locked=False)
        h.display.hold_orientation()
        h.mutter.monitor_spec = ("eDP-2", "AUO", "replacement", "2")
        h.mutter.transform = 0
        with self.assertRaises(DisplayError) as caught:
            h.display.hold_orientation()
        self.assertEqual(caught.exception.code, ErrorCode.DISPLAY_IDENTITY)
        self.assertEqual(h.mutter.transforms, [])
        self.assertFalse(h.settings.value)

    def test_failed_hold_correction_releases_lock_and_keeps_native_direction(self):
        h = Harness(transform=2, locked=False, fail_apply=10)
        h.display.hold_orientation()
        h.mutter.transform = 0
        with self.assertRaises(DisplayError) as caught:
            h.display.hold_orientation()
        self.assertEqual(caught.exception.code, ErrorCode.DISPLAY_TRANSFORM)
        self.assertEqual(h.mutter.transform, 0)
        self.assertFalse(h.settings.value)
        self.assertIsNone(h.journal.document)

    def test_native_rotation_during_lock_is_corrected_before_success(self):
        for mode, expected in (("tent", 2), ("tablet", 0), ("hold", 2)):
            with self.subTest(mode=mode):
                h = Harness(transform=expected)
                h.display.apply(Target(mode="hardware"))
                h.settings.on_lock = lambda: setattr(h.mutter, "transform", (expected + 2) % 4)
                if mode == "hold":
                    h.display.hold_orientation()
                else:
                    h.display.apply(Target(mode=mode))
                self.assertEqual(h.mutter.transforms, [expected])
                self.assertEqual(h.mutter.transform, expected)
                self.assertEqual(h.settings.value, mode != "tablet")

    def test_panel_replacement_during_lock_does_not_receive_rotation(self):
        h = Harness(transform=2)
        panel = ("eDP-2", "AUO", "replacement", "2")
        h.settings.on_lock = lambda: setattr(h.mutter, "monitor_spec", panel)
        with self.assertRaises(DisplayError) as caught:
            h.display.apply(Target(mode="tent"))
        self.assertEqual(caught.exception.code, ErrorCode.DISPLAY_IDENTITY)
        self.assertEqual(h.mutter.transforms, [])
        self.assertFalse(h.settings.value)
        self.assertIsNone(h.journal.document)

    def test_readback_on_a_replacement_panel_cannot_confirm_rotation(self):
        harness = Harness()
        call_sync = harness.mutter.call_sync

        def replace_after_write(*args):
            reply = call_sync(*args)
            if args[3] == "ApplyMonitorsConfig":
                harness.mutter.monitor_spec = ("eDP-2", "AUO", "replacement", "2")
            return reply

        with patch.object(harness.mutter, "call_sync", replace_after_write):
            with self.assertRaises(DisplayError) as caught:
                harness.display.apply(Target(mode="tent"))
        self.assertEqual(caught.exception.code, ErrorCode.DISPLAY_IDENTITY)
        self.assertEqual(harness.mutter.apply_calls, 1)
        self.assertFalse(harness.settings.value)

    def test_read_failure_after_lock_rolls_back_without_confirming_rotation(self):
        h = Harness(transform=2, locked=False)
        call_sync = h.mutter.call_sync

        def fail_one_read(*args):
            h.mutter.call_sync = call_sync
            _raise_dbus_error()

        h.settings.on_lock = lambda: setattr(h.mutter, "call_sync", fail_one_read)
        with self.assertRaises(DisplayError) as caught:
            h.display.apply(Target(mode="tent"))
        self.assertEqual(caught.exception.code, ErrorCode.DISPLAY_UNAVAILABLE)
        self.assertEqual(h.mutter.transforms, [])
        self.assertFalse(h.settings.value)
        self.assertIsNone(h.journal.document)

    def test_tent_locks_then_rotates_and_journals_intent(self):
        harness = Harness(fail_apply=1)
        harness.display.apply(Target(mode="tent"))
        self.assertEqual(harness.mutter.transform, 2)
        self.assertTrue(harness.settings.value)
        self.assertLess(harness.timeline.index("journal:save"), harness.timeline.index(("lock", True)))
        self.assertLess(harness.timeline.index(("lock", True)), harness.timeline.index("ApplyMonitorsConfig"))
        document = harness.journal.document
        self.assertIsNotNone(document)
        self.assertEqual(document["backend"], "gnome")
        self.assertEqual(document["original_transform"], 0)
        self.assertEqual(document["original_lock"], False)
        self.assertTrue(document["written_lock"])
        self.assertEqual(document["written_transform"], 2)

    def test_tablet_rotates_before_unlocking(self):
        for locked in (False, True):
            with self.subTest(locked=locked):
                h = Harness(transform=2, locked=locked)
                h.display.apply(Target(mode="tablet"))
                rotation = h.timeline.index("ApplyMonitorsConfig")
                if not locked:
                    self.assertLess(h.timeline.index(("lock", True)), rotation)
                self.assertLess(rotation, h.timeline.index(("lock", False)))
                self.assertEqual(h.mutter.transform, 0)
                self.assertFalse(h.settings.value)

    def test_other_software_mode_restarts_transaction_when_output_changes(self):
        harness = Harness()
        harness.display.apply(Target(mode="tent"))
        harness.mutter.monitor_spec = ("eDP-2", "AUO", "panel", "2")
        harness.mutter.transform = 0

        harness.display.apply(Target(mode="tent"))

        self.assertEqual(harness.mutter.transform, 2)
        self.assertEqual(
            harness.journal.document["spec"], ["eDP-2", "AUO", "panel", "2"]
        )


class FailureAndRecoveryTests(unittest.TestCase):
    def test_restore_unlocks_when_internal_panel_cannot_be_rotated(self):
        serial, monitors, logical, props = monitor_state(transform=2, external=True)
        disabled = (serial, monitors, logical[1:], props)
        for state in (disabled, monitor_state(transform=2, mirror=True)):
            with self.subTest(state=state):
                harness = Harness()
                harness.display.apply(Target(mode="tent"))
                call_sync = harness.mutter.call_sync
                harness.mutter.call_sync = lambda *args: Reply(state)
                with self.assertRaises(DisplayError) as caught:
                    harness.display.restore()
                self.assertEqual(caught.exception.code, ErrorCode.DISPLAY_MIRRORED)
                self.assertFalse(harness.settings.value)
                self.assertEqual(harness.journal.document["written_transform"], 2)
                self.assertIsNone(harness.journal.document["written_lock"])

                harness.settings.value = True  # a user edit after lock recovery
                harness.mutter.call_sync = call_sync
                harness.display.restore()
                self.assertTrue(harness.settings.value)
                self.assertEqual(harness.mutter.transform, 0)
                self.assertIsNone(harness.journal.document)

    def test_lock_write_failure_rolls_back(self):
        harness = Harness(transform=0, locked=False)
        harness.settings.set_result = False
        with self.assertRaises(DisplayError) as caught:
            harness.display.apply(Target(mode="tent"))
        self.assertEqual(caught.exception.code, ErrorCode.DISPLAY_LOCK)
        self.assertEqual(harness.mutter.apply_calls, 0)
        # Nothing was changed for real, so the rollback may clear the journal.
        self.assertFalse(harness.settings.value)

    def test_readback_mismatch_raises_transform_error(self):
        harness = Harness(transform=0, locked=False, apply_updates=False)
        with self.assertRaises(DisplayError) as caught:
            harness.display.rotate(2, ("eDP-1", "AUO", "panel", "1"))
        self.assertEqual(caught.exception.code, ErrorCode.DISPLAY_TRANSFORM)

    def test_restore_keeps_journal_when_lock_writeback_fails(self):
        document = owned_journal(transform=0, original_transform=0, original_lock=True)
        # The fake write is accepted but never becomes visible: read-back fails,
        # so even the constructor recovery must keep the journal.
        harness = Harness(
            transform=0,
            locked=False,
            document=document,
            settings_kwargs={"readback_override": False},
        )
        self.assertIsNotNone(harness.display.owned)
        with self.assertRaises(DisplayError) as caught:
            harness.display.restore()
        self.assertEqual(caught.exception.code, ErrorCode.DISPLAY_LOCK)
        self.assertIsNotNone(harness.journal.document)
        self.assertIsNotNone(harness.display.owned)

    def test_restore_keeps_journal_when_mutter_is_unavailable(self):
        document = owned_journal(transform=2, original_transform=0, original_lock=True)
        harness = Harness(
            transform=2, locked=True, document=document, mutter_fail_state=True
        )
        self.assertIsNotNone(harness.display.owned)
        with self.assertRaises(DisplayError) as caught:
            harness.display.restore()
        self.assertEqual(caught.exception.code, ErrorCode.DISPLAY_UNAVAILABLE)
        self.assertIsNotNone(harness.journal.document)

    def test_startup_recovery_restores_journal(self):
        document = owned_journal(transform=2, original_transform=0, original_lock=True)
        harness = Harness(transform=2, locked=True, document=document)
        # The constructor already recovered the journal.
        self.assertEqual(harness.mutter.transform, 0)
        self.assertTrue(harness.settings.value)
        self.assertNotIn(("lock", True), harness.timeline)
        self.assertIsNone(harness.journal.document)
        self.assertIsNone(harness.display.owned)


if __name__ == "__main__":
    unittest.main()
