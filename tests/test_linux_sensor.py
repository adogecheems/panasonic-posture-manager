"""Tests for :mod:`panasonic_posture.linux.service.sensor` with fake data sources."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from collections import deque
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests._test_support import require_linux

require_linux()

from panasonic_posture.linux.hardware import iio
from panasonic_posture.linux.hardware.profile import Profile
from panasonic_posture.linux.service import sensor as sensor_module
from panasonic_posture.linux.service.sensor import (
    IioSampleSource,
    SensorManager,
    SourceUnavailable,
    SysfsSampleSource,
)

PROFILE = SimpleNamespace(
    accel_name="accel_3d",
    mount_matrix=None,
    switch_name=None,
)
VECTOR = (0.0, 0.0, -9.81)


def wait_for(predicate, timeout: float = 5.0, interval: float = 0.002) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class AutoClock:
    """A monotonic clock that advances a little on every reading."""

    def __init__(self, start: float = 100.0, step: float = 0.01) -> None:
        self.value = start
        self.step = step

    def __call__(self) -> float:
        self.value += self.step
        return self.value


class FakeSourceFactory:
    """Factory for :class:`FakeSource` with scripted behaviour."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.opens = 0
        self.closes = 0
        self.reads = 0
        self.fail_open = False
        self.repeat_last = True
        self.empty_wait = 0.005
        self.script: deque[tuple[float, float, float] | None] = deque()
        self.stop = threading.Event()
        self.last: tuple[float, float, float] | None = None

    def __call__(self):
        return FakeSource(self)

    def vector(self, value=VECTOR):
        self.script.append(value)
        return self


class FakeSource:
    def __init__(self, factory: FakeSourceFactory) -> None:
        self.kind = factory.kind
        self._factory = factory

    def open(self) -> None:
        self._factory.opens += 1
        if self._factory.fail_open:
            raise SourceUnavailable(f"{self.kind}: cannot open")

    def read(self):
        factory = self._factory
        factory.reads += 1
        if factory.script:
            vector = factory.script.popleft()
            if vector is not None:
                factory.last = vector
            return vector
        if factory.repeat_last and factory.last is not None:
            return factory.last
        factory.stop.wait(factory.empty_wait)
        return None

    def close(self) -> None:
        self._factory.closes += 1


class SensorTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.stop = threading.Event()
        self.clock = AutoClock()
        self.boot_clock = lambda: 1234.5
        self.iio = FakeSourceFactory("iio")
        self.sysfs = FakeSourceFactory("sysfs")
        self.iio.stop = self.stop
        self.sysfs.stop = self.stop

    def make(self, *, managed=True, monotonic=None) -> SensorManager:
        manager = SensorManager(
            self.stop,
            PROFILE,
            managed,
            monotonic=monotonic or self.clock,
            clock=self.boot_clock,
            iio_factory=self.iio,
            sysfs_factory=self.sysfs,
        )
        self.addCleanup(manager.close)
        return manager


class SourceSelectionTests(SensorTestCase):
    def test_shared_mode_allows_iio_when_sysfs_is_unavailable(self):
        self.sysfs.fail_open = True
        self.iio.vector()
        manager = self.make()
        manager.set_prefer_shared(True)
        manager.start()
        self.assertTrue(wait_for(lambda: manager.reading().source == "iio"))
        self.assertGreater(self.sysfs.opens, 0)
        self.assertIsNone(manager.sensor_error)

    def test_unusable_iio_falls_back_to_sysfs(self) -> None:
        for failure in ("open", "no samples", "nonfinite"):
            with self.subTest(failure=failure):
                iio = FakeSourceFactory("iio")
                iio.fail_open = failure == "open"
                if failure == "nonfinite":
                    iio.vector((0.0, float("inf"), 1.0))
                manager = SensorManager(
                    self.stop, PROFILE, monotonic=AutoClock(),
                    iio_factory=iio, sysfs_factory=FakeSourceFactory("sysfs").vector(),
                )
                with closing(manager):
                    manager.start()
                    self.assertTrue(wait_for(lambda: manager.reading().source == "sysfs"))
                self.assertEqual(manager.source, "sysfs")
                self.assertEqual(manager.reading().vector, VECTOR)
                self.assertGreaterEqual(iio.opens, 1)
                if not iio.fail_open:
                    self.assertGreaterEqual(iio.closes, 1)
                self.assertIsNone(manager.sensor_error)

    def test_prefer_shared_uses_sysfs_and_switches_back_to_iio(self) -> None:
        self.sysfs.vector()
        self.iio.vector((1.0, 0.0, -9.8))
        manager = self.make()
        manager.set_prefer_shared(True)
        manager.start()
        self.assertTrue(wait_for(lambda: manager.source == "sysfs"))
        self.assertEqual(self.iio.opens, 0)
        manager.set_prefer_shared(False)
        self.assertTrue(wait_for(lambda: manager.source == "iio"))
        self.assertGreaterEqual(self.iio.opens, 1)
        self.assertTrue(wait_for(lambda: manager.reading().vector == (1.0, 0.0, -9.8)))
        self.assertEqual(manager.reading().stamp, 1234.5)

    def test_both_sources_failing_is_reported(self) -> None:
        self.iio.fail_open = True
        self.sysfs.fail_open = True
        manager = self.make()
        manager.start()
        self.assertIsNone(manager.reading().vector)
        self.assertTrue(wait_for(lambda: manager.sensor_error is not None))
        # The error text is whichever source failed last; both must be tried.
        self.assertTrue(
            wait_for(lambda: "sysfs:" in (manager.sensor_error or "")),
            manager.sensor_error,
        )
        self.assertEqual(manager.source, "starting")


class SensorLifecycleTests(SensorTestCase):
    def test_managed_false_does_not_acquire(self) -> None:
        manager = self.make(managed=False)
        manager.start()
        self.assertEqual(self.iio.opens, 0)
        self.assertEqual(self.sysfs.opens, 0)
        self.assertEqual(manager.source, "starting")
        self.assertIsNone(manager.reading().vector)

    def test_shutdown_releases_active_reader(self):
        for reason in ("close", "external stop"):
            with self.subTest(reason=reason):
                stop = threading.Event()
                source = FakeSourceFactory("iio").vector()
                manager = SensorManager(stop, PROFILE, iio_factory=source, sysfs_factory=self.sysfs)
                with closing(manager):
                    manager.start()
                    self.assertTrue(wait_for(lambda: manager.reading().vector == VECTOR))
                    if reason == "close":
                        manager.close()
                    else:
                        stop.set()
                    self.assertTrue(wait_for(lambda: source.closes == 1))

    def test_empty_reads_are_cadenced_instead_of_hot_looping(self) -> None:
        self.iio.repeat_last = False
        self.iio.empty_wait = 0.0  # an immediate empty result is the worst case
        manager = self.make()
        manager.start()
        self.assertTrue(wait_for(lambda: self.iio.opens >= 1))
        before = self.iio.reads
        time.sleep(0.3)
        reads = self.iio.reads - before
        # At the 20 Hz cadence this is ~6 reads; without throttling an
        # immediate None result would consume the CPU and produce thousands.
        self.assertLessEqual(reads, 10)
        self.assertGreaterEqual(reads, 3)

    def test_close_is_bounded_while_source_read_blocks(self) -> None:
        release = threading.Event()
        entered = threading.Event()

        def blocking_read():
            entered.set()
            release.wait(5)

        source = mock.Mock(read=blocking_read)
        manager = SensorManager(self.stop, PROFILE, iio_factory=lambda: source, sysfs_factory=self.sysfs)
        self.addCleanup(manager.close)
        self.addCleanup(release.set)
        manager.start()
        self.assertTrue(entered.wait(1))
        with mock.patch.object(sensor_module, "SENSOR_CLOSE_TIMEOUT_SECONDS", 0.1):
            started = time.monotonic()
            manager.close()
            elapsed = time.monotonic() - started
        release.set()
        self.assertLess(elapsed, 0.5)


class ShadowTrialTests(SensorTestCase):
    """The IIO retry must never interrupt the sysfs sample stream."""

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(mock.patch.object(sensor_module, "SENSOR_RETRY_SECONDS", 0.05))
        self.enterContext(mock.patch.object(sensor_module, "IIO_TRIAL_SECONDS", 0.1))

    def test_trial_paces_fast_samples_and_rejects_late_evidence(self):
        for delay, handover in ((0.001, True), (0.15, False)):
            with self.subTest(delay=delay):
                now = 0.
                reads = []

                def advance(seconds):
                    nonlocal now
                    now += seconds

                def read():
                    reads.append(now)
                    advance(0.001 if len(reads) == 1 else delay)
                    return VECTOR

                manager = SensorManager(
                    self.stop, PROFILE, monotonic=lambda: now, iio_factory=lambda: mock.Mock(read=read)
                )
                with closing(manager):
                    manager._publish(sensor_module.SensorSource.SYSFS, (1., 2., -9.))
                    active = manager.reading()
                    trial = manager._trial = sensor_module._IioTrial()
                    trial.cancel.wait = advance
                    manager._run_iio_trial(trial)
                    self.assertEqual(len(reads), 2)
                    self.assertAlmostEqual(reads[1], sensor_module.SENSOR_MIN_READ_INTERVAL_SECONDS)
                    self.assertEqual(trial.source is not None, handover)
                    # Even a successful trial cannot replace an active sample
                    # before the worker accepts the reader and gets a new frame.
                    self.assertEqual(manager.reading(), active)

    def test_failed_trial_keeps_sysfs_stream_gap_free(self):
        # A single frame followed by silence must never take over the stream.
        for fault in ("single frame", "nonfinite"):
            with self.subTest(fault=fault):
                iio = FakeSourceFactory("iio")
                iio.fail_open = True
                iio.repeat_last = False
                manager = SensorManager(
                    threading.Event(), PROFILE, clock=time.monotonic,
                    iio_factory=iio, sysfs_factory=FakeSourceFactory("sysfs").vector(),
                )
                with closing(manager):
                    manager.start()
                    self.assertTrue(wait_for(lambda: manager.reading().source == "sysfs"))
                    if fault == "single frame":
                        iio.vector((1.0, 2.0, -9.8))
                    elif fault == "nonfinite":
                        iio.vector((float("nan"), 0.0, 0.0))
                    iio.fail_open = False
                    self.assertTrue(wait_for(lambda: iio.reads > 0))
                    deadline = time.monotonic() + 0.25
                    while time.monotonic() < deadline:
                        reading = manager.reading()
                        self.assertEqual(reading.source, "sysfs")
                        self.assertLess(time.monotonic() - reading.stamp, 0.15)
                        time.sleep(0.01)
                    self.assertGreater(iio.closes, 0)
                    self.assertIsNone(manager.sensor_error)

    def test_failed_trial_waits_for_backoff_before_retry(self):
        self.iio.fail_open = True
        self.sysfs.vector()
        now = 10.0
        manager = self.make(monotonic=lambda: now)
        manager.start()
        self.assertTrue(wait_for(lambda: manager.reading().source == "sysfs"))
        now += 0.1
        self.assertTrue(wait_for(lambda: self.iio.opens >= 2))
        reads = self.sysfs.reads
        self.assertTrue(wait_for(lambda: self.sysfs.reads > reads + 2))
        self.assertEqual(self.iio.opens, 2)
        now += 0.1
        self.assertTrue(wait_for(lambda: self.iio.opens == 3))

    def test_entering_shared_mode_releases_a_pending_iio_handover(self):
        # Freeze the handover after the reader is transferred but before the worker exits.
        manager = self.make()
        trial = sensor_module._IioTrial()
        trial.source = self.iio()
        trial.source.open()
        manager._trial = trial
        manager.set_prefer_shared(True)
        self.assertEqual(self.iio.closes, 1)

    def test_handover_keeps_one_reader_until_iio_fails(self) -> None:
        # Exercise the complete worker path that produced the real-machine
        # flapping: the first IIO attempt fails, sysfs runs, then a shadow trial
        # succeeds.  The handed-over source must become the only reader.
        self.iio.fail_open = True
        self.iio.vector((1.0, 2.0, -9.8))
        self.sysfs.vector()
        manager = self.make(monotonic=time.monotonic)
        manager.start()
        self.assertTrue(wait_for(lambda: manager.source == "sysfs"))
        self.iio.fail_open = False
        self.assertTrue(wait_for(lambda: manager.reading().source == "iio"))
        self.assertEqual(manager.reading().vector, (1.0, 2.0, -9.8))
        opens = self.iio.opens
        closes = self.iio.closes

        time.sleep(0.2)
        self.assertEqual(manager.source, "iio")
        self.assertEqual(self.iio.opens, opens)
        self.assertEqual(self.iio.closes, closes)
        self.assertIsNone(manager.sensor_error)

        with mock.patch.object(sensor_module, "SENSOR_RETRY_SECONDS", 10):
            self.iio.vector((float("nan"), 0.0, 0.0))
            self.assertTrue(wait_for(lambda: manager.reading().source == "sysfs"))
            self.assertEqual(self.iio.opens, opens)
            self.assertIsNone(manager.sensor_error)


class IioSampleSourceTests(unittest.TestCase):
    def test_stream_end_and_malformed_frames_are_unavailable(self):
        for tail in ([], [(0.0, -9.8)]):
            with self.subTest(tail=tail):
                accel = mock.MagicMock()
                accel.__iter__.return_value = iter([VECTOR, *tail])
                with closing(IioSampleSource(accel)) as source:
                    source.open()
                    self.assertEqual(source.read(), VECTOR)
                    with self.assertRaises(SourceUnavailable):
                        source.read()
                accel.__exit__.assert_called_once()


class SysfsSampleSourceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)
        self.device = self.root / "iio:device0"
        self.device.mkdir()

    def make_device(
        self,
        *,
        name: str = "accel_3d",
        scale: str = "0.1",
        offset: str | None = None,
        raw: tuple[str, str, str] = ("1", "2", "-3"),
    ) -> None:
        (self.device / "name").write_text(name + "\n", encoding="utf-8")
        (self.device / "in_accel_scale").write_text(scale + "\n", encoding="utf-8")
        if offset is not None:
            (self.device / "in_accel_offset").write_text(offset + "\n", encoding="utf-8")
        for axis, value in zip("xyz", raw):
            (self.device / f"in_accel_{axis}_raw").write_text(value + "\n", encoding="utf-8")

    def _assert_vector(self, actual, expected) -> None:
        self.assertEqual(len(actual), 3)
        for got, want in zip(actual, expected):
            self.assertAlmostEqual(got, want, places=9)

    def source(self, **kwargs) -> SysfsSampleSource:
        return SysfsSampleSource(None, root=self.root, **kwargs)

    def test_sysfs_uses_the_iio_root_and_only_explicit_name_preferences(self):
        self.make_device(name="panel", scale="1")
        self.device = self.root / "iio:device1"
        self.device.mkdir()
        self.make_device(scale="2")
        for profile, expected in (
            (Profile(accel_name="accel_3d"), (2., 4., -6.)),
            (Profile(accel_name="panel"), (1., 2., -3.)),
        ):
            with self.subTest(name=profile.accel_name), mock.patch.object(iio, "IIO_ROOT", self.root):
                with closing(SysfsSampleSource(profile)) as source:
                    source.open()
                    self._assert_vector(source.read(), expected)
        with self.assertRaises(SourceUnavailable):
            SysfsSampleSource(Profile(), root=self.root).open()

    def test_incomplete_default_device_cannot_hide_a_usable_sensor(self):
        self.make_device(name="panel")
        junk = self.root / "iio:device1"
        junk.mkdir()
        (junk / "name").write_text("accel_3d\n", encoding="utf-8")
        for profile in (Profile(), Profile(accel_name="accel_3d")):
            with self.subTest(name=profile.accel_name), closing(
                SysfsSampleSource(profile, root=self.root)
            ) as source:
                source.open()
                self._assert_vector(source.read(), (0.1, 0.2, -0.3))

    def test_scales_the_single_usable_generic_accelerometer(self) -> None:
        self.make_device(name="kxcjk1013", offset="1")
        junk = self.root / "iio:device1"
        junk.mkdir()
        (junk / "name").write_bytes(b"\xff\xfe broken\n")
        source = self.source()
        source.open()
        self._assert_vector(source.read(), (0.2, 0.3, -0.2))
        source.close()

    def test_profile_mount_takes_precedence_over_device_and_identity(self):
        self.make_device()
        rotation = "0,-1,0,1,0,0,0,0,1"
        identity = (1, 0, 0, 0, 1, 0, 0, 0, 1)
        for device, override, expected in (
            (rotation, None, (-0.2, 0.1, -0.3)),
            (rotation, identity, (0.1, 0.2, -0.3)),
            ("1 2 3", None, (0.1, 0.2, -0.3)),
        ):
            with self.subTest(device=device, override=override):
                (self.device / "in_accel_mount_matrix").write_text(device)
                source = SysfsSampleSource(SimpleNamespace(mount_matrix=override), root=self.root)
                source.open()
                self._assert_vector(source.read(), expected)

    def test_ambiguous_generic_devices_are_unavailable(self) -> None:
        self.make_device(name="kxcjk1013")
        second = self.root / "iio:device1"
        second.mkdir()
        (second / "name").write_text("bmi160\n", encoding="utf-8")
        for axis, value in zip("xyz", ("1", "2", "3")):
            (second / f"in_accel_{axis}_raw").write_text(value + "\n", encoding="utf-8")
        (second / "in_accel_scale").write_text("0.1\n", encoding="utf-8")
        with self.assertRaises(SourceUnavailable):
            self.source().open()

    def test_invalid_scale_is_unavailable(self):
        for scale in ("not-a-number", "0", "nan"):
            with self.subTest(scale=scale):
                self.make_device(scale=scale)
                with self.assertRaises(SourceUnavailable):
                    self.source().open()

    def test_sample_read_error_is_unavailable(self) -> None:
        self.make_device()
        source = self.source()
        source.open()
        (self.device / "in_accel_y_raw").unlink()
        with self.assertRaises(SourceUnavailable):
            source.read()

    def test_slow_sample_aborts_on_the_first_late_axis(self):
        self.make_device()
        for times in ((10.0, 12.0), (10.0, 10.1, 10.2, 12.0)):
            with self.subTest(times=times):
                source = self.source(monotonic=iter(times).__next__)
                source.open()
                with self.assertRaisesRegex(SourceUnavailable, "slow sensor"):
                    source.read()
