"""Tests for desktop-neutral screen-lock detection."""

import unittest
from unittest.mock import Mock

from tests._test_support import require_linux

require_linux()

from gi.repository import GLib

from panasonic_posture.linux.session.lockstate import query_locked


class LockStateTests(unittest.TestCase):
    def test_logind_takes_priority_over_desktop_notifications(self):
        for locked in (True, False):
            with self.subTest(locked=locked):
                system, desktop = Mock(), Mock()
                system.call_sync.side_effect = [
                    GLib.Variant("(o)", ("/org/freedesktop/login1/session/_31",)),
                    GLib.Variant("(v)", (GLib.Variant("b", locked),)),
                ]
                self.assertEqual(query_locked(system_bus=system, session_bus=desktop), locked)
                desktop.call_sync.assert_not_called()

    def test_screensavers_are_used_in_order_when_logind_is_unavailable(self):
        for destination in ("org.freedesktop.ScreenSaver", "org.gnome.ScreenSaver", None):
            with self.subTest(destination=destination):
                def respond(name, *args):
                    if name != destination:
                        raise OSError("service unavailable")
                    return GLib.Variant("(b)", (True,))

                system, desktop = Mock(), Mock()
                system.call_sync.side_effect = OSError("logind unavailable")
                desktop.call_sync.side_effect = respond
                self.assertEqual(query_locked(system_bus=system, session_bus=desktop), destination is not None)
                self.assertEqual(desktop.call_sync.call_args_list[0].args[0], "org.freedesktop.ScreenSaver")
