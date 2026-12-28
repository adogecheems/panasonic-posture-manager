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
    ENV_RELAY,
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
import select
import signal
import sys

record = os.environ.get("FAKE_RELAY_RECORD")
mode = os.environ.get("FAKE_RELAY_MODE", "normal")
arguments = sys.argv[1:]
if record:
    with open(record, "a", encoding="utf-8") as stream:
        stream.write(json.dumps({"argv": arguments, "mode": mode}) + "\n")
if "--recover" in arguments:
    sys.exit(int(os.environ.get("FAKE_RELAY_RECOVER_EXIT", "0")))


def emit(payload):
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


if mode == "exit":
    sys.exit(3)

emit({"protocol": 4, "kind": "ready", "physical": True})
if mode == "sigkill":
    os.kill(os.getpid(), signal.SIGKILL)
if mode == "garbage":
    sys.stdout.write("this is not json\n")
    sys.stdout.write(json.dumps({"protocol": 1, "kind": "applied"}) + "\n")
    sys.stdout.flush()
applied = {
    "protocol": 4,
    "kind": "applied",
    "hardware": False,
    "tablet": True,
    "input_disabled": True,
    "physical": True,
    "error": None,
}
stdin = sys.stdin.fileno()
command = None
request = 0
while True:
    readable, _, _ = select.select([stdin], [], [], 0.2)
    if not readable:
        continue
    data = os.read(stdin, 64)
    if not data:
        code = int(os.environ.get("FAKE_RELAY_RELEASE_EXIT", "0"))
        emit({"protocol": 4, "kind": "released", "exit": code})
        sys.exit(code)
    if mode == "silent":
        continue
    for byte in data:
        if byte in (ord('0'), ord('1')) and byte != command:
            command = byte
            request += 1
    applied['request'] = request
    applied['hardware'] = command == ord('0')
    applied['input_disabled'] = True  # Both software ON and physical ON disable inputs.
    emit(applied)
'''

PROFILE = SimpleNamespace(
    switch_name="Intel HID switches",
    keyboard_name="AT Translated Set 2 keyboard",
    touchpad_name="ELAN900C:00 04F3:2D5F Touchpad",
)


def wait_for(predicate, timeout: float = 3.0, interval: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class FixedClock:
    def __init__(self, value: float = 100.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


class FakeRelayTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)
        self.record = self.root / "relay.log"
        self.script = self.root / "relay"
        self.script.write_text(FAKE_RELAY, encoding="utf-8")
        self.script.chmod(stat.S_IRWXU)
        environment = mock.patch.dict(
            os.environ,
            {"FAKE_RELAY_RECORD": str(self.record), "FAKE_RELAY_MODE": "normal"},
        )
        environment.start()
        self.addCleanup(environment.stop)
        self.clock = FixedClock()
        self.actuators: list[Actuator] = []

    def tearDown(self) -> None:
        for actuator in self.actuators:
            actuator.release()

    def make(self, *, profile: object = PROFILE) -> Actuator:
        actuator = Actuator(
            profile,
            executable=self.script,
            monotonic=self.clock,
            logger=mock.Mock(),
        )
        self.actuators.append(actuator)
        return actuator

    def record_entries(self) -> list[dict]:
        if not self.record.exists():
            return []
        return [
            json.loads(line)
            for line in self.record.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def start_and_wait(self, actuator: Actuator) -> None:
        def received():
            # Keep simulated lease time independent of child startup latency.
            actuator.keep(self.clock())
            return actuator.state is not None

        self.assertTrue(wait_for(received), "relay state was never reported")


class CommandTests(unittest.TestCase):
    def test_profile_arguments_and_recover(self) -> None:
        actuator = Actuator(PROFILE, executable="/opt/relay")
        self.assertEqual(
            actuator.command(),
            [
                "/opt/relay",
                "--switch-name",
                "Intel HID switches",
                "--keyboard-name",
                "AT Translated Set 2 keyboard",
                "--touchpad-name",
                "ELAN900C:00 04F3:2D5F Touchpad",
            ],
        )
        self.assertEqual(actuator.command(recover=True)[-1], "--recover")

    def test_generic_profile_has_no_name_arguments(self) -> None:
        actuator = Actuator(
            SimpleNamespace(switch_name=None, keyboard_name=None, touchpad_name=None),
            executable="/opt/relay",
        )
        self.assertEqual(actuator.command(), ["/opt/relay"])

    def test_explicit_executable_overrides_environment(self):
        env = {ENV_RELAY: "/custom/relay"}
        self.assertEqual(Actuator(environ=env).command()[0], "/custom/relay")
        self.assertEqual(Actuator(executable="/opt/relay", environ=env).command()[0], "/opt/relay")


class RelayStateTests(unittest.TestCase):
    def test_hardware_fold_cannot_confirm_software_control(self):
        folded = RelayState(tablet=True, input_disabled=True, hardware=True, physical=True)
        self.assertFalse(folded.satisfies(Target(mode="tent", tablet=True, disable_internal_input=True)))
        self.assertTrue(folded.satisfies(Target(mode="hardware", tablet=True)))

    def test_only_text_errors_are_reported(self):
        self.assertEqual(RelayState.from_message({"error": "input-grab-failed"}).error, "input-grab-failed")
        self.assertIsNone(RelayState.from_message({"error": 5}).error)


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


class ActuatorLifecycleTests(FakeRelayTestCase):
    def test_hardware_monitor_can_start_with_hardware_command(self):
        actuator = self.make()
        actuator.follow_hardware(self.clock.value)

        def received():
            actuator.follow_hardware(self.clock.value)
            return actuator.state is not None

        self.assertTrue(wait_for(received))
        self.assertEqual(actuator.state, RelayState(True, True, True, True))

    def test_heartbeat_is_rate_limited(self) -> None:
        actuator = self.make()
        self.start_and_wait(actuator)
        self.assertEqual(actuator.state, RelayState(True, True, False, True))
        sent = actuator.last_sent
        self.assertIsNotNone(sent)
        self.assertEqual(sent, self.clock.value)
        self.clock.value += 0.1
        actuator.keep(self.clock.value)
        self.assertEqual(actuator.last_sent, sent)
        self.clock.value += RELAY_HEARTBEAT_SECONDS
        actuator.keep(self.clock.value)
        self.assertGreater(actuator.last_sent, sent)

    def test_report_timeout_raises_and_sets_error(self) -> None:
        os.environ["FAKE_RELAY_MODE"] = "silent"
        actuator = self.make()
        actuator.keep(self.clock.value)
        self.clock.value += 1.0
        actuator.keep(self.clock.value)
        self.clock.value += 3.0
        with self.assertRaises(ActuatorError) as caught:
            actuator.keep(self.clock.value)
        self.assertEqual(caught.exception.code, ErrorCode.RELAY_HEARTBEAT)
        self.assertEqual(actuator.error_code, ErrorCode.RELAY_HEARTBEAT)
        with self.assertRaises(ActuatorError):
            actuator.keep(self.clock.value)

    def test_unexpected_exit_sets_relay_exited_error(self) -> None:
        os.environ["FAKE_RELAY_MODE"] = "exit"
        actuator = self.make()
        actuator.keep(self.clock.value)
        self.assertTrue(
            wait_for(lambda: actuator.process is not None and actuator.process.poll() is not None),
            "fake relay did not exit",
        )
        self.clock.value += 0.1
        with self.assertRaises(ActuatorError) as caught:
            actuator.keep(self.clock.value)
        self.assertEqual(caught.exception.code, ErrorCode.RELAY_EXITED)
        self.assertIn("status 3", actuator.error_detail or "")
        os.environ["FAKE_RELAY_MODE"] = "normal"
        actuator.retry()
        self.assertIsNone(actuator.error_code)
        self.start_and_wait(actuator)

    def test_start_failure_sets_stable_error(self) -> None:
        actuator = Actuator(
            PROFILE,
            executable=self.root / "does-not-exist",
            monotonic=self.clock,
            logger=mock.Mock(),
        )
        self.actuators.append(actuator)
        with self.assertRaises(ActuatorError) as caught:
            actuator.keep(self.clock.value)
        self.assertEqual(caught.exception.code, ErrorCode.RELAY_START)
        self.assertEqual(actuator.error_code, ErrorCode.RELAY_START)
        with self.assertRaises(ActuatorError):
            actuator.keep(self.clock.value)

    def test_malformed_and_wrong_protocol_reports_are_ignored(self) -> None:
        os.environ["FAKE_RELAY_MODE"] = "garbage"
        actuator = self.make()
        self.start_and_wait(actuator)
        self.assertIsNone(actuator.error_code)
        self.assertEqual(actuator.state, RelayState(True, True, False, True, None))


class ActuatorReleaseTests(FakeRelayTestCase):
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
        entries = self.record_entries()
        self.assertEqual(len(entries), 1)
        self.assertNotIn("--recover", entries[0]["argv"])
        self.assertEqual(entries[0]["argv"][0], "--switch-name")

    def test_failed_cleanup_blocks_takeover_until_recovery_succeeds(self):
        os.environ["FAKE_RELAY_RELEASE_EXIT"] = "8"
        os.environ["FAKE_RELAY_RECOVER_EXIT"] = "5"
        actuator = self.make()
        self.start_and_wait(actuator)
        actuator.retry()
        self.assertEqual(actuator.error_code, ErrorCode.NATIVE_RECOVERY)
        with self.assertRaises(ActuatorError):
            actuator.keep(self.clock())
        os.environ["FAKE_RELAY_RECOVER_EXIT"] = "0"
        actuator.retry()
        self.assertIsNone(actuator.error_code)
        self.assertEqual(["--recover" in entry["argv"] for entry in self.record_entries()],
                         [False, True, True])

    def test_signal_death_recovery_runs_on_next_release(self) -> None:
        os.environ["FAKE_RELAY_MODE"] = "sigkill"
        actuator = self.make()
        actuator.keep(self.clock())
        actuator.process.wait(timeout=3)
        with self.assertRaises(ActuatorError) as caught:
            actuator.keep(self.clock())
        self.assertEqual(caught.exception.code, ErrorCode.RELAY_EXITED)
        actuator.release()
        entries = self.record_entries()
        self.assertTrue(any("--recover" in entry["argv"] for entry in entries))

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
            monotonic=self.clock,
            logger=mock.Mock(),
            popen=lambda *args, **kwargs: process,
            runner=runner,
        )
        self.actuators.append(actuator)
        actuator.keep(self.clock.value)
        started = time.monotonic()
        actuator.release()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.2)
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
