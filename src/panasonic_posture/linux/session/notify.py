"""Tent/stand prompt notifications with an explicit shown/retry state machine.

The daemon publishes ``pending_notification`` (the policy epoch of the current
posture prompt) and ``pending_prompt`` (its kind).  A temporary gap in
confirmability hides the notification and rearms it after a stable return,
while preserving failure retry state.  Failures are retried with a 1/2/4 second
backoff.  After the last retry the epoch is marked as failed until a new prompt
arrives or the caller explicitly resets the notifier with :meth:`Notifier.close`.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from gi.repository import Gio, GLib

from ..contracts import protocol
from ...product import APPLICATION_DISPLAY_NAME
from ...tasks import thread_executor
from . import errors
from .errors import describe_error

log = logging.getLogger(__name__)

NOTIFY_DEST = "org.freedesktop.Notifications"
NOTIFY_PATH = "/org/freedesktop/Notifications"
NOTIFY_IFACE = NOTIFY_DEST

#: Delay before each retry; three retries means four attempts for one epoch.
RETRY_DELAYS = (1.0, 2.0, 4.0)
RESUME_DELAY_SECONDS = 1.0
DEFAULT_TIMEOUT_MS = 1200
ICON_NAME = "work.mmoe.panasonic.PostureManager"


class DesktopNotifier:
    """Serialize desktop I/O independently of the session lease loop."""

    def __init__(self, notifier: Notifier, query_locked: Callable[[], bool], *,
                 clock: Callable[[], float] = time.monotonic):
        self._notifier = notifier
        self._query_locked = query_locked
        self._clock = clock
        self._executor = thread_executor("posture-desktop-notifications")
        self._lock = threading.Lock()
        self._pending: tuple[int, str, bool] | None = None
        self._prompt_requested = False
        self._interrupt_pending = False
        self._close_pending = False
        self._scheduled = False
        self._closed = False
        self._revision = 0
        self._lock_prompt: tuple[int, str] | None = None
        self._next_lock_check = float("-inf")
        self.locked = False

    @property
    def notification(self) -> int:
        return self._notifier.notification

    @property
    def epoch(self) -> int | None:
        return self._notifier.epoch

    @property
    def prompt(self) -> str | None:
        return self._notifier.prompt

    def sync(self, epoch: int | None, prompt: str = "tent", allow_retry: bool = True,
             now: float | None = None) -> None:
        with self._lock:
            if epoch is None:
                if not self._prompt_requested:
                    return
                # Preserve a gap even if the same prompt returns before the
                # worker runs. Unlike close(), it must retain the retry budget.
                self._interrupt_pending = True
                self._pending = None
            else:
                self._pending = (epoch, prompt, allow_retry)
            self._prompt_requested = epoch is not None
            self._schedule()

    def close(self) -> None:
        with self._lock:
            self._revision += 1
            self._pending = None
            self._prompt_requested = False
            self._interrupt_pending = False
            self._close_pending = True
            self._schedule()

    def _schedule(self) -> None:
        # One running update and at most one queued update even if the desktop
        # stalls. Each queued update uses the latest requested prompt.
        if not self._scheduled and not self._closed:
            self._scheduled = True
            self._executor.submit(self._update)

    def _update(self) -> None:
        with self._lock:
            self._scheduled = False
            request, self._pending = self._pending, None
            interrupt, self._interrupt_pending = self._interrupt_pending, False
            close, self._close_pending = self._close_pending, False
            if self._closed:
                return
            revision = self._revision
        try:
            if close or interrupt:
                self._lock_prompt = None
            if close:
                self._notifier.close()
            elif interrupt:
                self._notifier.sync(None)
            if request is None:
                return
            epoch, prompt, allow_retry = request
            now = self._clock()
            if self._lock_prompt != (epoch, prompt) or now >= self._next_lock_check:
                self.locked = self._query_locked()
                self._lock_prompt = (epoch, prompt)
                self._next_lock_check = self._clock() + protocol.SESSION_CHECK_SECONDS
            with self._lock:
                if self._closed or revision != self._revision or self._interrupt_pending:
                    return
                if self._pending is not None and self._pending != request:
                    return
            if self.locked:
                self._notifier.close()
            else:
                self._notifier.sync(epoch, prompt, allow_retry, self._clock())
        except (GLib.Error, OSError, ValueError, errors.SessionError) as error:
            log.warning("cannot update the posture notification: %s", describe_error(error))

    def _dispatch(self, callback: Callable, *args) -> None:
        with self._lock:
            if not self._closed:
                self._executor.submit(self._run_if_current, self._revision, callback, args)

    def _run_if_current(self, revision: int, callback: Callable, args: tuple) -> None:
        with self._lock:
            if self._closed or revision != self._revision:
                return
        try:
            callback(*args)
        except Exception:
            log.exception("notification callback failed")

    def dispatch_action(self, callback: Callable[[int, str], None], notification: int,
                        action: str) -> None:
        self._dispatch(callback, notification, action)

    def notification_closed(self, identifier: int, reason: int) -> None:
        self._dispatch(self._notifier.notification_closed, identifier, reason)

    def shutdown(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._executor.submit(self._notifier.close)
        self._executor.shutdown(wait=True)


class Notifier:
    """Show/close a posture prompt and remember which epoch was shown.

    ``session_bus`` and the clock are injectable so the tests never talk to a
    real desktop notification server.
    """

    def __init__(
        self,
        session_bus=None,
        gettext: Callable[[str], str] | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
        desktop_entry: str = protocol.NAME + "Manager",
    ):
        self._bus = session_bus
        self._ = gettext or errors.get_translator()
        self._clock = clock
        self.timeout_ms = int(timeout_ms)
        self.desktop_entry = desktop_entry

        #: Notification server id of the prompt currently on screen (0 = none).
        self.notification = 0
        #: Epoch the on-screen prompt refers to (``None`` = no prompt shown).
        self.epoch: int | None = None
        #: Kind of prompt on screen (``"tent"`` or ``"stand"``).
        self.prompt: str | None = None
        #: Epoch whose notification was successfully displayed.
        self.shown_epoch: int | None = None

        self._pending_key: tuple[int, str] | None = None
        self._shown_prompt: str | None = None
        self._retries = 0
        self._retry_at: float | None = None
        self._failed_key: tuple[int, str] | None = None
        self._capabilities: list[str] | None = None
        self._interrupted_key: tuple[int, str] | None = None
        self._resume_since: float | None = None
        self._dismissed_key: tuple[int, str] | None = None

    # -- public API -------------------------------------------------------

    @property
    def session_bus(self):
        if self._bus is None:
            self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        return self._bus

    def sync(
        self,
        epoch: int | None,
        prompt: str = "tent",
        allow_retry: bool = True,
        now: float | None = None,
    ) -> None:
        """Converge the on-screen prompt towards *epoch*.

        * ``epoch is None`` hides and rearms an interrupted notification.
        * A successfully shown ``(epoch, prompt)`` stays suppressed until the
          prompt changes, is interrupted, or :meth:`close` resets the notifier.
        * Failed attempts retry after 1/2/4 s; after the last retry the epoch
          is abandoned until it changes or :meth:`close` is called.
        """

        now = self._clock() if now is None else now
        if epoch is None:
            self._interrupt()
            return
        epoch = int(epoch)
        prompt = prompt if prompt in protocol.PROMPTS else "tent"
        key = (epoch, prompt)
        if key == self._dismissed_key:
            return
        if not self._resume_ready(key, now):
            return
        if key == (self.shown_epoch, self._shown_prompt):
            return
        if key == self._failed_key:
            return
        if self._pending_key != key:
            # A new prompt replaces whatever is on screen and resets backoff.
            self._reset_retry(key)
            if self.notification and (self.epoch, self.prompt) != key:
                self._close_notification()
        if self._retry_at is not None:
            if not allow_retry or now < self._retry_at:
                return
        self._attempt(epoch, prompt, now)

    def close(self) -> None:
        """Close the prompt and forget every token/epoch so it can reappear."""

        self._close_notification()
        self.shown_epoch = None
        self._shown_prompt = None
        self._reset_retry()
        self._failed_key = None
        self._capabilities = None
        self._dismissed_key = None
        self._interrupted_key = None
        self._resume_since = None

    def notification_closed(self, identifier: int, reason: int) -> None:
        """Remember explicit dismissal without changing the service prompt."""
        if not self.notification or identifier != self.notification:
            return
        self.notification = 0
        if reason == 2:
            self._dismissed_key = (self.epoch, self.prompt)
            self.epoch = None
            self.prompt = None
            self._interrupted_key = None
            self._resume_since = None

    # -- internals --------------------------------------------------------

    def _interrupt(self) -> None:
        # Only rearm a delivered prompt. Failed delivery retains its retry budget.
        if self.epoch is not None and self.prompt is not None:
            self._interrupted_key = (self.epoch, self.prompt)
            self.shown_epoch = None
            self._shown_prompt = None
        self._resume_since = None
        self._close_notification()

    def _resume_ready(self, key: tuple[int, str], now: float) -> bool:
        if key == self._interrupted_key:
            # Require continuous confirmability before redisplaying a withdrawn
            # prompt; a different prompt does not inherit this delay.
            if self._resume_since is None:
                self._resume_since = now
            if now - self._resume_since < RESUME_DELAY_SECONDS:
                return False
        self._interrupted_key = None
        self._resume_since = None
        return True

    def _reset_retry(self, key: tuple[int, str] | None = None) -> None:
        self._pending_key = key
        self._retries = 0
        self._retry_at = None

    def _attempt(self, epoch: int, prompt: str, now: float) -> None:
        try:
            notification = self._notify(prompt)
        except (GLib.Error, OSError, ValueError, errors.SessionError) as error:
            log.warning("posture notification failed: %s", describe_error(error))
            self.notification = 0
            self.epoch = None
            self.prompt = None
            self._capabilities = None
            if self._retries >= len(RETRY_DELAYS):
                # Give up for this epoch: a new epoch or close() retries again.
                self._failed_key = (epoch, prompt)
                self._reset_retry()
            else:
                self._retry_at = now + RETRY_DELAYS[self._retries]
                self._retries += 1
            return
        self.notification = int(notification or 0)
        self.epoch = epoch
        self.prompt = prompt
        self.shown_epoch = epoch
        self._shown_prompt = prompt
        self._reset_retry()
        self._failed_key = None

    def _notify(self, prompt: str) -> int:
        capabilities = self._get_capabilities()
        if prompt == "stand":
            summary = self._("Switch to stand mode?")
            body = self._("Tap to keep the screen in landscape.")
        else:
            summary = self._("Switch to tent mode?")
            body = self._("Tap to rotate the screen 180°.")
        if "actions" in capabilities:
            # The default action handles clicks on the notification body.
            actions = ["default", ""]
        else:
            actions = []
            body = self._("Open the app and confirm on the Current posture page.")
        hints = {
            "desktop-entry": GLib.Variant("s", self.desktop_entry),
            "urgency": GLib.Variant("y", 2),  # Freedesktop critical
        }
        parameters = GLib.Variant(
            "(susssasa{sv}i)",
            (
                self._(APPLICATION_DISPLAY_NAME),
                0,
                ICON_NAME,
                summary,
                body,
                actions,
                hints,
                0,  # Withdraw when the posture stops being confirmable.
            ),
        )
        reply = self._call("Notify", parameters)
        value = reply.unpack()[0]
        return int(value or 0)

    def _get_capabilities(self) -> list[str]:
        if self._capabilities is None:
            reply = self._call("GetCapabilities", None)
            self._capabilities = [str(item) for item in reply.unpack()[0]]
        return self._capabilities

    def _close_notification(self) -> None:
        identifier = self.notification
        self.notification = 0
        self.epoch = None
        self.prompt = None
        if not identifier:
            return
        try:
            self._call("CloseNotification", GLib.Variant("(u)", (int(identifier),)))
        except (GLib.Error, OSError, ValueError) as error:
            log.debug("cannot close notification %s: %s", identifier, describe_error(error))

    def _call(self, method: str, parameters):
        return self.session_bus.call_sync(
            NOTIFY_DEST,
            NOTIFY_PATH,
            NOTIFY_IFACE,
            method,
            parameters,
            None,
            Gio.DBusCallFlags.NONE,
            self.timeout_ms,
            None,
        )


__all__ = [
    "DEFAULT_TIMEOUT_MS",
    "NOTIFY_DEST",
    "NOTIFY_IFACE",
    "NOTIFY_PATH",
    "Notifier",
    "RETRY_DELAYS",
]
