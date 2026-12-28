"""Hardware-service composition: ordering, physical gating and cleanup."""
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from panasonic_posture.model import HardwareStatus, Pose, SensorInfo, SensorReading
from panasonic_posture.windows.hardware.convertible_slate import NativeSlateDevice, SlateDeviceAbsent
from panasonic_posture.windows.hardware.machine_profile import resolve_windows_profile
from panasonic_posture.windows.service.application import create_hardware_runtime
from panasonic_posture.windows.service.runtime import HardwareRuntime, RESUME_GAP_SECONDS
from panasonic_posture.windows.service.launch import NativeSessionLauncher
from panasonic_posture.windows.hardware.etw_switch import AcpiPhysicalSwitch


class Switch:
    def __init__(self, events, value=False, status=HardwareStatus.OK):
        self.events = events
        self.value = value
        self.status = status
        self.closed = False

    def start(self):
        self.events.append('switch-start')

    def query(self):
        return self.value, self.status

    def bootstrap(self):
        self.events.append('switch-bootstrap')

    def finalize_bootstrap(self, fallback):
        self.events.append(('switch-finalize', fallback))

    def invalidate(self):
        self.events.append('switch-invalidate')
        self.value, self.status = None, HardwareStatus.ABSENT

    def recover(self):
        pass

    def close(self):
        self.closed = True
        self.events.append('switch-close')


class Power:
    error = None

    def __init__(self, callback):
        self.callback = callback
        self.closed = False

    def close(self):
        self.closed = True


class Sensor:
    def __init__(self, events):
        self.events = events
        self.closed = False

    def start(self):
        self.events.append('sensor-start')

    def close(self):
        self.closed = True
        self.events.append('sensor-close')


class Engine:
    def __init__(self, events):
        self.events = events
        self.ticks = 0
        self.resets = 0
        self.shutdowns = 0

    def start(self):
        self.events.append('engine-start')

    def shutdown(self):
        self.shutdowns += 1
        self.events.append('engine-shutdown')

    def tick(self):
        self.ticks += 1
        self.events.append('engine-tick')

    def reset_after_session_context_loss(self):
        self.resets += 1
        self.events.append('engine-reset')


class Runtime:
    def __init__(self, events):
        self.events = events
        self.closed = False

    def close(self):
        self.closed = True
        self.events.append('runtime-close')


class Launcher:
    def __init__(self, events):
        self.events = events
        self.closed = False

    def close(self):
        self.closed = True
        self.events.append('launcher-close')


class Server:
    def __init__(self, events, engine, admission):
        self.events, self.engine, self.admission = events, engine, admission
        self.registered = []
        self.closed = False

    def register_session_process(self, peer):
        self.events.append(('register', peer))
        self.registered.append(peer)

    def poll(self):
        self.events.append('server-poll')
        self.engine.tick()

    def close(self):
        self.closed = True
        self.events.append('server-close')


class Supervisor:
    def __init__(self, events):
        self.events = events
        self.closed = False
        self.requests = 0

    def poll(self):
        self.events.append('supervisor-poll')

    def request_stop(self):
        self.requests += 1
        self.closed = True
        self.events.append('supervisor-stop')

    def close(self):
        self.events.append('supervisor-close')


class HardwareRuntimeTests(unittest.TestCase):
    def test_only_the_matching_profile_changes_automatic_tent_detection(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        (directory / 'custom.json').write_text(
            '{"match":"Custom","policy":{"tent_min_pitch":60.0}}', encoding='utf-8')
        for product, expected in (('Custom', Pose.TENT), ('Other', Pose.LAPTOP)):
            with self.subTest(product=product):
                profile = resolve_windows_profile(('Vendor', product), profile_dirs=[directory])
                # A 62 degree pitch falls between the custom and default entry thresholds.
                now = 0.
                sensor = SimpleNamespace(
                    info=SensorInfo(ready=True, backend='windows-winrt'),
                    reading=lambda: SensorReading((0., -8.7, -4.6), now),
                )
                switch = Switch([])
                with patch.multiple(
                    'panasonic_posture.windows.service.application',
                    WindowsSensor=Mock(return_value=sensor), IndicatorSwitch=Mock(return_value=switch),
                ):
                    engine = create_hardware_runtime(runtime=Mock(), settings=object(), profile=profile,
                                                     wake=Mock(), clock=lambda: now).engine
                self.addCleanup(engine.shutdown)
                for now in (0., .5, 1.):
                    engine.tick()
                self.assertEqual(engine.state.target.mode, expected.value)
                self.assertIs(engine.state.pose, expected)
                self.assertFalse(engine.state.target.disable_internal_input)
                switch.value = True
                now += .1
                engine.tick()
                self.assertEqual(engine.state.target.mode, 'hardware')
                self.assertIs(engine.state.pose, Pose.TABLET)
                self.assertIsNone(engine.state.applied)

    def start_production_runtime(self, open_device, clock, *, identity=('Panasonic Corporation', 'CFQV8')):
        events = []
        backend = Mock(failure=None)
        self.enterContext(patch(
            'panasonic_posture.windows.hardware.etw_switch.WindowsHidEventFilterBackend',
            return_value=backend,
        ))
        runtime = create_hardware_runtime(
            runtime=Runtime(events), settings=object(), wake=Mock(), clock=clock,
            profile=resolve_windows_profile(identity),
            server_factory=lambda admission: Server(events, runtime.engine, admission),
            launcher_factory=lambda: Launcher(events),
            supervisor_factory=lambda *args, **kwargs: Supervisor(events),
        )
        runtime._power_factory = Power
        runtime.switch.open_device = open_device
        self.addCleanup(runtime.close)
        # The physical switch must establish tablet mode before WinRT is ready.
        with patch.object(runtime.sensor, 'start'):
            runtime.start()
        return runtime, backend

    def assert_tablet_target(self, runtime):
        runtime.poll()
        state = runtime.engine.state
        self.assertIs(state.hardware, True)
        self.assertEqual(state.target.mode, 'hardware')
        self.assertEqual(state.pose, Pose.TABLET)
        self.assertIsNone(state.applied)

    def test_first_folded_indicator_sample_publishes_tablet_without_an_event(self):
        for identity in (('Panasonic Corporation', 'CFQV8'), ('Another Vendor', 'Convertible-1')):
            with self.subTest(identity=identity):
                try:
                    self.assert_folded_indicator(identity)
                finally:
                    self.doCleanups()

    def assert_folded_indicator(self, identity):
        device = object.__new__(NativeSlateDevice)
        next_read, release = threading.Event(), threading.Event()

        def read():
            if device._raw_read.call_count > 1:
                next_read.set()
                if not release.wait(2):
                    raise OSError('test read timeout')
            return 0

        device._raw_read = Mock(side_effect=read)
        runtime, backend = self.start_production_runtime(lambda: device, lambda: 1., identity=identity)
        self.addCleanup(release.set)
        self.assertTrue(next_read.wait(2))
        self.assert_tablet_target(runtime)
        backend.start.assert_not_called()

    def test_event_only_startup_waits_past_timeout_then_publishes_tablet(self):
        now = [0.]
        runtime, backend = self.start_production_runtime(
            Mock(side_effect=SlateDeviceAbsent()), lambda: now[0])
        runtime.switch.worker.join(2)
        self.assertFalse(runtime.switch.worker.is_alive())
        backend.start.assert_called_once()
        self.assertIsNotNone(runtime.supervisor)
        for second in range(7):
            now[0] = float(second)
            runtime.poll()
            state = runtime.engine.state
            self.assertIsNone(state.hardware)
            self.assertEqual(state.target.mode, 'unavailable')
            self.assertIsNone(state.applied)
        emit = backend.start.call_args.args[0]
        emit(struct.pack('<II', 0xC0, 0xCC))
        self.assert_tablet_target(runtime)

    def test_stop_deadline_does_not_wait_for_the_launcher_lock_or_unpin_live_work(self):
        entered, release, stopped = threading.Event(), threading.Event(), threading.Event()
        events, result = [], {}

        class API:
            def require_system(self):
                pass
            def console_token(self):
                entered.set()
                release.wait()
                return None, None

        def run():
            engine, trusted = Engine(events), Runtime(events)
            launcher = NativeSessionLauncher(trusted, api=API())
            runtime = HardwareRuntime(
                engine=engine, switch=Switch(events), sensor=Sensor(events), runtime=trusted,
                server_factory=lambda admission: Server(events, engine, admission),
                launcher_factory=lambda: launcher, stop_timeout=.02,
                power_factory=Power,
            )
            result.update(runtime=runtime, trusted=trusted, launcher=launcher)
            try:
                runtime.start()
                runtime.poll()
                entered.wait(2)
                runtime.close()
            except OSError as error:
                result['error'] = error
            finally:
                stopped.set()

        caller = threading.Thread(target=run)
        caller.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertTrue(stopped.wait(1), 'service stop waited for a blocked native query')
            self.assertIn('error', result)
            self.assertFalse(result['trusted'].closed)
            self.assertIn('server-close', events)
            self.assertIn('switch-close', events)
        finally:
            release.set()
            caller.join(2)
        self.assertFalse(caller.is_alive())
        result['runtime']._cleanup_task.result(timeout=2)
        self.assertTrue(result['launcher'].closed)
        self.assertTrue(result['trusted'].closed)

    def make(self, *, value=False, status=HardwareStatus.OK, clock=time.monotonic):
        events = []
        switch, sensor, engine, runtime = Switch(events, value, status), Sensor(events), Engine(events), Runtime(events)

        def server_factory(admission):
            events.append('server-create')
            return Server(events, engine, admission)

        def launcher_factory():
            events.append('launcher-create')
            return Launcher(events)

        def supervisor_factory(launcher, register, *, clock):
            del launcher, register, clock
            events.append('supervisor-create')
            return Supervisor(events)

        runtime_object = HardwareRuntime(
            engine=engine,
            switch=switch,
            sensor=sensor,
            runtime=runtime,
            server_factory=server_factory,
            launcher_factory=launcher_factory,
            supervisor_factory=supervisor_factory,
            clock=clock,
            power_factory=Power,
        )
        return runtime_object, events, switch, engine, sensor, runtime

    def test_physical_source_failure_is_read_only_and_recovery_reopens_admission(self):
        runtime, events, switch, _, _, _ = self.make(value=None, status=HardwareStatus.READ_ERROR)
        runtime.start()
        self.assertIsNotNone(runtime.server)
        self.assertIsNotNone(runtime.supervisor)
        self.assertFalse(runtime.admitted())
        switch.value, switch.status = True, HardwareStatus.OK
        self.assertTrue(runtime.admitted())
        switch.value, switch.status = None, HardwareStatus.READ_ERROR
        self.assertFalse(runtime.admitted())
        runtime.close()

    def test_sleep_gap_resets_old_posture_before_any_session_request(self):
        now = [10.]
        runtime, events, _, engine, _, _ = self.make(clock=lambda: now[0])
        runtime.start()
        events.clear()

        now[0] += RESUME_GAP_SECONDS
        runtime.poll()

        self.assertEqual(engine.resets, 1)
        self.assertEqual(events[0], 'engine-reset')
        self.assertLess(events.index('engine-reset'), events.index('server-poll'))
        self.assertLess(events.index('switch-invalidate'), events.index('server-poll'))
        self.assertFalse(runtime.admitted())
        self.assertLess(events.index('server-poll'), events.index('engine-tick'))
        runtime.poll()
        self.assertEqual(engine.resets, 1)
        runtime.close()

    def test_power_boundary_preserves_a_new_etw_event_and_ignores_second_resume(self):
        for gap in (.1, 60.):
            with self.subTest(gap=gap):
                now = [10.]
                runtime, events, switch, engine, _, _ = self.make(clock=lambda: now[0])
                runtime.start()
                self.addCleanup(runtime.close)
                runtime.poll()
                power = runtime._power
                power.callback(True)
                self.assertFalse(runtime.admitted())
                self.assertEqual(switch.query(), (None, HardwareStatus.ABSENT))
                self.assertEqual(engine.resets, 0, 'native callback ran owner-loop work')
                switch.value, switch.status = False, HardwareStatus.OK
                power.callback(False)
                self.assertEqual(switch.query(), (None, HardwareStatus.ABSENT))
                # The provider can deliver a fresh Event 115 before owner-loop
                # polling resumes. That observation must survive reconciliation.
                switch.value, switch.status = True, HardwareStatus.OK
                self.assertFalse(runtime.admitted())
                now[0] += gap
                runtime.poll()
                self.assertEqual(engine.resets, 1)
                self.assertTrue(runtime.admitted())
                self.assertEqual(switch.query(), (True, HardwareStatus.OK))
                power.callback(False)
                runtime.poll()
                self.assertEqual(engine.resets, 1)
                self.assertTrue(runtime.admitted())
                power.callback(True)
                runtime.poll()
                self.assertEqual(engine.resets, 2)
                self.assertFalse(runtime.admitted())
                self.assertNotIn(('switch-finalize', False), events)
                runtime.close()
                self.assertTrue(power.closed)

    def test_failed_power_registration_cleans_up_without_starting_rpc(self):
        runtime, events, switch, engine, _, _ = self.make()
        def fail(callback):
            raise OSError('fixture registration failed')
        runtime._power_factory = fail
        with self.assertRaises(OSError):
            runtime.start()
        self.assertNotIn('server-create', events)
        self.assertTrue(switch.closed)
        self.assertEqual(engine.shutdowns, 1)

    def test_resume_admission_uses_only_a_post_suspend_etw_observation(self):
        for event_before_poll in (False, True):
            with self.subTest(event_before_poll=event_before_poll):
                now = [10.]
                runtime, _, _, _, _, _ = self.make(clock=lambda: now[0])
                backend = SimpleNamespace(failure=None, close=lambda: None)
                backend.start = lambda callback: setattr(backend, 'emit', callback)
                runtime.switch = AcpiPhysicalSwitch(backend, initial_reader=lambda: False)
                runtime.start()
                self.addCleanup(runtime.close)
                runtime.poll()
                self.assertTrue(runtime.admitted())
                runtime._power.callback(True)
                self.assertFalse(runtime.admitted())
                now[0] += 60.
                runtime._power.callback(False)
                if event_before_poll:
                    backend.emit(struct.pack('<II', 0xC0, 0xCC))
                runtime.poll()
                self.assertEqual(runtime.admitted(), event_before_poll)
                if not event_before_poll:
                    runtime.switch.bootstrap()
                    runtime.switch.finalize_bootstrap(False)
                    self.assertFalse(runtime.admitted())
                    backend.emit(struct.pack('<II', 0xC0, 0xCC))
                self.assertTrue(runtime.admitted())
                self.assertEqual(runtime.switch.query(), (True, HardwareStatus.OK))

    def test_runtime_starts_rpc_after_the_engine_and_stops_the_supervisor_first(self):
        runtime, events, switch, engine, sensor, trusted_runtime = self.make()
        runtime.start()
        self.assertLess(events.index('switch-start'), events.index('engine-start'))
        self.assertLess(events.index('engine-start'), events.index('server-create'))
        self.assertLess(events.index('server-create'), events.index('supervisor-create'))
        events.clear()
        runtime.close()
        self.assertLess(events.index('supervisor-stop'), events.index('server-close'))
        self.assertEqual(engine.shutdowns, 1)
        self.assertTrue(switch.closed)
        self.assertTrue(sensor.closed)
        self.assertTrue(trusted_runtime.closed)

if __name__ == '__main__':
    unittest.main()
