"""Translate stable service errors for the Linux session and UI.

Only the error code selects a message. Free-form details belong in the
diagnostic log. The translation check verifies that both platforms map
each code to the same English source string.

At import time, prefer the explicit locale override, then the installed
catalogs, then the catalogs built by ``make`` in the checkout.
"""

from __future__ import annotations

import gettext as _gettext
import os
from pathlib import Path
from typing import Callable

from ..contracts import LOCALE_DIR, LOCALE_DOMAIN
from ...contracts import ErrorCode
from ...localization import catalog_languages, environment_languages
from ...session.failures import (
    DisplayError as DisplayError, SessionError as SessionError,
    ServiceError as ServiceError, describe_error as describe_error,
)

Translator = Callable[[str], str]


def _has_catalog(root: Path) -> bool:
    """Return True when *root* is a locale directory containing our catalog."""
    try:
        return any(root.glob(f"*/LC_MESSAGES/{LOCALE_DOMAIN}.mo"))
    except OSError:  # pragma: no cover - unreadable /usr/share/locale
        return False


def locate_locale_root() -> str | None:
    """Locate the locale root for gettext, preferring the installed catalog.

    ``PANASONIC_POSTURE_LOCALE_DIR`` is an explicit escape hatch used by
    development and integration tests.
    """

    override = os.environ.get("PANASONIC_POSTURE_LOCALE_DIR")
    if override:
        return override
    installed = Path(LOCALE_DIR)
    if _has_catalog(installed):
        return str(installed)
    source = Path(__file__).resolve().parents[4] / "locale"
    if _has_catalog(source):
        return str(source)
    return None


_TRANSLATION = _gettext.translation(
    LOCALE_DOMAIN,
    localedir=locate_locale_root(),
    languages=catalog_languages(environment_languages()),
    fallback=True,
)
_ = _TRANSLATION.gettext


def get_translator() -> Translator:
    """Return the process-wide gettext function used by the session adapter."""

    return _


# msgids are user visible: keep them short, neutral and free of details.
ERROR_MESSAGES: dict[str, str] = {
    ErrorCode.INVALID_MODE: _("This mode is currently unavailable."),
    ErrorCode.ACCESS_DENIED: _("Return to the desktop on this device and try again."),
    ErrorCode.UNSUPPORTED_MODEL: _("This device does not support automatic mode switching."),
    ErrorCode.HARDWARE_PRIORITY: _("Unfold the screen before choosing a mode."),
    ErrorCode.EXPIRED_CONFIRMATION: _(
        "This prompt has expired. Wait for a new prompt before confirming."
    ),
    ErrorCode.CONFIG_WRITE: _("Could not save the settings. Try again."),
    ErrorCode.RELAY_START: _(
        "Could not take control of the built-in keyboard and touchpad. Try again."
    ),
    ErrorCode.RELAY_EXITED: _("Keyboard and touchpad control stopped. Try again."),
    ErrorCode.RELAY_HEARTBEAT: _(
        "Keyboard and touchpad control stopped responding. Try again."
    ),
    ErrorCode.RELAY_INPUT: _(
        "Could not disable the built-in keyboard and touchpad. Try again."
    ),
    ErrorCode.NATIVE_RECOVERY: _("Could not restore the tablet switch. If the keyboard or touchpad stops working, restart the background service."),
    ErrorCode.SENSOR_TIMEOUT: _("Cannot detect the current posture. Keep the device still and try again."),
    ErrorCode.CALIBRATION_NOT_READY: _(
        "Open the device like a laptop on a level desk. Leave it still for about two seconds and try again."
    ),
    ErrorCode.DISPLAY_MIRRORED: _(
        "Check that the built-in display is on and screen mirroring is off."
    ),
    ErrorCode.DISPLAY_LAYOUT: _(
        "Check the display arrangement in system settings and try again."
    ),
    ErrorCode.DISPLAY_TRANSFORM: _(
        "Could not rotate the screen. Try again."
    ),
    ErrorCode.DISPLAY_LOCK: _(
        "Could not change the rotation lock. Try again."
    ),
    ErrorCode.DISPLAY_UNAVAILABLE: _("Screen rotation is temporarily unavailable."),
    ErrorCode.DISPLAY_UNKNOWN_MODE: _("This display mode is not supported."),
    ErrorCode.DISPLAY_IDENTITY: _(
        "Could not identify the built-in display. Check the display settings and try again."
    ),
    ErrorCode.INTERNAL: _("An unexpected error occurred. Try again."),
}


def error_text(code: str | None) -> str:
    """Return the localized message for a protocol error code."""

    key = code if code in ERROR_MESSAGES else ErrorCode.INTERNAL
    return ERROR_MESSAGES[key]


__all__ = [
    "DisplayError",
    "ERROR_MESSAGES",
    "ServiceError",
    "SessionError",
    "Translator",
    "describe_error",
    "error_text",
    "get_translator",
    "locate_locale_root",
]
