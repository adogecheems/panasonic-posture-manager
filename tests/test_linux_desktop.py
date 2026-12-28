"""The session factory may rotate only supported Wayland desktops."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tests._test_support import require_linux

require_linux()

from panasonic_posture.linux.contracts.protocol import ErrorCode
from panasonic_posture.linux.session.desktop import create_display
from panasonic_posture.linux.session.display import Display
from panasonic_posture.linux.session.errors import DisplayError
from panasonic_posture.linux.session.plasma import PlasmaDisplay


class DesktopTests(unittest.TestCase):
    def display(self, desktop, session="wayland", **extra):
        path = Path(self.enterContext(TemporaryDirectory())) / "display.json"
        return create_display(
            None, path, lambda text: text,
            environ={"XDG_CURRENT_DESKTOP": desktop, "XDG_SESSION_TYPE": session, **extra},
            which=lambda name: "/usr/bin/kscreenctl" if name == "kscreenctl" else None,
        )

    def test_supported_wayland_desktops(self):
        self.assertIsInstance(self.display("ubuntu:GNOME"), Display)
        self.assertIsInstance(self.display("KDE", KDE_SESSION_VERSION="6"), PlasmaDisplay)
        override = self.display("GNOME", PANASONIC_POSTURE_DISPLAY_BACKEND="plasma")
        self.assertIsInstance(override, PlasmaDisplay)

    def test_unsupported_desktops_fail_without_a_native_fallback(self):
        for desktop, session, extra in (
            ("GNOME", "x11", {"PANASONIC_POSTURE_DISPLAY_BACKEND": "gnome"}),
            ("KDE", "x11", {"KDE_SESSION_VERSION": "6"}),
            ("KDE", "wayland", {"KDE_SESSION_VERSION": "5"}),
            ("sway", "wayland", {}),
            ("GNOME", "wayland", {"PANASONIC_POSTURE_DISPLAY_BACKEND": "x11"}),
            ("", "", {"DISPLAY": ":0"}),
        ):
            with self.subTest(desktop=desktop, session=session, extra=extra):
                display = self.display(desktop, session, **extra)
                with self.assertRaises(DisplayError) as caught:
                    display.apply(None)
                self.assertEqual(caught.exception.code, ErrorCode.DISPLAY_UNAVAILABLE)
