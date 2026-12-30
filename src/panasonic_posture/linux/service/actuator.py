"""Bounded ownership of the privileged relay subprocess.

The relay is started on demand for software control, and can remain as a
hardware bridge across the following physical-tablet transition. Mode commands
also refresh its lease; receipts must match the current command sequence.
The engine runs release on a dedicated
single-worker executor and serializes keep/retry around it, so a slow recovery
does not stall the 100 ms tick.  Every blocking operation has an explicit
timeout and the actuator has no GLib dependency.
"""

from __future__ import annotations

import json
import logging
import os
import select
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..contracts.protocol import (
    RELAY_HEARTBEAT_SECONDS,
    RELAY_INSTALL_PATH,
    RELAY_PROTOCOL,
    RELAY_REPORT_TIMEOUT_SECONDS,
    ErrorCode,
)
from ...service.ports import ActuatorError as ActuatorError
from ...model import Target
from ...contracts import TOUCH_WAKE_SECONDS
from ...service.ports import TouchActivity

LOG = logging.getLogger(__name__)

ENV_RELAY = "PANASONIC_POSTURE_RELAY"

# Bounded even when an operation is invoked synchronously (for example during
# shutdown or a test with an inline executor).
RELEASE_TIMEOUT_SECONDS = 1.5
RECOVER_TIMEOUT_SECONDS = 1.5
# Mirrored from backend/linux/common.h. A failed scan invalidates the boot
# sample. Only a failed event write can leave normal switch cleanup incomplete.
RELAY_EXIT_HARDWARE = 3
RELAY_EXIT_EMIT = 8


class SwitchScanError(ActuatorError):
    """The relay could no longer verify absence of a native switch."""


@dataclass(frozen=True)
class RelayState:
    """Parsed ``kind=applied`` report from the relay."""

    tablet: bool
    input_disabled: bool
    hardware: bool
    physical: bool
    error: str | None = None

    def satisfies(self, target: Target) -> bool:
        if target.mode == "hardware":
            return (self.error is None and self.physical and self.hardware
                    and self.tablet and self.input_disabled)
        # Linux needs both the virtual tablet switch and the input grabs.
        # Neither a partial report nor a report carrying an error confirms it.
        return (self.error is None and not self.hardware and target.disable_internal_input
                and target.tablet is True and self.tablet and self.input_disabled)

    @classmethod
    def from_message(cls, payload: Mapping[str, Any]) -> RelayState:
        error = payload.get("error")
        return cls(
            tablet=bool(payload.get("tablet")),
            input_disabled=bool(payload.get("input_disabled")),
            hardware=bool(payload.get("hardware")),
            physical=bool(payload.get("physical")),
            error=error if isinstance(error, str) and error else None,
        )


def _profile_executable_args(profile: Any) -> list[str]:
    if profile is None:
        return []
    arguments: list[str] = []
    for option, attribute in (
        ("--switch-name", "switch_name"),
        ("--keyboard-name", "keyboard_name"),
        ("--touchpad-name", "touchpad_name"),
    ):
        value = getattr(profile, attribute, None)
        if value:
            arguments.extend((option, str(value)))
    return arguments


class Actuator:
    """Manage the relay subprocess for software tablet control."""

    def __init__(
        self,
        profile: Any = None,
        *,
        touch_only: bool = False,
        executable: str | os.PathLike[str] | None = None,
        environ: Mapping[str, str] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        logger: logging.Logger = LOG,
        popen: Callable[..., Any] | None = None,
        runner: Callable[..., Any] | None = None,
    ) -> None:
        self.profile = profile
        self._environ = os.environ if environ is None else environ
        self._monotonic = monotonic
        self._log = logger
        self._popen = subprocess.Popen if popen is None else popen
        self._run = subprocess.run if runner is None else runner
        self.executable = self._resolve_executable(executable)
        self.process: Any = None
        self.state: RelayState | None = None
        self.physical: bool | None = None
        self.error_code: str | None = None
        self.error_detail: str | None = None
        self.last_sent: float | None = None
        self.last_report: float | None = None
        self._buffer = b""
        self._touch_only = touch_only
        self._switch_only = False
        self._command = b"0" if touch_only else b"1"
        self._request = 0
        self.touch_activity: TouchActivity | None = None
        self._touch_serial = 0
        self._touch_token = 0
        self._wake_pending: int | None = None
        self._wake_consumed: int | None = None
        # A relay that exits on EOF runs its own cleanup and emits the native
        # switch state, so no separate --recover is needed.  Recovery is only
        # required when the relay had to be killed, or when a previous instance
        # died from a signal (its cleanup could not run).  Flagging it here also
        # makes the recovery happen exactly once, before the next spawn.
        self._needs_recovery = False

    # -- paths / commands ------------------------------------------------

    def _resolve_executable(self, explicit: str | os.PathLike[str] | None) -> Path:
        if explicit:
            return Path(explicit)
        override = self._environ.get(ENV_RELAY)
        if override:
            return Path(override)
        installed = Path(RELAY_INSTALL_PATH)
        if installed.is_file():
            return installed
        # The source checkout mirrors the platform-specific relay directory.
        return Path(__file__).resolve().parents[4] / "backend" / "linux" / "relay"

    def command(self, recover: bool = False) -> list[str]:
        """Return the argv used to start (or recover) the relay."""
        if self._touch_only:
            return [str(self.executable), "--touch-only"]
        if self._switch_only and not recover:
            return [str(self.executable), "--switch-only"]
        arguments = [str(self.executable)]
        arguments.extend(_profile_executable_args(self.profile))
        if recover:
            arguments.append("--recover")
        return arguments

    @property
    def running(self) -> bool:
        process = self.process
        return process is not None and process.poll() is None

    # -- lifecycle -------------------------------------------------------

    def keep(self, now: float) -> None:
        """Ensure a healthy relay process and refresh its software lease."""
        self._keep_mode(now, b"0" if self._touch_only else b"1")

    def follow_hardware(self, now: float) -> None:
        self._keep_mode(now, b"0")

    def keep_switch(self, now: float) -> bool | None:
        """Return True for confirmed output, False while pending, None on handoff."""
        self._keep_mode(now, b"1", switch_only=True)
        if self.process is None:
            return None
        return self.state is not None

    def _keep_mode(self, now: float, command: bytes, *, switch_only: bool = False) -> None:
        if self.error_code is not None:
            raise ActuatorError(self.error_code, self.error_detail)
        if (switch_only and self._touch_only
                or self.process is not None and switch_only != self._switch_only):
            raise ActuatorError(ErrorCode.RELAY_START, "incompatible-relay-mode")
        if self.process is not None:
            self._read_reports(now)
            if self.error_code is not None:
                raise ActuatorError(self.error_code, self.error_detail)
            if self.process is None:
                return
            self._check_report_timeout(now)
            if command != self._command:
                self.touch_activity = None
                self._wake_pending = None
                self._command = command
                self._request = (self._request + 1) & 0xffffffff
                self.state = None
                self.last_sent = None
            self._heartbeat(now)
            if self.error_code is not None:
                raise ActuatorError(self.error_code, self.error_detail)
            return
        self._switch_only = switch_only
        self._command = command
        self._spawn(now)
        if self.error_code is not None:
            raise ActuatorError(self.error_code, self.error_detail)

    def release(self) -> None:
        """Release software control and repair native state only if needed.

        A relay exiting after EOF runs its cleanup, including emitting the
        current physical switch state and destroying the virtual device, so an
        extra ``--recover`` would re-create the virtual device and emit another
        ON/final sequence (visible as a touch-mode flicker on every mode
        change).  Recovery is therefore limited to unsafe terminations: a
        timeout (we kill the relay, so its cleanup could not run), a previous
        signal death flagged by :meth:`_handle_exit`, or a non-zero cleanup
        exit (the final switch state may not have been written).
        """
        process, self.process = self.process, None
        switch_only, self._switch_only = self._switch_only, False
        self.touch_activity = None
        self._wake_pending = None
        self.state = None
        self.physical = None
        self._buffer = b""
        self.last_sent = None
        self.last_report = None
        if process is None:
            if self._needs_recovery:
                self.recover()
            return
        returncode: int | None = None
        killed = False
        self._close_stdin(process)
        try:
            returncode = self._wait(process, RELEASE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            self._log.warning("relay did not exit within %.1fs; killing", RELEASE_TIMEOUT_SECONDS)
            self._kill(process)
            killed = True
            try:
                returncode = self._wait(process, RELEASE_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:  # pragma: no cover - pathological
                self._log.error("relay survived SIGKILL")
        except (OSError, ValueError) as error:
            self._log.error("cannot wait for relay release: %s", error)
            self._kill(process)
            killed = True
        finally:
            self._close_streams(process)
        if self._touch_only:
            return
        # Recovery itself sends an ON pulse. Never do that after a refused
        # startup or a scan failure followed by successful switch cleanup.
        if returncode not in (None, 0) and (
            not switch_only or returncode < 0 or returncode == RELAY_EXIT_EMIT
        ):
            self._log.warning(
                "relay cleanup exited with status %s; recovering", returncode
            )
            self._needs_recovery = True
        if killed or self._needs_recovery:
            self.recover()

    close = release

    def recover(self) -> bool:
        """Run ``relay --recover`` so native switches never stay overridden."""
        if self._touch_only:
            return True
        try:
            completed = self._run(
                self.command(recover=True),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=RECOVER_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            self._needs_recovery = True
            self._fail_recovery(str(error))
            return False
        returncode = getattr(completed, "returncode", 1)
        if returncode != 0:
            self._needs_recovery = True
            self._fail_recovery(f"relay --recover exited with status {returncode}")
            return False
        self._needs_recovery = False
        return True

    def retry(self) -> None:
        """Drop a failed process and clear the error latch for a new attempt.

        A failed native-state recovery is still actionable: keep its latched
        error so the caller cannot mistake an unsafe switch state for success.
        """
        self.release()
        if self._needs_recovery:
            return
        self.error_code = None
        self.error_detail = None
        self.state = None

    # -- process plumbing ------------------------------------------------

    def _spawn(self, now: float) -> None:
        self.touch_activity = None
        self._touch_serial = 0
        self._wake_pending = None
        try:
            process = self._popen(
                self.command(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=None,  # relay diagnostics go to the service journal
                bufsize=0,
            )
        except (OSError, subprocess.SubprocessError) as error:
            self._fail(ErrorCode.RELAY_START, str(error))
            self._log.error("cannot start relay %s: %s", self.executable, error)
            return
        self.process = process
        self.state = None
        self.physical = None
        self._buffer = b""
        self.last_sent = None
        self.last_report = now
        self._request = 1
        self._heartbeat(now)
        self._log.info("started relay %s%s", self.executable, " --switch-only" if self._switch_only else "")

    def _read_reports(self, now: float) -> None:
        process = self.process
        if process is None or process.stdout is None:
            return
        try:
            descriptor = process.stdout.fileno()
        except (OSError, ValueError):
            return
        try:
            while True:
                readable, _, _ = select.select([descriptor], [], [], 0)
                if not readable:
                    break
                chunk = os.read(descriptor, 4096)
                if not chunk:
                    self._handle_exit(process)
                    return
                self._buffer += chunk
                while b"\n" in self._buffer:
                    line, self._buffer = self._buffer.split(b"\n", 1)
                    self._accept_report(line, now)
                    if self.process is not process or self.error_code is not None:
                        # The process failed while a report was being parsed.
                        return
        except (OSError, ValueError) as error:
            self._fail(ErrorCode.RELAY_EXITED, f"relay pipe error: {error}")
            self._log.error("relay pipe error: %s", error)

    def _accept_report(self, line: bytes, now: float) -> None:
        text = line.strip()
        if not text:
            return
        try:
            payload = json.loads(text.decode("utf-8", "replace"))
        except ValueError:
            self._log.warning("ignoring malformed relay report: %r", text[:120])
            return
        if not isinstance(payload, dict):
            self._log.warning("ignoring non-object relay report: %r", text[:120])
            return
        if payload.get("protocol") != RELAY_PROTOCOL:
            self._log.warning(
                "ignoring relay report with protocol %r", payload.get("protocol")
            )
            return
        kind = payload.get("kind")
        if kind == "applied":
            request = payload.get("request")
            if type(request) is not int or request != self._request:
                return  # A previous command's receipt cannot confirm this mode.
            if self._switch_only and not (
                payload.get("tablet") is True and payload.get("error") is None
                and all(payload.get(field) is False for field in ("hardware", "physical", "input_disabled"))
            ):
                self.state = None
                return
            self.state = RelayState.from_message(payload)
            self.physical = self.state.physical
            serial = payload.get("touch_serial", 0)
            if (type(serial) is int and 0 < serial <= 0xffffffff
                    and (serial > self._touch_serial
                         or self._touch_serial == 0xffffffff and serial == 1)
                    and self._accepts_touch()
                    and (not self._touch_only or all(payload.get(field) is False for field in
                         ("tablet", "input_disabled", "hardware", "physical")))):
                self._touch_serial = serial
                # Keep tokens distinct when switching between relay processes.
                self._touch_token = self._touch_token % (2**63 - 1) + 1
                token = self._touch_token | (1 << 63) if self._touch_only else self._touch_token
                self.touch_activity = TouchActivity(token, now)
        elif kind == "physical":
            self.physical = bool(payload.get("present"))
        elif kind == "ready":
            self.physical = bool(payload.get("physical"))
            self._log.info("relay ready (physical=%s)", self.physical)
        elif kind == "released":
            self.state = None
            self._log.info("relay reported release (exit=%s)", payload.get("exit"))
        else:
            self._log.debug("ignoring relay report kind %r", kind)
            return
        self.last_report = now

    def _accepts_touch(self) -> bool:
        state = self.state
        if state is None or state.hardware or state.error:
            return False
        if self._touch_only:
            return not (state.input_disabled or state.tablet or state.physical)
        return self._command == b"1" and state.input_disabled

    def _check_report_timeout(self, now: float) -> None:
        if self.last_report is None or now - self.last_report > RELAY_REPORT_TIMEOUT_SECONDS:
            self._fail(
                ErrorCode.RELAY_HEARTBEAT,
                f"no relay report for {now - (self.last_report or now):.1f}s",
            )
            raise ActuatorError(
                self.error_code or ErrorCode.RELAY_HEARTBEAT, self.error_detail
            )

    def _heartbeat(self, now: float) -> None:
        process = self.process
        if process is None or process.stdin is None:
            return
        pending, self._wake_pending = self._wake_pending, None
        event = self.touch_activity
        if (pending is not None and event is not None and pending == event.serial
                and pending != self._wake_consumed and self._accepts_touch()
                and 0 <= now - event.observed_at <= TOUCH_WAKE_SECONDS):
            self._wake_consumed = pending
            try:
                process.stdin.write(b"w\n")
                process.stdin.flush()
            except (OSError, ValueError) as error:
                self._fail(ErrorCode.RELAY_EXITED, f"relay wake: {error}")
                return
        if self.last_sent is not None and now - self.last_sent < RELAY_HEARTBEAT_SECONDS:
            return
        try:
            process.stdin.write(self._command + b"\n")
            process.stdin.flush()
        except (OSError, ValueError) as error:
            self._fail(ErrorCode.RELAY_EXITED, f"relay stdin: {error}")
            self._log.error("cannot heartbeat relay: %s", error)
            return
        self.last_sent = now

    def request_wake(self, serial: int) -> None:
        # No I/O in the D-Bus callback. The next normal keep serializes the
        # request with mode commands and rechecks contact freshness.
        self._wake_pending = serial

    def _handle_exit(self, process: Any) -> None:
        if self.process is not process:
            return
        try:
            code = process.wait(timeout=0.2)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            code = None
        except (OSError, ValueError):  # pragma: no cover - defensive
            code = None
        self.state = None
        if self._switch_only and code == 0:
            # A native switch can appear between the service poll and the
            # relay's own scan. Let the next poll verify it without a fault.
            self.release()
            return
        # A signal bypasses cleanup. Release also checks the final return
        # code for failures while writing the last switch state.
        self._needs_recovery = not self._touch_only and (code is None or code < 0)
        self._fail(ErrorCode.RELAY_EXITED, f"relay exited with status {code}")
        self._log.error("relay exited unexpectedly with status %s", code)
        if self._switch_only and code == RELAY_EXIT_HARDWARE:
            raise SwitchScanError(ErrorCode.RELAY_EXITED, self.error_detail)

    # -- small helpers ---------------------------------------------------

    def _fail(self, code: str, detail: str | None) -> None:
        if self.error_code is None:
            self.error_code = code
            self.error_detail = detail

    def _fail_recovery(self, detail: str | None) -> None:
        """Surface an unsafe native-state recovery over an earlier relay error."""

        self.error_code = ErrorCode.NATIVE_RECOVERY
        self.error_detail = detail

    @staticmethod
    def _close_stdin(process: Any) -> None:
        stream = getattr(process, "stdin", None)
        if stream is None:
            return
        try:
            stream.close()
        except (OSError, ValueError):
            pass

    @staticmethod
    def _close_streams(process: Any) -> None:
        for name in ("stdin", "stdout", "stderr"):
            stream = getattr(process, name, None)
            if stream is None:
                continue
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    @staticmethod
    def _wait(process: Any, timeout: float) -> int:
        return process.wait(timeout=timeout)

    @staticmethod
    def _kill(process: Any) -> None:
        try:
            process.kill()
        except (OSError, ValueError):
            pass
