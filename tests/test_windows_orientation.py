"""Optional Windows direction acquisition without hardware or display writes."""
import unittest
from datetime import datetime, timezone

from panasonic_posture.windows.hardware.sensor import WindowsSensor, IDENTITY
from panasonic_posture.windows.hardware.orientation import OrientationTracker, OrientationError


def direction(value=0, **changes):
    result = dict(device='orientation-1', candidates=['orientation-1'], value=value, reading_transform=0)
    result.update(changes)
    return result


class OrientationTests(unittest.TestCase):
    def test_missing_ambiguous_changed_or_transformed_sources_are_rejected(self):
        for value in (None, direction(True), direction(6), direction(-1), direction(1.),
                      direction(candidates=[]), direction(candidates=['orientation-1', 'other']),
                      direction(device='other', candidates=['other']), direction(reading_transform=1),
                      direction(reading_transform=False)):
            tracker = OrientationTracker()
            tracker.accept(direction(), stamp=50.)
            with self.subTest(value=value), self.assertRaises(OrientationError): tracker.accept(value, stamp=51.)
            self.assertFalse(tracker.info.ready)
            self.assertIsNone(tracker.latest)

    def test_retry_preserves_identity_and_repeated_samples_cannot_change_direction(self):
        tracker = OrientationTracker()
        first = tracker.accept(direction(1), stamp=50.)
        self.assertEqual(tracker.accept(direction(3), stamp=50.), first)
        tracker.reset()
        self.assertIsNone(tracker.latest)
        with self.assertRaises(OrientationError): tracker.accept(direction(device='other', candidates=['other']), stamp=51.)
        tracker.accept(direction(), stamp=51.)
        for stamp in (50., float('nan'), True):
            with self.assertRaises(OrientationError): tracker.accept(direction(), stamp=stamp)


class CompanionAcquisitionTests(unittest.TestCase):
    def setUp(self):
        self.now = 50.
        self.sensor = WindowsSensor(mount_matrix=IDENTITY, include_orientation=True, clock=lambda: self.now)
        self.addCleanup(self.sensor.close)

    def publish(self, stamp=1000., orientation=None, *, received=50., wall=1000.1):
        if isinstance(orientation, dict):
            orientation = dict(orientation)
            orientation.setdefault('observed_at', datetime.fromtimestamp(wall, timezone.utc).isoformat())
        frame = dict(version=1, device='accelerometer-1', candidates=['accelerometer-1'],
            minimum_report_interval_ms=10, x=0., y=0., z=-1.,
            timestamp=datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
            observed_at=datetime.fromtimestamp(wall, timezone.utc).isoformat(), orientation=orientation)
        self.sensor._publish(frame, received, wall)
        return frame

    def test_source_clock_freshness_and_default_opt_in_are_independent_of_display(self):
        frame = self.publish(orientation=direction(4))
        self.assertTrue(self.sensor.info.ready)
        self.assertEqual(self.sensor.orientation().value, 4)
        self.assertAlmostEqual(self.sensor.orientation().stamp, self.now)
        self.assertLess(self.sensor.reading().stamp, self.sensor.orientation().stamp)
        self.assertTrue(self.sensor.orientation_info.ready)
        other = WindowsSensor(mount_matrix=IDENTITY, clock=lambda: self.now)
        self.addCleanup(other.close)
        other._publish(frame, 50., 1000.1)
        self.assertIsNone(other.orientation())
        self.now = 53.
        self.assertIsNone(self.sensor.orientation())
        self.assertFalse(self.sensor.orientation_info.ready)

    def test_optional_failure_does_not_break_posture_and_cached_acceleration_cannot_renew_direction(self):
        self.publish(orientation=direction(1))
        initial = self.sensor.orientation()
        self.now = 50.5
        self.publish(orientation=direction(3), received=50.5, wall=1000.6)
        self.assertEqual(self.sensor.orientation(), initial)
        self.publish(1000.5, orientation=direction(2, reading_transform=1), received=50.5, wall=1000.6)
        self.assertTrue(self.sensor.info.ready)
        self.assertIsNone(self.sensor.orientation())
        self.assertFalse(self.sensor.orientation_info.ready)

if __name__ == '__main__': unittest.main()
