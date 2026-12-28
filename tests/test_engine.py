"""Engine transactions with controlled hardware, persistence and clocks."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, replace
import unittest
from concurrent.futures import Executor, Future
from types import SimpleNamespace
from unittest import mock

from panasonic_posture.model import (
    DeviceInfo,
    SensorInfo,
    HardwareStatus,
    Mode,
    Pose,
    SensorReading,
    Target,
)
from panasonic_posture.contracts import ErrorCode, LEASE_SECONDS
from panasonic_posture.controller import Controller
from panasonic_posture.presentation import PosePresentation
from panasonic_posture.service.callbacks import guard
from panasonic_posture.service.engine import Engine, ServiceError
from panasonic_posture.tasks import InlineExecutor
from panasonic_posture.service.ports import (
    ActuatorError,
    SessionOwner,
    Settings,
)
from panasonic_posture.session.runtime import SessionRuntime

LAPTOP = Target(mode="laptop", tablet=False, rotation=0, disable_internal_input=False)
TENT = Target(mode="tent", tablet=True, rotation=180, disable_internal_input=True)
STAND = Target(mode="stand", tablet=True, rotation=0, disable_internal_input=True)
HARDWARE = Target(mode="hardware", tablet=True, rotation=None, disable_internal_input=False)


@dataclass(frozen=True)
class RelayState:
    """A platform receipt states which targets the actuator has confirmed."""

    confirmed: tuple[Target, ...] = ()
    error: str | None = None

    def satisfies(self, target: Target) -> bool:
        return self.error is None and target in self.confirmed


INPUT_READY = RelayState((TENT, STAND))


@dataclass
class FakeClock:
    value: float

    def __call__(self) -> float:
        return self.value


class DeferredExecutor(Executor):
    """Hold submitted work so tests can observe the non-blocking tick."""

    def __init__(self) -> None:
        self.calls = []

    def submit(self, fn, /, *args, **kwargs):
        future = Future()
        self.calls.append((future, fn, args, kwargs))
        return future

    def run_next(self) -> None:
        future, fn, args, kwargs = self.calls.pop(0)
        try:
            future.set_result(fn(*args, **kwargs))
        except BaseException as error:
            future.set_exception(error)

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        del wait, cancel_futures


class TargetController(Controller):
    """Drive actuator tests with explicit targets while keeping real receipts and resets."""

    posture_pending = False
    update_error = None

    def update(self, now, reading, hardware):
        if self.update_error:
            raise self.update_error
        self.hardware = hardware
        self.last_reading = reading
        return self.generation, self.target


class FakeSensor:
    def __init__(self) -> None:
        self.sample = SensorReading()
        self.sensor_error: str | None = None
        self.reading_error: Exception | None = None
        self.prefer_shared_calls: list[bool] = []
        self.started = 0

    @property
    def info(self):
        return SensorInfo(ready=self.sample.valid, backend=self.sample.source,
                          error=self.sensor_error)

    def start(self) -> None:
        self.started += 1

    def reading(self) -> SensorReading:
        if self.reading_error is not None:
            raise self.reading_error
        return self.sample

    def set_prefer_shared(self, value: bool) -> None:
        self.prefer_shared_calls.append(value)


class FakeActuator:
    def __init__(self) -> None:
        self.running = False
        self.state: RelayState | None = None
        self.error_code: str | None = None
        self.error_detail: str | None = None
        self.calls: list[str] = []
        self.keep_state: RelayState | None = None
        self.keep_error: ActuatorError | None = None
        self.release_hook = None
        self.follow_state = None

    def follow_hardware(self, now) -> None:
        self.calls.append("follow_hardware")
        if self.keep_error is not None:
            raise self.keep_error
        self.running = True
        self.state = self.follow_state

    def keep(self, now) -> None:
        self.calls.append("keep")
        if self.keep_error is not None:
            raise self.keep_error
        self.running = True
        if self.keep_state is not None:
            self.state = self.keep_state

    def release(self) -> None:
        self.calls.append("release")
        if self.release_hook is not None:
            self.release_hook()
        self.running = False
        self.state = None

    def retry(self) -> None:
        self.calls.append("retry")
        self.error_code = None
        self.error_detail = None
        self.running = False
        self.state = None


class FakeSettings:
    def __init__(
        self,
        tent_prompt: bool = True,
        stand_prompt: bool = False,
        tent_enabled: bool = True,
    ) -> None:
        self.value = Settings(
            tent_enabled=tent_enabled,
            tent_prompt=tent_prompt,
            stand_prompt=stand_prompt,
        )
        self.saved: list[Settings] = []
        self.fail = False
        self.load_error: Exception | None = None

    def load(self) -> Settings:
        if self.load_error is not None:
            raise self.load_error
        return self.value

    def save(self, settings: Settings) -> None:
        if self.fail:
            raise OSError("disk full")
        self.saved.append(settings)
        self.value = settings


def validated_profile() -> DeviceInfo:
    return DeviceInfo(support_tier="validated", id="cfqv8", product="CFQV8",
                      vendor="Panasonic Corporation", platform="linux")


class EngineTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.mono = FakeClock(100.0)
        self.boot = FakeClock(1000.0)
        self.profile = validated_profile()
        self.controller = TargetController()
        self.sensor = FakeSensor()
        self.actuator = FakeActuator()
        self.settings = FakeSettings()
        self.listener = mock.Mock()
        self.hardware = False
        self.hardware_status = HardwareStatus.OK
        self.hardware_error: Exception | None = None
        self.hardware_queries = 0

    def query(self):
        self.hardware_queries += 1
        if self.hardware_error is not None:
            raise self.hardware_error
        return self.hardware, self.hardware_status

    def make(self, **overrides) -> Engine:
        kwargs = dict(
            controller=self.controller,
            sensor=self.sensor,
            actuator=self.actuator,
            presentation=PosePresentation(),
            settings=self.settings,
            device=self.profile,
            hardware_query=self.query,
            instance="0123456789abcdef",
            development=False,
            stale_seconds=2.0,
            monotonic=self.mono,
            clock=self.boot,
            on_state=self.listener,
            logger=mock.Mock(),
            executor=InlineExecutor(),
        )
        kwargs.update(overrides)
        return Engine(**kwargs)

    def tick(self, engine: Engine, now: float | None = None) -> None:
        if now is not None:
            self.mono.value = now
        engine.tick(self.mono.value)

    def lease(self, engine: Engine, *, generation: int | None = None, ready: bool = True,
              code: str | None = None, detail: str | None = None) -> bool:
        return engine.session_update(
            self.controller.generation if generation is None else generation,
            ready,
            code,
            detail,
            SessionOwner("linux-uid", "1000"),
        )

    def settle(self, engine, vector):
        for _ in range(20):
            self.boot.value += 0.1
            self.sensor.sample = SensorReading(vector, self.boot.value, "iio")
            self.tick(engine)


class SessionContextTests(EngineTestCase):
    def test_only_live_owner_can_skip_the_prompt_on_wake(self):
        owner = SessionOwner("session", "one")
        for wake in ("continued", "stale", "expired", "new-owner"):
            with self.subTest(wake=wake):
                self.setUp()
                self.controller = Controller()
                engine = self.make()
                self.settle(engine, (0., 0., -9.81))
                generation = engine.state.generation
                requested = generation - 1 if wake == "stale" else generation
                accepted = engine.session_update(requested, True, "", "", owner, unattended=True)
                self.assertEqual(accepted, wake != "stale")
                if wake in ("expired", "new-owner"):
                    self.mono.value += LEASE_SECONDS
                next_owner = SessionOwner("session", "two") if wake == "new-owner" else owner
                self.assertTrue(engine.session_update(generation, True, "", "", next_owner))
                self.settle(engine, (0., -9.81, 0.))
                if wake == "continued":
                    self.assertEqual(engine.state.target, TENT)
                    self.assertIsNone(engine.state.pending_prompt)
                else:
                    self.assertEqual(engine.state.target, LAPTOP)
                    self.assertEqual(engine.state.pending_prompt, "tent")


class StateSnapshotTests(EngineTestCase):
    def test_publication_only_notifies_on_wire_changes_and_reads_do_not_poll(self):
        engine = self.make()
        self.tick(engine)
        queries = self.hardware_queries
        original = engine.state_json()
        self.assertEqual(self.hardware_queries, queries)
        self.listener.reset_mock()
        self.sensor.sample = SensorReading((0., 0., -9.81), self.boot.value)
        self.tick(engine)
        self.assertTrue(engine.state.sensor_info.ready)
        self.assertEqual(engine.state_json(), original)
        self.listener.assert_not_called()
        self.hardware = True
        self.tick(engine)
        self.assertTrue(engine.state.hardware)
        self.assertEqual(json.loads(engine.state_json()), engine.state.to_dict())
        self.listener.assert_called_once_with(engine.state)

    def test_posture_wait_is_not_published_without_healthy_service_evidence(self):
        engine = self.make()
        self.controller.posture_pending = True
        self.sensor.sample = SensorReading((0.0, 0.0, -9.81), self.boot.value, "sysfs")
        self.lease(engine)
        self.tick(engine)
        self.assertTrue(engine.state.posture_pending)
        self.sensor.sensor_error = "lost sensor"
        self.tick(engine)
        self.assertFalse(engine.state.posture_pending)
        self.sensor.sensor_error = None
        self.controller.error_code = ErrorCode.RELAY_INPUT
        self.tick(engine)
        self.assertFalse(engine.state.posture_pending)
        self.controller.error_code = None
        self.mono.value += 10.0
        self.tick(engine)
        self.assertFalse(engine.state.posture_pending)

    def test_presentation_or_listener_failure_does_not_block_hardware_changes(self):
        for source in ("presentation", "listener"):
            with self.subTest(source=source):
                self.setUp()
                presentation = mock.Mock(wraps=PosePresentation())
                callback = presentation.update if source == "presentation" else self.listener
                callback.side_effect = RuntimeError("callback failed")
                engine = self.make(presentation=presentation)
                self.tick(engine)
                self.hardware = True
                self.tick(engine)
                self.assertTrue(engine.state.hardware)
                self.assertIsNone(engine.state.error_code)

    def test_development_backend_disables_actuator(self) -> None:
        engine = self.make(development=True)
        self.tick(engine)
        self.assertEqual(engine.state.backend.value, "development")
        self.assertEqual(self.actuator.calls, [])
        self.assertTrue(engine.set_mode("tent"))
        self.assertTrue(engine.retry())
        self.lease(engine)
        self.controller.target = TENT
        self.tick(engine)
        self.assertEqual(self.actuator.calls, [])

    def test_unsupported_model_is_gated(self) -> None:
        self.profile = replace(self.profile, support_tier="unsupported")
        engine = self.make()
        self.controller.target = TENT
        self.lease(engine)
        self.tick(engine)
        state = engine.state
        self.assertFalse(state.supported)
        self.assertEqual(state.backend.value, "unsupported")
        self.assertEqual(state.target, Target(mode="unavailable"))
        self.assertIsNone(state.pending_notification)
        self.assertEqual(self.actuator.calls, [])
        for action, args in ((engine.set_mode, ("tent",)), (engine.confirm_tent, (1,)), (engine.retry, ())):
            with self.subTest(method=action.__name__), self.assertRaises(ServiceError) as caught:
                action(*args)
            self.assertEqual(caught.exception.code, ErrorCode.UNSUPPORTED_MODEL)

    def test_compatible_support_does_not_depend_on_the_vendor(self) -> None:
        profile = validated_profile()
        profile = replace(profile, support_tier="compatible", id="generic",
                          vendor="Another Vendor", product="Convertible-1")
        engine = self.make(device=profile)
        self.tick(engine)
        self.assertTrue(engine.state.supported)
        self.assertEqual(engine.state.support_tier, "compatible")
        self.assertEqual(engine.state.backend.value, "ready")

    def test_settings_load_failure_keeps_defaults(self) -> None:
        self.settings.load_error = OSError("cannot read")
        engine = self.make()
        self.assertTrue(engine.state.tent_prompt)


class HardwareDebounceTests(EngineTestCase):
    def test_uncertain_switch_cannot_authorize_a_new_input_takeover(self) -> None:
        engine = self.make()
        self.tick(engine, now=100.0)
        self.controller.target = TENT
        self.lease(engine)
        self.hardware = None
        self.hardware_status = HardwareStatus.READ_ERROR
        self.actuator.keep_state = INPUT_READY
        self.tick(engine, now=100.1)
        self.assertNotIn("keep", self.actuator.calls)
        self.assertIsNone(engine.state.applied)

    def test_hardware_query_exception_degrades_to_unknown(self) -> None:
        engine = self.make()
        self.hardware_error = OSError("sysfs broken")
        self.tick(engine)
        self.assertIsNone(engine.state.hardware)
        self.assertEqual(engine.state.hardware_status.value, "read_error")
        self.assertIsNone(engine.state.error_code)
        self.hardware_error = None
        self.hardware = False
        self.tick(engine)
        self.assertIs(engine.state.hardware, False)

    def test_manual_takeover_uses_shared_sensor_until_laptop_returns(self):
        self.controller = Controller()
        engine = self.make()
        self.settle(engine, (0., 0., -9.81))
        self.assertTrue(engine.set_mode("tent"))
        self.tick(engine)
        self.assertEqual(self.sensor.prefer_shared_calls, [False, True])
        self.assertTrue(engine.set_mode("laptop"))
        self.tick(engine)
        self.assertEqual(self.sensor.prefer_shared_calls, [False, True, False])

    def test_hardware_handoff_keeps_source_until_laptop_or_sensor_loss(self) -> None:
        for sensor_lost in (False, True):
            with self.subTest(sensor_lost=sensor_lost):
                self.setUp()
                self.controller = Controller()
                engine = self.make()
                self.hardware = True
                self.sensor.sample = SensorReading(
                    (0.0, 0.0, 9.81), self.boot.value, "sysfs"
                )
                self.tick(engine)
                self.lease(engine)
                self.hardware = False
                self.tick(engine)
                self.assertTrue(engine.state.posture_pending)
                self.assertEqual(self.sensor.prefer_shared_calls, [True])
                self.assertFalse(self.actuator.running)
                self.assertIsNone(engine.state.applied)
                if sensor_lost:
                    self.boot.value += self.controller.config.stale_seconds + 0.1
                    self.sensor.sample = SensorReading()
                    self.tick(engine)
                    self.assertEqual(engine.state.target, Target())
                else:
                    for _ in range(10):
                        self.boot.value += 0.1
                        self.sensor.sample = SensorReading(
                            (0.0, 0.0, -9.81), self.boot.value, "sysfs"
                        )
                        self.tick(engine)
                    self.assertEqual(engine.state.target, LAPTOP)
                self.assertFalse(engine.state.posture_pending)
                self.assertEqual(self.sensor.prefer_shared_calls, [True, False])


class HardwareRelayHandoffTests(EngineTestCase):
    def start_hardware(self):
        self.hardware = True
        self.controller.target = HARDWARE
        self.controller.policy.fresh = True
        self.actuator.running = True
        self.actuator.follow_state = RelayState((HARDWARE,))
        engine = self.make()
        self.lease(engine)
        self.tick(engine)
        self.assertEqual(self.actuator.calls, ["follow_hardware"])
        self.assertEqual(engine.state.applied, HARDWARE)
        return engine

    def leave_hardware(self, engine):
        self.hardware = False
        self.controller.generation += 1
        self.controller.applied = None
        self.controller.target = Target()
        self.controller.posture_pending = True
        self.actuator.follow_state = RelayState()
        self.lease(engine, ready=False)
        self.tick(engine, 100.1)

    def test_first_physical_switch_keeps_bridge_before_display_ack(self):
        self.hardware = True
        self.controller.target = HARDWARE
        self.controller.policy.fresh = True
        self.actuator.running = True
        self.actuator.state = INPUT_READY
        engine = self.make()
        self.lease(engine, ready=False)
        self.tick(engine)
        self.assertEqual(self.actuator.calls, ["follow_hardware"])
        self.assertIsNone(engine.state.applied)

    def test_native_tablet_without_existing_software_bridge_stays_native(self):
        self.hardware = True
        self.controller.target = HARDWARE
        self.controller.policy.fresh = True
        engine = self.make()
        self.lease(engine)
        self.tick(engine)
        self.assertEqual(self.actuator.calls, ["release"])
        self.assertEqual(engine.state.applied, HARDWARE)

    def test_hardware_wait_tent_has_no_release_or_premature_input_grab(self):
        engine = self.start_hardware()
        self.leave_hardware(engine)
        self.assertIsNone(engine.state.applied)
        self.controller.target = TENT
        self.controller.posture_pending = False
        self.controller.generation += 1
        self.tick(engine, 100.2)
        self.assertEqual(self.actuator.calls, ["follow_hardware"] * 3)
        self.assertIsNone(engine.state.applied)
        self.actuator.keep_state = INPUT_READY
        self.lease(engine)
        self.tick(engine, 100.3)
        self.assertEqual(self.actuator.calls[-1], "keep")
        self.assertEqual(engine.state.applied, TENT)

    def test_deadline_is_not_extended_by_heartbeats(self):
        engine = self.start_hardware()
        self.leave_hardware(engine)
        for now in (101.0, 102.0, 102.1, 102.2):
            self.lease(engine, ready=False)
            self.tick(engine, now)
        self.assertEqual(self.actuator.calls.count("release"), 1)
        self.assertFalse(self.actuator.running)
        self.assertIsNone(engine.state.applied)

    def test_handoff_releases_on_fault_unknown_sensor_loss_or_laptop(self):
        for failure in ("lease", "display", "sensor", "sensor_error", "hardware", "laptop", "backend"):
            with self.subTest(failure=failure):
                self.setUp()
                engine = self.start_hardware()
                self.leave_hardware(engine)
                if failure == "lease":
                    engine.agent_seen = 0.0
                elif failure == "display":
                    self.lease(engine, ready=False, code=ErrorCode.DISPLAY_LOCK)
                elif failure == "sensor":
                    self.controller.policy.fresh = False
                elif failure == "sensor_error":
                    self.sensor.sensor_error = "read failed"
                elif failure == "hardware":
                    self.hardware = None
                    self.hardware_status = HardwareStatus.READ_ERROR
                elif failure == "laptop":
                    self.controller.target = LAPTOP
                else:
                    self.actuator.keep_error = ActuatorError(ErrorCode.RELAY_EXITED)
                self.tick(engine, 100.2)
                self.assertIn("release", self.actuator.calls)
                self.assertFalse(self.actuator.running)
                self.assertIsNone(engine.state.applied)

    def test_suspend_forgets_bridge_before_native_resume(self):
        engine = self.start_hardware()
        engine.sleep_event(True)
        engine.sleep_event(False)
        self.controller.target = HARDWARE
        self.controller.policy.fresh = True
        self.lease(engine)
        self.tick(engine)
        self.assertEqual(self.actuator.calls.count("follow_hardware"), 1)
        self.assertFalse(self.actuator.running)


class ActuatorTransactionTests(EngineTestCase):
    def test_only_a_matching_input_receipt_keeps_the_target_applied(self):
        engine = self.make()
        self.controller.target = TENT
        self.lease(engine)
        for receipt, applied in ((RelayState(), None), (INPUT_READY, TENT), (RelayState(), None)):
            self.actuator.keep_state = receipt
            self.tick(engine)
            self.assertTrue(self.actuator.running)
            self.assertIsNone(engine.state.error_code)
            self.assertEqual(engine.state.applied, applied)

    def test_no_ack_without_session_lease(self) -> None:
        engine = self.make()
        self.controller.target = TENT
        self.actuator.keep_state = INPUT_READY
        self.tick(engine)
        self.assertNotIn("keep", self.actuator.calls)
        self.assertIn("release", self.actuator.calls)
        self.assertIsNone(engine.state.applied)

    def test_display_error_from_agent_is_reported_and_releases(self) -> None:
        engine = self.make()
        self.controller.target = TENT
        self.lease(engine, ready=False, code=ErrorCode.DISPLAY_TRANSFORM, detail="x")
        self.tick(engine)
        self.assertIn("release", self.actuator.calls)
        self.assertIsNone(engine.state.applied)
        self.assertEqual(engine.state.error_code, ErrorCode.DISPLAY_TRANSFORM)
        self.assertEqual(engine.state.error_detail, "x")
        self.assertEqual(engine.state.backend.value, "error")
        self.assertTrue(engine.state.session_connected)

    def test_input_grab_failure_requires_a_fresh_ready_report(self):
        for expired in (True, False):
            with self.subTest(expired=expired):
                self.setUp()
                engine = self.make()
                self.controller.target = TENT
                self.lease(engine)
                self.actuator.keep_state = RelayState(error="input-grab-failed")
                self.tick(engine)
                self.assertEqual(engine.state.error_code, ErrorCode.RELAY_INPUT)
                self.lease(engine, ready=False)
                if expired:
                    self.mono.value += LEASE_SECONDS
                self.actuator.keep_state = INPUT_READY
                self.tick(engine)
                self.assertIsNone(engine.state.error_code)
                self.assertIsNone(engine.state.applied)
                # A live session can retain the bridge during display recovery.
                self.assertEqual(self.actuator.running, not expired)
                self.lease(engine, ready=False)
                self.tick(engine)
                self.assertEqual(self.actuator.running, not expired)
                self.assertIsNone(engine.state.applied)
                self.lease(engine)
                self.tick(engine)
                self.assertEqual(engine.state.applied, TENT)

    def test_failed_keep_releases_asynchronously_and_publishes_error(self) -> None:
        executor = DeferredExecutor()
        engine = self.make(executor=executor)
        self.controller.target = TENT
        self.actuator.keep_state = INPUT_READY
        self.lease(engine)
        self.tick(engine)
        self.assertEqual(engine.state.applied, TENT)

        self.actuator.keep_error = ActuatorError(ErrorCode.RELAY_HEARTBEAT, "no reports")
        self.tick(engine)
        self.assertEqual(self.actuator.calls, ["keep", "keep"])
        self.assertEqual(len(executor.calls), 1)
        self.assertEqual(engine.state.error_code, ErrorCode.RELAY_HEARTBEAT)
        self.assertIsNone(engine.state.applied)

        self.tick(engine)
        self.assertEqual(self.actuator.calls, ["keep", "keep"])
        self.assertEqual(len(executor.calls), 1)
        self.lease(engine, ready=False)
        self.tick(engine)
        self.assertTrue(engine.state.session_connected)
        executor.run_next()
        self.tick(engine)
        self.assertEqual(self.actuator.calls, ["keep", "keep", "release"])
        self.assertEqual(engine.state.error_code, ErrorCode.RELAY_HEARTBEAT)
        self.assertIsNone(engine.state.applied)

    def test_failed_keep_releases_even_after_same_target_was_released(self) -> None:
        executor = DeferredExecutor()
        engine = self.make(executor=executor)
        self.controller.target = TENT
        self.tick(engine)
        executor.run_next()
        self.lease(engine)
        self.actuator.keep_error = ActuatorError(ErrorCode.RELAY_START, "cannot start")

        self.tick(engine)
        self.assertEqual(self.actuator.calls, ["release", "keep"])
        self.assertEqual(len(executor.calls), 1)
        self.assertEqual(engine.state.error_code, ErrorCode.RELAY_START)

    def test_failed_keep_surfaces_native_recovery_failure(self) -> None:
        for deferred in (False, True):
            with self.subTest(deferred=deferred):
                self.setUp()
                executor = DeferredExecutor() if deferred else InlineExecutor()
                engine = self.make(executor=executor)
                self.controller.target = TENT
                self.lease(engine)
                self.actuator.keep_error = ActuatorError(ErrorCode.RELAY_HEARTBEAT, "no reports")

                def fail_recovery() -> None:
                    self.actuator.error_code = ErrorCode.NATIVE_RECOVERY
                    self.actuator.error_detail = "cannot restore native state"

                self.actuator.release_hook = fail_recovery
                self.tick(engine)
                if deferred:
                    self.assertEqual(engine.state.error_code, ErrorCode.RELAY_HEARTBEAT)
                    executor.run_next()
                    self.lease(engine, ready=False)
                    self.tick(engine)
                self.assertEqual(engine.state.error_code, ErrorCode.NATIVE_RECOVERY)
                self.assertEqual(engine.state.error_detail, "cannot restore native state")
                self.assertIsNone(engine.state.applied)

    def test_stale_failed_release_does_not_overwrite_new_generation(self) -> None:
        executor = DeferredExecutor()
        engine = self.make(executor=executor)
        self.controller.target = TENT
        self.lease(engine)
        self.actuator.keep_error = ActuatorError(ErrorCode.RELAY_HEARTBEAT, "no reports")
        self.actuator.release_hook = mock.Mock(side_effect=RuntimeError("release failed"))
        self.tick(engine)

        engine.set_mode("laptop")
        self.controller.target = LAPTOP
        executor.run_next()
        self.tick(engine)
        self.assertIsNone(engine.state.error_code)
        self.assertIsNone(engine.state.applied)
        self.assertEqual(len(executor.calls), 1)

    def test_slow_actuator_release_does_not_extend_the_lease(self) -> None:
        engine = self.make()
        self.controller.target = LAPTOP
        self.lease(engine)
        delayed = self.mono.value + 4.0

        def slow_release() -> None:
            self.mono.value = delayed

        self.actuator.release_hook = slow_release
        self.tick(engine, now=100.0)
        self.assertIn("release", self.actuator.calls)
        # The lease expired while the inline release ran; the published state
        # must reflect the fresh clock, not the pre-release one.
        self.assertFalse(engine.state.session_connected)
        self.assertIsNone(engine.state.applied)

    def test_slow_release_does_not_block_the_tick(self) -> None:
        executor = DeferredExecutor()
        engine = self.make(executor=executor)
        self.controller.target = LAPTOP
        self.lease(engine)

        self.tick(engine)
        self.assertEqual(len(executor.calls), 1)
        self.assertNotIn("release", self.actuator.calls)
        self.assertIsNone(engine.state.applied)

        # A second tick observes the in-flight release without starting keep or
        # another release, then consumes the result once the worker finishes.
        self.tick(engine)
        self.assertEqual(len(executor.calls), 1)
        executor.run_next()
        self.tick(engine)
        self.assertIn("release", self.actuator.calls)
        self.assertEqual(engine.state.applied, LAPTOP)

    def test_keep_waits_for_an_inflight_release(self) -> None:
        executor = DeferredExecutor()
        engine = self.make(executor=executor)
        self.controller.target = LAPTOP
        self.lease(engine)
        self.tick(engine)

        self.controller.target = TENT
        self.actuator.keep_state = INPUT_READY
        self.tick(engine)
        self.assertEqual(self.actuator.calls, [])

        executor.run_next()
        self.tick(engine)
        self.assertEqual(self.actuator.calls, ["release", "keep"])
        self.assertEqual(engine.state.applied, TENT)

    def test_each_lease_expiry_releases_input_and_revokes_the_receipt(self):
        engine = self.make()
        self.controller.target = TENT
        self.actuator.keep_state = INPUT_READY
        for _ in range(2):
            self.lease(engine)
            self.tick(engine)
            self.assertEqual(engine.state.applied, TENT)
            self.assertTrue(self.actuator.running)
            self.tick(engine, self.mono.value + LEASE_SECONDS)
            self.assertFalse(engine.state.session_connected)
            self.assertFalse(self.actuator.running)
            self.assertIsNone(engine.state.applied)

    def test_released_target_accepts_late_ready_and_clears_on_lease_expiry(self) -> None:
        for target, hardware in ((LAPTOP, False), (HARDWARE, True)):
            with self.subTest(mode=target.mode):
                self.setUp()
                engine = self.make()
                self.controller.target = target
                self.hardware = hardware
                self.tick(engine, now=100.0)
                self.assertIsNone(engine.state.applied)

                self.lease(engine, generation=self.controller.generation - 1)
                self.tick(engine, now=100.1)
                self.assertIsNone(engine.state.applied)
                self.lease(engine)
                self.tick(engine, now=100.2)
                self.assertEqual(engine.state.applied, target)

                self.tick(engine, now=103.5)
                self.assertFalse(engine.state.session_connected)
                self.assertIsNone(engine.state.applied)
                self.lease(engine)
                self.tick(engine)
                self.assertEqual(engine.state.applied, target)
                self.assertEqual(self.actuator.calls, ["release"])

    def test_not_ready_heartbeat_without_error_is_not_a_backend_error(self) -> None:
        engine = self.make()
        self.controller.applied = LAPTOP
        self.assertTrue(self.lease(engine, ready=False))
        self.assertIsNone(engine.agent_error_code)
        self.assertIsNone(engine.agent_ready)
        self.assertIsNone(self.controller.applied)
        self.tick(engine)
        self.assertIsNone(engine.state.error_code)

    def test_unknown_adapter_error_code_maps_to_internal(self) -> None:
        engine = self.make()
        self.lease(engine, ready=False, code="agent-specific-code", detail="x")
        self.tick(engine)
        self.assertEqual(engine.state.error_code, ErrorCode.INTERNAL)
        self.assertIn("agent-specific-code", engine.state.error_detail or "")

    def test_rejected_updates_neither_steal_nor_extend_the_lease(self):
        owner = SessionOwner("platform", "one")
        for other in (SessionOwner("different", "one"), SessionOwner("platform", "two")):
            with self.subTest(other=other):
                self.setUp()
                engine = self.make()
                generation = self.controller.generation
                self.assertTrue(engine.session_update(generation, True, None, None, owner))
                self.mono.value += 1
                with self.assertRaises(ServiceError) as caught:
                    engine.session_update(generation, True, None, None, other)
                self.assertEqual(caught.exception.code, ErrorCode.ACCESS_DENIED)
                self.assertEqual(caught.exception.detail, "session-lease-busy")
                self.assertFalse(engine.session_update(generation - 1, True, None, None, owner))
                self.assertEqual(engine.session_owner, owner)
                self.mono.value += LEASE_SECONDS - 1
                self.assertTrue(engine.session_update(generation, True, None, None, other))
                self.assertEqual(engine.session_owner, other)

    def test_invalid_owner_never_refreshes_lease(self):
        engine = self.make()
        with self.assertRaises(TypeError):
            engine.session_update(self.controller.generation, True, None, None, None)
        self.assertIsNone(engine.session_owner)


class ModeMethodTests(EngineTestCase):
    def test_only_a_new_manual_selection_invalidates_applied(self):
        engine = self.make()
        self.controller.target = TENT
        self.actuator.keep_state = INPUT_READY
        self.lease(engine)
        self.tick(engine)
        generation = engine.state.generation
        self.assertEqual(engine.state.applied, TENT)
        self.assertFalse(engine.set_mode("auto"))
        self.assertEqual(self.controller.generation, generation)
        self.assertEqual(self.controller.applied, TENT)
        self.assertTrue(engine.set_mode("stand"))
        self.assertEqual(self.controller.manual, Mode.STAND)
        self.assertEqual(self.controller.generation, generation + 1)
        self.assertIsNone(self.controller.applied)
        self.assertIsNone(engine.agent_ready)
        self.assertNotIn("retry", self.actuator.calls)
        self.assertTrue(self.actuator.running)

    def test_set_mode_rejects_unknown_mode(self) -> None:
        engine = self.make()
        with self.assertRaises(ServiceError) as caught:
            engine.set_mode("sideways")
        self.assertEqual(caught.exception.code, ErrorCode.INVALID_MODE)

    def test_set_mode_respects_hardware_priority(self) -> None:
        engine = self.make()
        self.hardware = True
        self.tick(engine)
        with self.assertRaises(ServiceError) as caught:
            engine.set_mode("tent")
        self.assertEqual(caught.exception.code, ErrorCode.HARDWARE_PRIORITY)

    def test_preference_changes_are_transactional_and_idempotent(self):
        for field, value in (("tent_prompt", False), ("tent_enabled", False), ("stand_prompt", True)):
            with self.subTest(field=field):
                controller, settings = Controller(), FakeSettings()
                engine = self.make(controller=controller, settings=settings)
                change = getattr(engine, f"set_{field}")

                settings.fail = True
                with self.assertRaises(ServiceError) as caught:
                    change(value)
                self.assertEqual(caught.exception.code, ErrorCode.CONFIG_WRITE)
                self.assertIs(getattr(controller, field), not value)
                self.assertIs(getattr(engine.state, field), not value)

                settings.fail = False
                self.assertTrue(change(value))
                self.assertIs(getattr(controller, field), value)
                self.assertFalse(change(value))
                self.assertEqual(settings.saved, [Settings(**{field: value})])
                restarted = self.make(controller=Controller(), settings=settings)
                self.assertIs(getattr(restarted.state, field), value)

    def test_changing_one_preference_keeps_the_others(self):
        engine = self.make()
        self.assertTrue(engine.set_stand_prompt(True))
        self.assertTrue(engine.set_tent_prompt(False))
        self.assertEqual(self.settings.saved[-1], Settings(tent_prompt=False, stand_prompt=True))

    def test_current_prompt_can_only_be_confirmed_once(self):
        for mode, vector, expected in (("tent", (0., -9.81, 0.), TENT), ("stand", (0., 0., 9.81), STAND)):
            with self.subTest(mode=mode):
                self.setUp()
                self.controller = Controller()
                engine = self.make(settings=FakeSettings(stand_prompt=True))
                self.settle(engine, (0., 0., -9.81))
                self.settle(engine, vector)
                self.assertEqual(engine.state.pending_prompt, mode)
                self.assertEqual(engine.state.pose, Pose(mode))
                self.assertEqual(self.sensor.prefer_shared_calls, [False, True])
                self.assertEqual(engine.state.target, LAPTOP)
                epoch = engine.state.pending_notification
                confirm = getattr(engine, f"confirm_{mode}")
                self.assertTrue(confirm(epoch))
                self.tick(engine)
                self.assertEqual(engine.state.target, expected)
                with self.assertRaises(ServiceError) as caught:
                    confirm(epoch)
                self.assertEqual(caught.exception.code, ErrorCode.EXPIRED_CONFIRMATION)


class RetryTests(EngineTestCase):
    def test_retry_waits_for_release_on_worker_without_blocking_method(self) -> None:
        executor = DeferredExecutor()
        engine = self.make(executor=executor)
        self.controller.target = TENT
        self.tick(engine)
        release = executor.calls[0][0]
        generation = self.controller.generation
        with mock.patch.object(release, "result", side_effect=RuntimeError("would block")) as wait:
            self.assertTrue(engine.retry())
            wait.assert_not_called()
        self.assertEqual(self.actuator.calls, [])
        self.assertEqual(self.controller.generation, generation + 1)
        self.assertFalse(self.lease(engine, generation=generation))
        executor.run_next()
        self.tick(engine)
        self.assertEqual(self.actuator.calls, ["release"])
        self.assertEqual(len(executor.calls), 1)
        self.lease(engine)
        self.tick(engine)
        self.assertNotIn("keep", self.actuator.calls)
        executor.run_next()
        self.tick(engine)
        self.assertIn("retry", self.actuator.calls)
        self.assertIsNone(engine.state.applied)

    def test_retry_reset_runs_on_worker_and_repeated_requests_are_coalesced(self) -> None:
        executor = DeferredExecutor()
        engine = self.make(executor=executor)
        self.controller.target = TENT
        self.actuator.error_code = ErrorCode.RELAY_EXITED
        self.assertTrue(engine.retry())
        self.assertTrue(engine.retry())
        self.assertEqual(self.actuator.calls, [])
        self.assertEqual(len(executor.calls), 1)
        self.tick(engine)
        self.assertIsNone(engine.state.error_code)
        self.assertIsNone(engine.state.applied)
        self.assertEqual(self.actuator.error_code, ErrorCode.RELAY_EXITED)
        executor.run_next()
        self.lease(engine)
        self.tick(engine)
        self.assertEqual(self.actuator.calls.count("retry"), 1)

    def test_reset_failure_is_published_without_confirming_target(self) -> None:
        executor = DeferredExecutor()
        engine = self.make(executor=executor)
        self.controller.target = TENT
        self.actuator.retry = mock.Mock(side_effect=ActuatorError(ErrorCode.NATIVE_RECOVERY, "failed"))
        engine.retry()
        engine.retry()  # coalesce onto the reset, retaining the newest generation
        self.lease(engine)  # display can finish before the input reset does
        self.actuator.keep_state = INPUT_READY
        executor.run_next()
        self.tick(engine)
        self.assertEqual(engine.state.error_code, ErrorCode.NATIVE_RECOVERY)
        self.assertIsNone(engine.state.applied)
        self.assertNotIn("keep", self.actuator.calls)

    def test_mode_change_with_failed_actuator_schedules_reset(self) -> None:
        executor = DeferredExecutor()
        engine = self.make(executor=executor)
        self.actuator.error_code = ErrorCode.RELAY_EXITED
        self.assertTrue(engine.set_mode("tent"))
        self.assertEqual(self.actuator.calls, [])
        self.assertEqual(len(executor.calls), 1)
        self.tick(engine)
        self.assertNotIn("keep", self.actuator.calls)
        executor.run_next()
        self.tick(engine)
        self.assertEqual(self.actuator.calls.count("retry"), 1)

    def test_mode_change_cannot_hide_a_running_reset_failure(self) -> None:
        executor = DeferredExecutor()
        engine = self.make(executor=executor)
        self.actuator.retry = mock.Mock(side_effect=RuntimeError("reset failed"))
        engine.retry()
        engine.set_mode("stand")
        self.controller.target = STAND
        self.lease(engine)
        self.actuator.keep_state = INPUT_READY
        executor.run_next()
        self.tick(engine)
        self.assertEqual(engine.state.error_code, ErrorCode.NATIVE_RECOVERY)
        self.assertIsNone(engine.state.applied)
        self.assertNotIn("keep", self.actuator.calls)

    def test_retry_clears_backend_errors_and_bumps_generation(self) -> None:
        engine = self.make()
        self.controller.target = TENT
        self.lease(engine)
        self.actuator.keep_state = INPUT_READY
        self.tick(engine)
        self.assertEqual(engine.state.applied, TENT)
        # Simulate a latched relay failure on the same target/generation (the
        # exact state in which SetMode is idempotent and cannot recover, Q-02).
        self.actuator.error_code = ErrorCode.RELAY_EXITED
        self.actuator.error_detail = "relay exited with status 3"
        self.controller.error_code = ErrorCode.RELAY_EXITED
        self.controller.error_detail = "relay exited with status 3"
        engine.agent_ready = self.controller.generation
        generation = self.controller.generation
        self.assertTrue(engine.retry())
        self.assertEqual(self.controller.generation, generation + 1)
        self.assertIn("retry", self.actuator.calls)
        self.assertIsNone(self.actuator.error_code)
        self.assertIsNone(self.controller.error_code)
        self.assertIsNone(self.controller.applied)
        self.assertIsNone(engine.agent_ready)
        self.tick(engine)
        self.assertIsNone(engine.state.error_code)
        self.lease(engine)
        self.tick(engine)
        self.assertEqual(engine.state.applied, TENT)


class SleepEventTests(EngineTestCase):
    def test_session_boundaries_revoke_the_lease_and_old_target(self):
        for event in ("suspend", "context-loss"):
            with self.subTest(event=event):
                self.setUp()
                engine = self.make()
                engine.set_mode("tent")
                self.controller.target = TENT
                self.actuator.keep_state = INPUT_READY
                self.lease(engine)
                self.tick(engine)
                generation = engine.state.generation
                self.assertEqual(engine.state.applied, TENT)
                if event == "suspend":
                    engine.sleep_event(True)
                    self.assertTrue(engine.suspended)
                    self.assertFalse(self.actuator.running)
                    engine.sleep_event(False)
                    self.assertFalse(engine.suspended)
                else:
                    engine.reset_after_session_context_loss()
                self.tick(engine)
                self.assertEqual(engine.state.manual, Mode.AUTO)
                self.assertEqual(engine.state.target, Target())
                self.assertIsNone(engine.state.applied)
                self.assertFalse(self.actuator.running)
                self.assertFalse(engine.state.session_connected)
                self.assertFalse(self.lease(engine, generation=generation))


class TickRobustnessTests(EngineTestCase):
    def test_failed_tick_revokes_takeover_before_accepting_fresh_readiness(self) -> None:
        executor = DeferredExecutor()
        engine = self.make(executor=executor)
        self.controller.target = TENT
        self.actuator.keep_state = INPUT_READY
        generation = self.controller.generation
        self.lease(engine)
        self.tick(engine)
        self.assertEqual(engine.state.applied, TENT)

        self.controller.update_error = RuntimeError("controller exploded")
        self.tick(engine)
        self.assertEqual(engine.state.error_code, ErrorCode.INTERNAL)
        self.assertIsNone(engine.state.applied)
        self.assertFalse(self.lease(engine, generation=generation))
        fault_generation = engine.state.generation
        self.tick(engine)
        self.assertEqual(engine.state.generation, fault_generation)
        self.assertEqual(len(executor.calls), 1)

        self.controller.update_error = None
        self.lease(engine)
        self.tick(engine)
        self.assertEqual(self.actuator.calls, ["keep"])
        self.assertIsNone(engine.state.applied)
        executor.run_next()
        self.tick(engine)
        self.assertEqual(self.actuator.calls, ["keep", "release", "keep"])
        self.assertEqual(engine.state.applied, TENT)

    def test_sensor_exception_does_not_break_tick(self) -> None:
        engine = self.make()
        self.sensor.reading_error = RuntimeError("sensor exploded")
        self.tick(engine)  # must not raise
        self.assertEqual(engine.state.error_code, ErrorCode.INTERNAL)
        self.sensor.reading_error = None
        self.tick(engine)
        self.assertIsNone(engine.state.error_code)


class SensorCalibrationTests(EngineTestCase):
    def feed(self, engine, vector, count=3, start=1000.0):
        for index in range(count):
            stamp = start + index * 0.1
            self.boot.value = stamp
            self.sensor.sample = SensorReading(vector, stamp, "iio")
            self.tick(engine)

    def test_calibration_persists_and_corrects_following_samples(self):
        self.settings.value = Settings(tent_prompt=False, stand_prompt=True)
        engine = self.make()
        self.feed(engine, (2.0, 0.0, -9.8))

        self.assertTrue(engine.calibrate_sensor())
        saved = self.settings.saved[-1]
        self.assertFalse(saved.tent_prompt)
        self.assertTrue(saved.stand_prompt)
        self.assertIsNotNone(saved.sensor_calibration)

        self.tick(engine)
        self.assertTrue(engine.state.sensor_calibrated)
        corrected = self.controller.last_reading
        self.assertAlmostEqual(corrected.vector[0], 0.0, places=5)
        self.assertAlmostEqual(corrected.vector[1], 0.0, places=5)
        self.assertAlmostEqual(corrected.vector[2], -(4.0 + 9.8 ** 2) ** 0.5, places=6)

        restarted = self.make(controller=Controller())
        self.assertTrue(restarted.state.sensor_calibrated)
        self.assertTrue(restarted.reset_sensor_calibration())
        self.assertEqual(self.settings.saved[-1], Settings(tent_prompt=False, stand_prompt=True))
        self.tick(restarted)
        self.assertFalse(restarted.state.sensor_calibrated)
        self.assertFalse(restarted.reset_sensor_calibration())

    def test_requires_enough_stable_flat_samples(self):
        engine = self.make()
        self.feed(engine, (0.0, 0.0, -9.8), count=1)
        with self.assertRaises(ServiceError) as caught:
            engine.calibrate_sensor()
        self.assertEqual(caught.exception.code, ErrorCode.CALIBRATION_NOT_READY)

        self.feed(engine, (0.0, 0.0, 9.8), count=3, start=1000.3)
        with self.assertRaises(ServiceError) as caught:
            engine.calibrate_sensor()
        self.assertEqual(caught.exception.code, ErrorCode.CALIBRATION_NOT_READY)

    def test_calibration_requires_a_fresh_run_after_fold_switch_loss_or_resume(self):
        for boundary in ("fold", "unknown", "resume"):
            with self.subTest(boundary=boundary):
                self.setUp()
                engine = self.make()
                self.feed(engine, (0., 0., -9.8))
                if boundary == "resume":
                    engine.sleep_event(True)
                    engine.sleep_event(False)
                else:
                    self.hardware = True if boundary == "fold" else None
                    if self.hardware is None:
                        self.hardware_status = HardwareStatus.READ_ERROR
                    self.feed(engine, (0., 0., -9.8), start=1000.3)
                    with self.assertRaises(ServiceError) as caught:
                        engine.calibrate_sensor()
                    self.assertEqual(caught.exception.code, ErrorCode.CALIBRATION_NOT_READY)
                self.hardware, self.hardware_status = False, HardwareStatus.OK
                self.feed(engine, (0., 0., -9.8), count=1, start=1000.6)
                with self.assertRaises(ServiceError) as caught:
                    engine.calibrate_sensor()
                self.assertEqual(caught.exception.code, ErrorCode.CALIBRATION_NOT_READY)
                self.feed(engine, (0., 0., -9.8), count=2, start=1000.7)
                self.assertTrue(engine.calibrate_sensor())

    def test_future_sample_cannot_block_subsequent_calibration(self):
        engine = self.make()
        self.sensor.sample = SensorReading((0., 0., -9.8), self.boot.value + 100.)
        self.tick(engine)
        self.feed(engine, (0., 0., -9.8))
        self.assertTrue(engine.calibrate_sensor())

    def test_settings_failure_keeps_previous_calibration(self):
        engine = self.make()
        self.feed(engine, (2.0, 0.0, -9.8))
        self.settings.fail = True
        with self.assertRaises(ServiceError) as caught:
            engine.calibrate_sensor()
        self.assertEqual(caught.exception.code, ErrorCode.CONFIG_WRITE)
        self.assertFalse(engine.state.sensor_calibrated)


class LifecycleTests(EngineTestCase):
    def test_callback_failure_keeps_event_source_alive(self):
        callback = guard(mock.Mock(side_effect=[RuntimeError("temporary"), False]))
        with self.assertLogs(level="ERROR"):
            self.assertTrue(callback())
        self.assertFalse(callback())

    def test_start_and_shutdown(self) -> None:
        engine = self.make()
        engine.start()
        self.assertEqual(self.sensor.started, 1)
        engine.shutdown()
        self.assertIn("release", self.actuator.calls)


class PresentationTests(EngineTestCase):
    def test_hardware_to_stand_handoff_never_publishes_laptop(self) -> None:
        self.controller = Controller()
        self.actuator.keep_state = INPUT_READY
        self.actuator.follow_state = RelayState()
        engine = self.make()
        self.hardware = True
        self.sensor.sample = SensorReading(
            (0.0, 0.0, 9.81), self.boot.value, "iio"
        )
        self.tick(engine)
        self.lease(engine)
        self.tick(engine)
        self.assertEqual(engine.state.applied, HARDWARE)
        self.assertEqual(engine.state.pose, Pose.TABLET)

        self.hardware = False
        for _ in range(20):
            self.boot.value += 0.1
            self.mono.value += 0.1
            self.sensor.sample = SensorReading(
                (0.0, -0.85, 9.77), self.boot.value, "iio"
            )
            self.tick(engine)
            self.assertIs(engine.state.hardware, False)
            self.assertIn(engine.state.target.mode, ("unavailable", "stand"))
            self.assertIn(engine.state.pose, (Pose.TABLET, Pose.STAND))
            self.assertEqual(self.sensor.prefer_shared_calls, [True])
            if engine.state.target == STAND:
                self.assertFalse(engine.state.posture_pending)
                self.lease(engine)
                self.tick(engine)
            else:
                self.assertTrue(engine.state.posture_pending)
                self.assertIsNone(engine.state.applied)

        self.assertEqual(engine.state.pose, Pose.STAND)
        self.assertEqual(engine.state.applied, STAND)
        self.assertTrue(self.actuator.running)

    def test_sample_published_during_read_is_not_treated_as_future(self):
        # The sample can be newer than a pre-read clock check.
        self.controller = Controller()
        engine = self.make()

        def reading_during_clock_advance():
            self.boot.value += 0.1
            self.sensor.sample = SensorReading((0., -9.81, 0.), self.boot.value, "iio")
            return self.sensor.sample

        self.sensor.reading = reading_during_clock_advance
        for _ in range(15):
            self.tick(engine)
        self.assertEqual(engine.state.pose, Pose.TENT)
        self.assertEqual(engine.state.target, TENT)


class SoftwarePostureIntegrationTests(EngineTestCase):
    def test_slow_samples_keep_input_through_both_orientation_changes(self) -> None:
        self.controller = Controller()
        self.actuator.keep_state = INPUT_READY
        engine = self.make()

        def step(pitch):
            self.boot.value += 0.6
            self.mono.value += 0.6
            angle = math.radians(pitch)
            self.sensor.sample = SensorReading(
                (0.0, -9.81 * math.sin(angle), -9.81 * math.cos(angle)),
                self.boot.value, "sysfs",
            )
            self.lease(engine)
            self.tick(engine)

        for _ in range(8):
            step(80.0)
        self.assertEqual(engine.state.applied, TENT)
        releases = self.actuator.calls.count("release")
        preferences = list(self.sensor.prefer_shared_calls)
        previous = TENT
        for path, target in (
            ([120.0, 135.0, 150.0, 165.0] + [175.0] * 8, STAND),
            ([125.0, 110.0, 125.0, 110.0] + [80.0] * 8, TENT),
        ):
            old_generation = engine.state.generation
            for pitch in path:
                step(pitch)
                self.assertIn(engine.state.target, (TENT, STAND))
                self.assertEqual(self.actuator.calls.count("release"), releases)
                self.assertTrue(self.actuator.running)
                if engine.state.target != previous:
                    self.assertIsNone(engine.state.applied)
                    self.assertFalse(self.lease(engine, generation=old_generation))
                    previous = engine.state.target
            self.assertEqual(engine.state.applied, target)
            self.assertEqual(engine.state.generation, old_generation + 1)
        self.assertEqual(self.sensor.prefer_shared_calls, preferences)

        # A failure in the new display transaction must still revoke input.
        self.lease(engine, ready=False, code=ErrorCode.DISPLAY_UNAVAILABLE,
                   detail="display disappeared")
        self.tick(engine)
        self.tick(engine)
        self.assertIsNone(engine.state.applied)
        self.assertFalse(self.actuator.running)
        self.assertGreater(self.actuator.calls.count("release"), releases)


class SlowDisplayIntegrationTests(EngineTestCase):
    def test_orientation_change_keeps_input_while_display_exceeds_lease_duration(self) -> None:
        engine = self.make()
        self.controller.target = TENT
        self.actuator.keep_state = INPUT_READY
        self.lease(engine)
        self.tick(engine)
        self.assertEqual(engine.state.applied, TENT)
        executor = DeferredExecutor()
        display = mock.Mock()
        runtime = SessionRuntime(
            SimpleNamespace(
                get_state=lambda: engine.state,
                session_update=lambda *args: engine.session_update(*args, owner=SessionOwner("linux-uid", "1000")),
            ),
            display, None, executor=executor, lease_executor=InlineExecutor(),
        )
        runtime.tick(100.0)
        executor.run_next()
        runtime.tick(100.1)
        engine.set_mode("stand")
        self.controller.target = STAND
        self.tick(engine, now=100.2)
        for now in (100.7, 101.3, 101.9, 102.5, 103.1, 103.7):
            self.mono.value = now
            runtime.tick(now)
            self.tick(engine)
            self.assertTrue(self.actuator.running)
            self.assertTrue(engine.state.session_connected)
            self.assertIsNone(engine.state.applied)
        for _ in range(8):
            if not executor.calls:
                break
            executor.run_next()
            runtime.drain_completed_tasks(103.8)
        self.tick(engine)
        self.assertEqual(engine.state.applied, STAND)
        self.assertEqual(self.actuator.calls.count("release"), 0)
        self.assertEqual(display.apply.call_args.args, (STAND,))
        runtime.close()


if __name__ == "__main__":
    unittest.main()
