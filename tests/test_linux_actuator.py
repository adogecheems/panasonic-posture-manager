"""Tests for :mod:`panasonic_posture.linux.service.actuator`.

A temporary fake relay executable is spawned for real, which exercises the
heartbeat/report/exit/recover protocol without root, /dev/uinput or a real
relay binary.
"""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests._test_support import require_linux

require_linux()

from panasonic_posture.linux.contracts.protocol import RELAY_HEARTBEAT_SECONDS, ErrorCode
from panasonic_posture.linux.service.actuator import (
    RECOVER_TIMEOUT_SECONDS,
    RELEASE_TIMEOUT_SECONDS,
    Actuator,
    ActuatorError,
    RelayState,
)
from panasonic_posture.model import Target

FAKE_RELAY = r'''#!/usr/bin/python3 -S
import json
import os
import signal
import sys

with open(os.environ["FAKE_RELAY_RECORD"], "a", encoding="utf-8") as stream:
    stream.write(json.dumps(sys.argv[1:]) + "\n")
if "--recover" in sys.argv:
    sys.exit(int(os.environ.get("FAKE_RELAY_RECOVER_EXIT", "0")))
if os.environ.get("FAKE_RELAY_MODE") == "sigkill":
    os.kill(os.getpid(), signal.SIGKILL)
for line in sys.stdin:
    print(json.dumps({
        "protocol": 4, "kind": "applied", "request": 1,
        "tablet": True, "input_disabled": "--switch-only" not in sys.argv,
        "hardware": False, "physical": False,
    }), flush=True)
sys.exit(int(os.environ.get("FAKE_RELAY_RELEASE_EXIT", "0")))
'''

PROFILE = SimpleNamespace(
    switch_name="Intel HID switches",
    keyboard_name="AT Translated Set 2 keyboard",
    touchpad_name="ELAN900C:00 04F3:2D5F Touchpad",
)
PROFILE_ARGS = [
    "--switch-name", PROFILE.switch_name,
    "--keyboard-name", PROFILE.keyboard_name,
    "--touchpad-name", PROFILE.touchpad_name,
]


class FakeRelayTestCase(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.record = root / "relay.log"
        self.script = root / "relay"
        self.script.write_text(FAKE_RELAY, encoding="utf-8")
        self.script.chmod(stat.S_IRWXU)
        self.enterContext(mock.patch.dict(
            os.environ, {"FAKE_RELAY_RECORD": str(self.record), "FAKE_RELAY_MODE": "normal"}
        ))

    def make(self):
        actuator = Actuator(PROFILE, executable=self.script, logger=mock.Mock())
        self.addCleanup(actuator.release)
        return actuator

    def record_entries(self):
        return [json.loads(line) for line in self.record.read_text(encoding="utf-8").splitlines()]

    def start_and_wait(self, actuator, *, switch_only=False):
        # Keep simulated lease time independent of child startup latency.
        keep = actuator.keep_switch if switch_only else actuator.keep
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            keep(0)
            if actuator.state is not None:
                return
            time.sleep(0.01)
        self.fail("relay state was never reported")


class RelayStateTests(unittest.TestCase):
    def test_hardware_fold_cannot_confirm_software_control(self):
        folded = RelayState(tablet=True, input_disabled=True, hardware=True, physical=True)
        self.assertFalse(folded.satisfies(Target(mode="tent", tablet=True, disable_internal_input=True)))
        self.assertTrue(folded.satisfies(Target(mode="hardware", tablet=True)))


class RelayPipeTestCase(unittest.TestCase):
    """Drive the relay protocol through the public heartbeat and a real report pipe."""

    def connect(self, *, touch_only=False, exit_code=0):
        reader, writer = os.pipe()
        output = self.enterContext(os.fdopen(reader, "rb"))
        self.reports = self.enterContext(os.fdopen(writer, "wb", buffering=0))
        self.commands = io.BytesIO()
        process = mock.Mock(stdin=self.commands, stdout=output, stderr=None)
        process.wait.return_value = exit_code
        process.poll.return_value = None
        self.runner = mock.Mock()
        actuator = Actuator(popen=mock.Mock(return_value=process), runner=self.runner, touch_only=touch_only)
        self.addCleanup(actuator.release)
        return actuator

    def report(self, **fields):
        payload = dict(protocol=4, kind="applied", request=1, tablet=True,
                       input_disabled=True, hardware=False, physical=False)
        self.reports.write((json.dumps(payload | fields) + "\n").encode())


class RelayCommandTests(RelayPipeTestCase):
    def test_mistyped_receipts_revoke_confirmation_and_cannot_back_a_wake(self):
        for fields in (dict(tablet="false"), dict(input_disabled=1), dict(hardware=0),
                       dict(physical=None), dict(error=True)):
            with self.subTest(fields=fields):
                actuator = self.connect()
                actuator.keep(0)
                self.report(touch_serial=1)
                actuator.keep(0.1)
                actuator.request_wake(actuator.touch_activity.serial)
                self.report(**fields)
                actuator.keep(0.2)
                self.assertIsNone(actuator.state)
                self.assertIsNone(actuator.touch_activity)
                self.assertEqual(actuator.last_report, 0.1)
                self.assertEqual(self.commands.getvalue(), b"1\n")
                self.report(error="input-grab-failed", input_disabled=False)
                actuator.keep(0.3)
                self.assertEqual(actuator.state.error, "input-grab-failed")

    def test_hardware_presence_requires_a_boolean(self):
        actuator = self.connect()
        actuator.follow_hardware(0)
        self.report(kind="ready", physical="false")
        self.report(kind="physical", present=1)
        self.report(hardware=True, physical="false")
        actuator.follow_hardware(0.1)
        self.assertIsNone(actuator.state)
        self.assertIsNone(actuator.physical)
        self.assertEqual(actuator.last_report, 0)
        self.report(kind="physical", present=False)
        actuator.follow_hardware(0.2)
        self.assertIs(actuator.physical, False)
        self.assertEqual(actuator.last_report, 0.2)

    def test_switch_only_requires_a_current_unambiguous_output_receipt(self):
        actuator = self.connect()
        self.assertFalse(actuator.keep_switch(0))
        for fields in (dict(request=0), dict(tablet=1), dict(tablet=False),
                       dict(input_disabled=True), dict(physical=True), dict(hardware=True),
                       dict(physical=None), dict(error="input-grab-failed")):
            with self.subTest(fields=fields):
                self.report(**({"input_disabled": False} | fields))
                self.assertFalse(actuator.keep_switch(0.1))
                self.assertEqual(actuator.last_report, 0)
        self.report(input_disabled=False)
        self.assertTrue(actuator.keep_switch(0.2))
        self.assertIsNone(actuator.touch_activity)
        self.assertEqual(self.commands.getvalue(), b"1\n")
        with self.assertRaises(ActuatorError):
            actuator.follow_hardware(0.3)
        actuator.release()
        self.assertNotIn("--switch-only", actuator.command())

    def test_switch_only_cannot_reuse_input_or_touch_processes(self):
        for touch in (True, False):
            with self.subTest(touch=touch):
                actuator = self.connect(touch_only=touch)
                actuator.keep(0)
                with self.assertRaises(ActuatorError):
                    actuator.keep_switch(0.1)
                self.assertNotIn("--switch-only", actuator.command())
                self.assertEqual(self.commands.getvalue(), b"0\n" if touch else b"1\n")

    def test_touch_observer_stays_restricted_after_retry(self):
        actuator = self.connect(touch_only=True, exit_code=-9)
        actuator.keep(0)
        actuator.retry()
        self.runner.assert_not_called()
        self.assertEqual(actuator.command()[1:], ["--touch-only"])
        with self.assertRaises(ActuatorError):
            actuator.keep_switch(0.1)
        self.assertIsNone(actuator.process)

    def test_switch_output_is_not_confirmed_after_a_failed_heartbeat(self):
        actuator = self.connect()
        actuator.keep_switch(0)
        self.report(input_disabled=False)
        self.assertTrue(actuator.keep_switch(0.1))
        self.commands.close()
        with self.assertRaises(ActuatorError) as caught:
            actuator.keep_switch(RELAY_HEARTBEAT_SECONDS)
        self.assertEqual(caught.exception.code, ErrorCode.RELAY_EXITED)

    def test_switch_only_recovers_only_an_unsafe_exit(self):
        for code, recover in ((3, False), (4, False), (8, True), (-9, True)):
            with self.subTest(code=code):
                actuator = self.connect(exit_code=code)
                self.runner.return_value = SimpleNamespace(returncode=0)
                actuator.keep_switch(0)
                self.reports.close()
                with self.assertRaises(ActuatorError):
                    actuator.keep_switch(0.1)
                actuator.release()
                self.assertEqual(self.runner.called, recover)
                if recover:
                    self.assertEqual(self.runner.call_args.args[0][1:], ["--recover"])

    def test_mode_switch_rejects_old_receipts_and_does_not_renew_on_them(self):
        actuator = self.connect()
        now = 10
        for request, action in enumerate((actuator.keep, actuator.follow_hardware, actuator.keep), 1):
            hardware = request == 2
            action(now)
            self.report(request=request - 1, hardware=not hardware)
            action(now + 0.1)
            self.assertIsNone(actuator.state)
            self.assertEqual(actuator.last_report, now)
            self.report(request=request, hardware=hardware, physical=True)
            now += 0.2
            action(now)
            self.assertEqual(actuator.state, RelayState(True, True, hardware, True))
        self.assertEqual(self.commands.getvalue(), b"1\n0\n1\n")

    def test_unanswered_heartbeats_expire_the_relay(self):
        actuator = self.connect()
        actuator.keep(0)
        actuator.keep(0.1)
        actuator.keep(RELAY_HEARTBEAT_SECONDS)
        self.assertEqual(self.commands.getvalue(), b"1\n1\n")
        with self.assertRaises(ActuatorError) as caught:
            actuator.keep(4)
        self.assertEqual(caught.exception.code, ErrorCode.RELAY_HEARTBEAT)
        self.assertEqual(actuator.error_code, ErrorCode.RELAY_HEARTBEAT)

    def test_malformed_reports_cannot_confirm_the_initial_hardware_command(self):
        actuator = self.connect()
        actuator.follow_hardware(0)
        self.reports.write(b"not json\n")
        self.report(protocol=1, hardware=True)
        actuator.follow_hardware(0.1)
        self.assertIsNone(actuator.state)
        self.report(hardware=True, physical=True)
        actuator.follow_hardware(0.2)
        self.assertEqual(self.commands.getvalue(), b"0\n")
        self.assertEqual(actuator.state, RelayState(True, True, True, True))

    def test_failed_start_blocks_takeover_until_retry(self):
        start = mock.Mock(side_effect=FileNotFoundError("missing relay"))
        actuator = Actuator(popen=start, logger=mock.Mock())
        for now in (0, 1):
            with self.assertRaises(ActuatorError) as caught:
                actuator.keep(now)
            self.assertEqual(caught.exception.code, ErrorCode.RELAY_START)
        start.assert_called_once()


class ActuatorReleaseTests(FakeRelayTestCase):
    def test_input_control_after_boot_output_requires_a_new_process_and_receipt(self):
        actuator = self.make()
        tent = Target(mode="tent", tablet=True, rotation=180, disable_internal_input=True)
        self.start_and_wait(actuator, switch_only=True)
        self.assertFalse(actuator.state.satisfies(tent))
        with self.assertRaises(ActuatorError):
            actuator.keep(0)
        actuator.release()

        # Both processes use command 1 and request 1. The first receipt must
        # disappear even when the new heartbeat carries the same byte.
        actuator.keep(0)
        self.assertIsNone(actuator.state)
        self.start_and_wait(actuator)
        self.assertTrue(actuator.state.satisfies(tent))
        actuator.release()
        self.assertEqual(self.record_entries(), [["--switch-only"], PROFILE_ARGS])

    def test_clean_release_relies_on_relay_cleanup(self) -> None:
        # The relay repairs the native switch itself on EOF; a second
        # ``--recover`` would re-create the virtual device and emit another
        # ON/final sequence (touch-mode flicker on every mode change).
        actuator = self.make()
        self.start_and_wait(actuator)
        actuator.release()
        self.assertIsNone(actuator.process)
        self.assertIsNone(actuator.state)
        self.assertIsNone(actuator.error_code)
        self.assertEqual(self.record_entries(), [PROFILE_ARGS])

    def test_failed_cleanup_blocks_takeover_until_recovery_succeeds(self):
        os.environ["FAKE_RELAY_RELEASE_EXIT"] = "8"
        os.environ["FAKE_RELAY_RECOVER_EXIT"] = "5"
        actuator = self.make()
        self.start_and_wait(actuator)
        actuator.retry()
        self.assertEqual(actuator.error_code, ErrorCode.NATIVE_RECOVERY)
        with self.assertRaises(ActuatorError):
            actuator.keep(0)
        os.environ["FAKE_RELAY_RECOVER_EXIT"] = "0"
        actuator.retry()
        self.assertIsNone(actuator.error_code)
        self.assertEqual(["--recover" in entry for entry in self.record_entries()],
                         [False, True, True])

    def test_signal_death_recovery_runs_on_next_release(self) -> None:
        os.environ["FAKE_RELAY_MODE"] = "sigkill"
        actuator = self.make()
        actuator.keep(0)
        actuator.process.wait(timeout=3)
        with self.assertRaises(ActuatorError) as caught:
            actuator.keep(0)
        self.assertEqual(caught.exception.code, ErrorCode.RELAY_EXITED)
        actuator.release()
        entries = self.record_entries()
        self.assertTrue(any("--recover" in entry for entry in entries))

    def test_release_bounds_unresponsive_relay(self) -> None:
        process = mock.Mock(stderr=None)
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("relay", RELEASE_TIMEOUT_SECONDS), 0]
        runner = mock.Mock(
            return_value=SimpleNamespace(returncode=0)
        )
        actuator = Actuator(
            PROFILE,
            executable=self.script,
            logger=mock.Mock(),
            popen=lambda *args, **kwargs: process,
            runner=runner,
        )
        self.addCleanup(actuator.release)
        actuator.keep(0)
        actuator.release()
        process.kill.assert_called_once_with()
        self.assertIsNone(actuator.process)
        # Both mandatory waits are bounded well below the 3 s software lease.
        for call in process.wait.call_args_list:
            self.assertLessEqual(call.kwargs["timeout"], 1.5)
        recover_argv = runner.call_args.args[0]
        self.assertIn("--recover", recover_argv)
        self.assertEqual(runner.call_args.kwargs["timeout"], RECOVER_TIMEOUT_SECONDS)


if __name__ == "__main__":
    unittest.main()
