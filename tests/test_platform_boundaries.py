"""Exercise the shared transaction pipeline with only Python's standard library."""

import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace


class PlatformBoundaryTests(unittest.TestCase):
    def test_service_and_session_work_without_platform_adapters(self):
        result = subprocess.run(
            [sys.executable, "-S", str(Path(__file__).resolve())],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


def exercise_platform_boundaries(root):
    import time

    class BlockPlatformImports:
        def find_spec(self, name, path=None, target=None):
            if name == "gi" or name.startswith((
                "PyQt", "PySide", "panasonic_posture.linux", "panasonic_posture.windows",
            )):
                raise AssertionError(f"Unexpected platform import: {name}")

    sys.meta_path.insert(0, BlockPlatformImports())
    if hasattr(time, "CLOCK_BOOTTIME"):
        del time.CLOCK_BOOTTIME

    from panasonic_posture.controller import Controller
    from panasonic_posture.model import HardwareStatus, SensorReading, SensorInfo, DeviceInfo, Target
    from panasonic_posture.presentation import PosePresentation
    from panasonic_posture.service.engine import Engine
    from panasonic_posture.session.runtime import SessionRuntime
    from panasonic_posture.session.transaction import DisplayState
    from panasonic_posture.session.journal_store import Journal
    from panasonic_posture.frontend import actions, ports, state  # noqa: F401
    from panasonic_posture.tasks import InlineExecutor
    from panasonic_posture.service.ports import SessionOwner
    from test_engine import FakeActuator, INPUT_READY, HARDWARE, RelayState
    from test_display_transaction import Display

    now = 100.0
    hardware = False
    actuator = FakeActuator()
    actuator.keep_state = INPUT_READY
    actuator.follow_state = RelayState((HARDWARE,))
    engine = Engine(
        controller=Controller(),
        sensor=SimpleNamespace(
            reading=lambda: SensorReading((0, 0, -9.81), now),
            info=SensorInfo(ready=True, backend="test-sensor", device="panel"),
            sensor_error=None,
        ),
        actuator=actuator,
        presentation=PosePresentation(),
        settings=None,
        device=DeviceInfo(platform="test"),
        hardware_query=lambda: (hardware, HardwareStatus.OK),
        monotonic=lambda: now,
        executor=InlineExecutor(),
    )
    display = Display(DisplayState(("panel",), 0, False, True), Journal(root / "display.json"))
    owner = SessionOwner("test", "user/session")
    session = SessionRuntime(
        SimpleNamespace(
            get_state=lambda: engine.state,
            session_update=lambda *args: engine.session_update(*args, owner=owner),
        ),
        display,
        None,
        executor=InlineExecutor(),
    )

    assert engine.state.sensor_info.backend == "test-sensor"
    assert engine.state.sensor_source == "test-sensor"
    engine.set_mode("tent")
    engine.tick()
    assert engine.state.target.mode == "tent"
    assert engine.state.applied is None and not actuator.running
    session.tick(now)
    engine.tick()
    assert display.state.transform == 2 and display.state.lock is True
    assert actuator.running and engine.state.applied.mode == "tent"

    hardware = True
    engine.tick()
    session.tick(now)
    engine.tick()
    assert actuator.running and engine.state.applied.mode == "hardware"
    assert display.state.transform == 2 and display.state.lock is False

    now += 4
    engine.tick()
    assert engine.state.applied is None
    assert not actuator.running
    session.close()
    assert display.journal.load() is None
    engine.shutdown()

    # A per-output boolean lock must never be restored on a different panel.
    display.apply(Target(mode="tent", rotation=180))
    replacement = DisplayState(("different panel",), 2, True, True)
    display.state = replacement
    display.restore()
    assert display.state == replacement


if __name__ == "__main__":
    with TemporaryDirectory() as root:
        exercise_platform_boundaries(Path(root))
