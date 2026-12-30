"""Hardware UI lifecycle: owner-loop callbacks and bounded, non-replayed RPC."""
from dataclasses import replace
import threading
import time
import unittest

from panasonic_posture.model import StateSnapshot
from panasonic_posture.windows.ipc.client import HardwareUIClient, IDLE_REFRESH_SECONDS
from panasonic_posture.windows.service.ipc import HardwareOperationError, validated_hardware_state


class Connection:
    def __init__(self, instance='one'):
        self.state = StateSnapshot(instance=instance, hardware=False, sensor_source='windows-winrt')
        self.calls = []
        self.closed = threading.Event()
        self.entered = threading.Event()
        self.gate = None
        self.error = None

    def request(self, method, params):
        self.calls.append((method, params))
        if self.gate is not None and method != 'get_state':
            self.entered.set()
            if not self.gate.wait(4):
                raise TimeoutError('fixture operation did not release')
        if self.error is not None:
            raise self.error
        if method == 'set_preference':
            self.state = replace(self.state, **{params['field']: params['enabled']})
        return dict(instance=self.state.instance, accepted=True, state=self.state.to_dict())

    def close(self):
        self.closed.set()


class HardwareUIClientTests(unittest.TestCase):
    def test_idle_refresh_respects_the_service_cadence(self):
        now = 0.
        self.client = HardwareUIClient(factory=lambda: self.connection, clock=lambda: now)
        self.start()
        now = IDLE_REFRESH_SECONDS - .01
        self.client.poll()
        self.assertEqual(self.connection.calls, [('get_state', {})])
        now += .02
        self.until(lambda: len(self.connection.calls) >= 2)
        self.assertEqual(self.connection.calls[-1], ('get_state', {}))
        self.assertFalse(self.unavailable)

    def test_publications_during_a_queued_read_trigger_one_fresh_snapshot(self):
        self.client.clock = lambda: 1.
        self.start()
        self.client.refresh()
        self.wait_for_queued_result()
        self.connection.state = replace(self.connection.state, stand_prompt=True)
        for _ in range(50):
            self.client.refresh()
        self.assertEqual(len(self.client.pending), 1)
        self.until(lambda: not self.client.pending)
        self.assertTrue(self.states[-1]['stand_prompt'])
        self.assertEqual(self.connection.calls, [('get_state', {})] * 3)

    def test_deferred_refresh_does_not_cross_connections(self):
        now = 1.
        self.client.clock = lambda: now
        self.start()
        self.connection.error = OSError('service disconnected')
        self.client.refresh()
        self.client.refresh()
        self.until(lambda: bool(self.unavailable))
        self.connection.error = None
        now += 1.
        self.until(lambda: self.client.instance is not None)
        self.assertFalse(self.client.pending)
        self.assertEqual(self.connection.calls, [('get_state', {})] * 3)

    def test_unsent_launch_action_survives_an_initial_connection_failure(self):
        attempts = []
        def connect():
            attempts.append(True)
            if len(attempts) == 1:
                raise OSError('service not ready')
            return self.connection
        self.client = HardwareUIClient(factory=connect, resume_control=True)
        self.start()
        self.assertEqual(len(attempts), 2)
        self.assertEqual(sum(method == 'start_control' for method, _ in self.connection.calls), 1)

    def test_stop_control_returns_pending_then_complete_without_stopping_transport(self):
        self.start()
        original = self.connection.request
        accepted = [False]
        def request(method, params):
            reply = original(method, params)
            if method == 'stop_control':
                reply['accepted'] = accepted[0]
            return reply
        self.connection.request = request
        for expected in (False, True):
            with self.subTest(accepted=expected):
                accepted[0] = expected
                future = self.client.stop_control()
                self.until(future.done)
                self.assertIs(future.result(), expected)
                self.assertFalse(self.connection.closed.is_set())

    def test_explicit_launch_resumes_control_once(self):
        self.client = HardwareUIClient(factory=lambda: self.connection, resume_control=True)
        self.start()
        self.assertEqual(self.connection.calls[:2], [('get_state', {}), ('start_control', {})])
        self.connection.error = OSError('service disconnected')
        self.client.refresh()
        self.until(lambda: bool(self.unavailable))
        self.connection.error = None
        self.until(lambda: self.client.instance is not None)
        self.assertEqual(sum(method == 'start_control' for method, _ in self.connection.calls), 1)

    def setUp(self):
        self.states, self.unavailable, self.events = [], [], []
        self.owner = threading.get_ident()
        self.connection = Connection()
        self.client = HardwareUIClient(factory=lambda: self.connection)

    def start(self):
        self.client.start(lambda value: (self.states.append(value), self.events.append(('state', threading.get_ident()))),
                          lambda: self.unavailable.append(True),
                          lambda: self.events.append(('connected', threading.get_ident())))
        self.addCleanup(self.shutdown)
        self.until(lambda: bool(self.states))

    def shutdown(self):
        self.client.stop()
        if self.connection.gate is not None:
            self.connection.gate.set()
        self.client._thread.join(timeout=5)
        self.assertFalse(self.client._thread.is_alive())

    def until(self, predicate):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            self.client.poll()
            if predicate():
                return
            time.sleep(.01)
        self.fail('hardware UI client did not reach expected state')

    def test_state_precedes_completion_and_every_callback_uses_owner_loop(self):
        self.start()
        future = self.client.set_preference('stand_prompt', True)
        seen = []
        future.add_done_callback(lambda result: seen.append((self.states[-1]['stand_prompt'], threading.get_ident())))
        self.until(future.done)
        future.result()
        self.assertEqual(seen, [(True, self.owner)])
        self.assertTrue(all(owner == self.owner for _, owner in self.events))

    def test_rejected_operation_publishes_valid_state_and_preserves_connection(self):
        self.start()
        self.connection.error = HardwareOperationError('config-write-failed', validated_hardware_state(self.connection.state.to_dict()))
        future = self.client.set_preference('stand_prompt', True)
        self.until(future.done)
        self.assertEqual(future.exception().code, 'config-write-failed')
        self.assertEqual(self.client.instance, 'one')
        self.assertFalse(self.connection.closed.is_set())
        self.assertFalse(self.unavailable)

    def test_stop_invalidates_callbacks_before_failing_futures_without_blocking_on_io(self):
        self.start()
        self.connection.gate = threading.Event()
        future = self.client.set_mode('tent')
        self.assertTrue(self.connection.entered.wait(3))
        failed = []
        future.add_done_callback(lambda result: failed.append(bool(self.unavailable)))
        self.client.stop()
        self.assertEqual(failed, [True])
        self.assertFalse(self.connection.closed.is_set())
        self.connection.gate.set()
        self.assertTrue(self.connection.closed.wait(3))

    def wait_for_queued_result(self):
        deadline = time.monotonic() + 3
        while self.client._inbox.empty() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(self.client._inbox.empty())

    def test_stale_queued_state_never_revives_a_connection_or_completes_an_operation(self):
        now = [100.]
        self.client.clock = lambda: now[0]
        self.start()
        future = self.client.set_preference('stand_prompt', True)
        self.wait_for_queued_result()
        now[0] += 4
        self.client.poll()
        self.assertIsNotNone(future.exception())
        self.assertFalse(self.states[-1]['stand_prompt'])
        self.assertIsNone(self.client.instance)

    def test_queue_and_reconnect_are_bounded_and_no_write_is_replayed(self):
        now = [100.]
        made = []
        def factory():
            connection = self.connection if not made else Connection('two')
            made.append(connection)
            return connection
        self.client = HardwareUIClient(factory=factory, clock=lambda: now[0])
        self.start()
        self.connection.gate = threading.Event()
        futures = [self.client.set_preference('stand_prompt', True) for _ in range(32)]
        self.assertTrue(self.connection.entered.wait(3))
        self.assertIsNotNone(self.client.set_mode('tent').exception())
        now[0] += 6
        self.client.poll()
        self.assertTrue(all(future.done() and future.exception() for future in futures))
        now[0] += 1
        self.client.poll()
        self.assertEqual(len(made), 1)
        self.connection.gate.set()
        self.assertTrue(self.connection.closed.wait(3))
        self.until(lambda: self.client.instance == 'two')
        self.assertFalse(any(method == 'set_preference' for method, _ in made[1].calls))
        self.assertEqual(sum(method == 'set_preference' for method, _ in made[0].calls), 1)

    def test_service_instance_change_invalidates_old_results(self):
        self.start()
        self.connection.state = replace(self.connection.state, instance='replacement')
        future = self.client.set_mode('tent')
        self.until(future.done)
        self.assertIsNotNone(future.exception())
        self.assertIsNone(self.client.instance)
