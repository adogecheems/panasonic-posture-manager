"""Windows acquisition boundaries: real timestamps, fake clocks and processes."""
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import queue
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from panasonic_posture.windows.hardware.sensor import SampleTracker, SensorError, PowerShellSource, WindowsSensor

IDENTITY = (1., 0., 0., 0., 1., 0., 0., 0., 1.)


def frame(stamp=1000., **changes):
    value = dict(version=1, device='sensor-1', minimum_report_interval_ms=10,
                 timestamp=datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
                 observed_at=datetime.fromtimestamp(stamp + .02, timezone.utc).isoformat(),
                 candidates=['sensor-1'], x=0., y=0., z=-1.)
    value.update(changes)
    return value


class SampleTrackerTests(unittest.TestCase):
    def tracker(self, matrix=IDENTITY):
        return SampleTracker(mount_matrix=matrix)

    def test_maps_sample_age_to_engine_clock_and_mount_coordinates(self):
        tracker = self.tracker((0., -1., 0., 1., 0., 0., 0., 0., 1.))
        reading = tracker.accept(frame(x=1., z=0.), received_at=50., wall_time=1000.1)
        self.assertAlmostEqual(reading.stamp, 49.9)
        self.assertAlmostEqual(reading.vector[1], 9.80665)
        self.assertAlmostEqual(reading.vector[0], 0.)
        self.assertEqual(tracker.info.device, 'sensor-1')

    def test_duplicate_samples_never_renew_freshness(self):
        tracker = self.tracker()
        first = tracker.accept(frame(), received_at=50., wall_time=1000.1)
        second = tracker.accept(frame(observed_at=datetime.fromtimestamp(1000.52, timezone.utc).isoformat()),
                                received_at=50.5, wall_time=1000.6)
        self.assertEqual(first, second)
        with self.assertRaises(SensorError):
            tracker.accept(frame(), received_at=53., wall_time=1003.1)

    def test_rejects_future_old_reordered_and_clock_jump_samples(self):
        for bad, now, wall in ((frame(1001.), 50., 1000.1), (frame(990.), 50., 1000.1),
                               (frame(999.9), 50.1, 1000.2), (frame(1000.2), 50.2, 1100.3)):
            tracker = self.tracker()
            tracker.accept(frame(), received_at=50., wall_time=1000.1)
            with self.subTest(bad=bad), self.assertRaises(SensorError):
                tracker.accept(bad, received_at=now, wall_time=wall)

    def test_refuses_ambiguous_changed_and_forged_identity(self):
        for changes in ({'candidates': []}, {'candidates': ['sensor-1', 'sensor-2']},
                        {'candidates': ['sensor-2']}, {'candidates': ['sensor-1', 'sensor-1']},
                        {'candidates': 'sensor-1'}, {'device': 'sensor-2', 'candidates': ['sensor-2']}):
            tracker = self.tracker()
            tracker.accept(frame(), received_at=50., wall_time=1000.1)
            with self.subTest(changes=changes), self.assertRaises(SensorError):
                tracker.accept(frame(1000.1, **changes), received_at=50.1, wall_time=1000.2)

    def test_profile_hint_narrows_only_ambiguous_standard_accelerometers(self):
        for hint, devices, names in (
            ('panel', ['sensor-2', 'sensor-1'], ['base', 'panel']),
            ('sensor-1', ['sensor-1', 'sensor-2'], ['same', 'same']),
            ('obsolete', ['sensor-1'], ['renamed']),
        ):
            with self.subTest(hint=hint):
                tracker = SampleTracker(mount_matrix=IDENTITY, accel_name=hint)
                sample = frame(candidates=devices, candidate_names=names)
                tracker.accept(sample, received_at=50., wall_time=1000.1)
                self.assertEqual(tracker.info.device, 'sensor-1')

    def test_rejects_ambiguous_or_inconsistent_enumeration_with_a_hint(self):
        cases = (
            ('missing hint', '', ['sensor-1', 'sensor-2'], ['panel', 'base']),
            ('substring', 'panel', ['sensor-1', 'sensor-2'], ['panel A', 'base']),
            ('similar name', 'Panel', ['sensor-1', 'sensor-2'], ['panel', 'base']),
            ('duplicate name', 'panel', ['sensor-1', 'sensor-2'], ['panel', 'panel']),
            ('duplicate ID', 'panel', ['sensor-1', 'sensor-1'], ['panel', 'base']),
            ('ID and name collide', 'sensor-1', ['sensor-1', 'sensor-2'], ['panel', 'sensor-1']),
            ('wrong open device', 'panel', ['sensor-1', 'sensor-2'], ['base', 'panel']),
            ('missing name', 'panel', ['sensor-1', 'sensor-2'], ['panel']),
            ('invalid ID', 'panel', ['sensor-1', None], ['panel', 'base']),
            ('invalid name', 'panel', ['sensor-1', 'sensor-2'], ['panel', 1]),
        )
        for case, hint, devices, names in cases:
            with self.subTest(case=case):
                tracker = SampleTracker(mount_matrix=IDENTITY, accel_name=hint)
                with self.assertRaises(SensorError):
                    tracker.accept(frame(candidates=devices, candidate_names=names),
                                   received_at=50., wall_time=1000.1)
                self.assertFalse(tracker.info.ready)

    def test_explicit_orthonormal_mount_and_strict_timestamps(self):
        for matrix in (None, [1.] * 9, (-1., 0., 0., 0., 1., 0., 0., 0., .9)):
            with self.subTest(matrix=matrix), self.assertRaises(ValueError):
                self.tracker(matrix)
        # Axis mounting can change handedness. A user calibration cannot.
        tracker = self.tracker((-1., 0., 0., 0., 1., 0., 0., 0., 1.))
        reading = tracker.accept(frame(x=1., z=0.), received_at=50., wall_time=1000.1)
        self.assertAlmostEqual(reading.vector[0], -9.80665)
        for changes in ({'timestamp': '2026-11-08'}, {'observed_at': 'bad'},
                        {'observed_at': datetime.fromtimestamp(999., timezone.utc).isoformat()},
                        {'x': True}, {'x': float('nan')}):
            with self.subTest(changes=changes), self.assertRaises(SensorError):
                self.tracker().accept(frame(**changes), received_at=50., wall_time=1000.1)


class SourceTests(unittest.TestCase):
    def test_non_windows_never_spawns_powershell(self):
        with patch('panasonic_posture.windows.hardware.sensor.sys.platform', 'linux'), \
             patch('panasonic_posture.windows.hardware.sensor.subprocess.Popen') as spawn:
            with self.assertRaises(SensorError):
                PowerShellSource()
        spawn.assert_not_called()

    @patch('panasonic_posture.windows.hardware.sensor.SAMPLE_MAX_AGE', 1.25)
    def test_script_rechecks_identity_at_sample_expiry_without_sensor_writes_or_shell(self):
        import base64
        process = SimpleNamespace(stdout=io.BytesIO(b''), poll=lambda: 0, wait=lambda timeout: 0)
        for enabled in (False, True):
            with patch('panasonic_posture.windows.hardware.sensor.sys.platform', 'win32'), \
                 patch('panasonic_posture.windows.hardware.sensor._parent_start_time', return_value=123), \
                 patch('panasonic_posture.windows.hardware.sensor.subprocess.Popen', return_value=process) as spawn:
                process.stdout = io.BytesIO(b'')
                source = PowerShellSource(include_orientation=enabled)
                source.close()
                arguments = spawn.call_args.args[0]
                script = base64.b64decode(arguments[-1]).decode('utf-16-le')
                self.assertEqual('SimpleOrientationSensor' in script, enabled)
                self.assertNotIn('__ORIENTATION_', script)
                self.assertIn('$sampleMaxAgeSeconds=1.25', script)
                self.assertEqual(script.count('$identityCheck.Elapsed.TotalSeconds -ge $sampleMaxAgeSeconds'), 2)
                self.assertIn('$enumerationTimeoutMs=2000', script)
                self.assertEqual(script.count('$task.Wait($enumerationTimeoutMs)'), 2 if enabled else 1)
                self.assertNotRegex(script, r'\.(ReportInterval|ReadingTransform)\s*=')
                self.assertNotIn('shell', spawn.call_args.kwargs)

    def test_device_hint_is_data_and_only_enumerated_ids_can_be_opened(self):
        import base64
        hint = "Panel '$(test)\\加速度"
        process = SimpleNamespace(stdout=io.BytesIO(b''), poll=lambda: 0)
        with patch('panasonic_posture.windows.hardware.sensor.sys.platform', 'win32'), \
             patch('panasonic_posture.windows.hardware.sensor._parent_start_time', return_value=123), \
             patch('panasonic_posture.windows.hardware.sensor.subprocess.Popen', return_value=process) as spawn:
            sensor = WindowsSensor(mount_matrix=IDENTITY, accel_name=hint)
            self.addCleanup(sensor.close)
            sensor.source_factory().close()
        script = base64.b64decode(spawn.call_args.args[0][-1]).decode('utf-16-le')
        self.assertNotIn(hint, script)
        self.assertEqual(spawn.call_args.kwargs['env']['PPM_ACCEL_HINT'], hint)
        self.assertIn('::FromIdAsync($selectedId)', script)
        self.assertIn('$openTask.Wait($enumerationTimeoutMs)', script)
        self.assertIn('candidate_names=$names', script)

    def test_process_frames_are_bounded_and_eof_is_a_failure(self):
        payload = json.dumps(frame()).encode() + b'\n'
        process = SimpleNamespace(stdout=io.BytesIO(payload), pid=123,
            poll=lambda: 0, wait=lambda timeout: 0)
        with patch('panasonic_posture.windows.hardware.sensor.sys.platform', 'win32'), \
             patch('panasonic_posture.windows.hardware.sensor._parent_start_time', return_value=123), \
             patch('panasonic_posture.windows.hardware.sensor.subprocess.Popen', return_value=process) as spawn:
            source = PowerShellSource()
            try:
                value, _, _ = source.read(timeout=2)
                self.assertEqual(value['device'], 'sensor-1')
                with self.assertRaises(SensorError):
                    source.read(timeout=2)
            finally:
                source.close()
        self.assertNotIn('shell', spawn.call_args.kwargs)
        self.assertTrue(Path(spawn.call_args.args[0][0]).name.endswith('powershell.exe'))

    def test_oversized_or_invalid_frame_is_rejected(self):
        for payload in (b'x' * 65537, b'{"version":1,"version":1}\n'):
            process = SimpleNamespace(stdout=io.BytesIO(payload), poll=lambda: 0, wait=lambda timeout: 0)
            with patch('panasonic_posture.windows.hardware.sensor.sys.platform', 'win32'), \
                 patch('panasonic_posture.windows.hardware.sensor._parent_start_time', return_value=123), \
                 patch('panasonic_posture.windows.hardware.sensor.subprocess.Popen', return_value=process):
                source = PowerShellSource()
                try:
                    with self.assertRaises(SensorError):
                        source.read(timeout=2)
                finally:
                    source.close()


class ManagerTests(unittest.TestCase):
    def test_acquisition_clock_tolerance_does_not_extend_published_sample_lifetime(self):
        observed = datetime.fromtimestamp(1000., timezone.utc).isoformat()
        for offset, accepted in ((.049, True), (.051, False), (-2., True), (-2.001, False)):
            with self.subTest(offset=offset):
                now = 50.
                sensor = WindowsSensor(mount_matrix=IDENTITY, clock=lambda: now)
                self.addCleanup(sensor.close)
                sample = frame(1000. + offset, observed_at=observed)
                if not accepted:
                    with self.assertRaises(SensorError):
                        sensor._publish(sample, now, 1000.)
                    continue
                sensor._publish(sample, now, 1000.)
                self.assertEqual(sensor.reading().stamp, min(now, now + offset))
                now += -.001 if offset > 0 else .001
                self.assertFalse(sensor.info.ready)
                self.assertFalse(sensor.reading().valid)

    def test_live_stream_can_supply_a_fresh_frame_after_sleep(self):
        for fresh in (True, False):
            with self.subTest(fresh=fresh):
                now = [50.]
                source = Mock()
                manager = WindowsSensor(mount_matrix=IDENTITY, source_factory=lambda: source,
                                        clock=lambda: now[0])
                def samples():
                    yield frame(), 50., 1000.02
                    now[0] += 60.
                    yield frame(), now[0], 1060.02
                    self.assertFalse(manager.reading().valid)
                    now[0] += .1
                    if fresh:
                        yield frame(1060.1), now[0], 1060.12
                        self.assertTrue(manager.reading().valid)
                    else:
                        yield frame(), now[0], 1060.12
                        now[0] += 1.
                        yield frame(), now[0], 1061.12
                        self.fail('stale stream outlived its recovery window')
                    manager._stop.set()
                    raise queue.Empty
                source.read.side_effect = samples()
                source.close.side_effect = manager._stop.set
                manager._run()
                self.assertEqual(source.read.call_count, 4)
                source.close.assert_called_once()

    def until(self, predicate):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if predicate():
                return
            threading.Event().wait(.01)
        self.fail('sensor worker did not reach the expected state')

    def test_failure_retry_pins_identity_and_close_releases_the_source(self):
        class Source:
            def __init__(self):
                self.frames = queue.Queue()
                self.closed = threading.Event()

            def read(self, *, timeout):
                item = self.frames.get(timeout=timeout)
                if isinstance(item, Exception):
                    raise item
                return item

            def publish(self, **changes):
                wall, mono = time.time(), time.monotonic()
                self.frames.put((frame(wall - .02, **changes), mono, wall))

            def close(self):
                self.closed.set()

        sources = []

        def factory():
            source = Source()
            sources.append(source)
            return source

        sensor = WindowsSensor(mount_matrix=IDENTITY, source_factory=factory, accel_name='panel')
        self.addCleanup(sensor.close)
        sensor.start()
        self.until(lambda: len(sources) == 1)
        wall, mono = time.time(), time.monotonic()
        sources[0].frames.put((frame(wall - 60., observed_at=datetime.fromtimestamp(
            wall, timezone.utc).isoformat()), mono, wall))
        self.until(lambda: sensor.info.error == 'sensor sample is old or from the future')
        self.assertFalse(sensor.reading().valid)
        self.assertEqual(len(sources), 1)
        self.assertFalse(sources[0].closed.is_set())
        sources[0].publish()
        self.until(lambda: sensor.info.ready)
        sources[0].frames.put(SensorError('injected disconnect'))
        self.until(lambda: sensor.info.error == 'injected disconnect')
        self.assertFalse(sensor.reading().valid)
        self.assertTrue(sources[0].closed.wait(2))
        self.until(lambda: len(sources) == 2)
        sources[1].publish(device='replacement', candidates=['replacement', 'base'],
                           candidate_names=['panel', 'other'])
        self.until(lambda: sensor.info.error == 'accelerometer identity changed')
        self.assertFalse(sensor.reading().valid)
        self.until(lambda: len(sources) == 3)
        sources[2].publish(candidates=['base', 'sensor-1'], candidate_names=['other', 'panel'])
        self.until(lambda: sensor.info.ready)
        sensor.close()
        self.assertTrue(sources[2].closed.is_set())
        self.assertFalse(sensor.info.ready)
        self.assertFalse(sensor.reading().valid)


if __name__ == '__main__':
    unittest.main()
