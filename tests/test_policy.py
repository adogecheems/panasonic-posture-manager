"""Tests for the pure posture policy state machine.

Exercise transitions using timestamped gravity samples and the physical switch.
"""

import math
import unittest

from panasonic_posture.model import SensorReading
from panasonic_posture.policy import (
    MODE_DISABLED,
    MODE_HARDWARE,
    MODE_LAPTOP,
    MODE_STAND,
    MODE_STAND_PROMPT,
    MODE_TENT,
    MODE_TENT_PROMPT,
    Policy,
    PolicyConfig,
    geometry,
    in_tent_zone,
)

GRAVITY = 9.80665


def accel_vector(pitch=0.0, magnitude=GRAVITY, roll=0.0):
    """Gravity vector in the device frame for a pitch/roll pose."""

    roll_radians = math.radians(roll)
    pitch_radians = math.radians(pitch)
    return (
        magnitude * math.sin(roll_radians),
        -magnitude * math.cos(roll_radians) * math.sin(pitch_radians),
        -magnitude * math.cos(roll_radians) * math.cos(pitch_radians),
    )


def sample(pitch=0.0, magnitude=GRAVITY, roll=0.0, stamp=0.0):
    return SensorReading(
        vector=accel_vector(pitch, magnitude, roll),
        stamp=stamp,
        source="iio",
    )


INVALID_VECTORS = {
    "missing": None,
    "zero": (0., 0., 0.),
    "nan": (float("nan"), 0., -GRAVITY),
    "overrange": (0., 0., -20.),
    "underrange": (0., 0., -2.),
}


class GeometryTests(unittest.TestCase):
    def test_gravity_direction_and_angles(self):
        for pitch in (0., 80., -90.):
            with self.subTest(pitch=pitch):
                unit, magnitude, angle, roll, flat = geometry(accel_vector(pitch))
                self.assertAlmostEqual(math.hypot(*unit), 1.)
                self.assertAlmostEqual(magnitude, GRAVITY)
                self.assertAlmostEqual(angle, pitch)
                self.assertAlmostEqual(roll, 0.)
                self.assertAlmostEqual(flat, abs(pitch))

    def test_sideways_has_no_pitch(self):
        _, _, pitch, roll, flat = geometry((GRAVITY, 0.0, 0.0))
        self.assertIsNone(pitch)
        self.assertAlmostEqual(roll, 90.0)
        self.assertAlmostEqual(flat, 90.0)

    def test_invalid_input_raises_value_error(self):
        for bad in (
            None,
            (),
            (1.0, 2.0),
            (float("nan"), 0.0, 0.0),
            (float("inf"), 0.0, 0.0),
            (10**400, 0.0, 0.0),
            (0.0, 0.0, 0.0),
            "not-a-vector",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    geometry(bad)

    def test_tent_zone_boundaries(self):
        self.assertFalse(in_tent_zone(None, 0.0))
        self.assertTrue(in_tent_zone(65.0, 0.0))
        self.assertTrue(in_tent_zone(115.0, 0.0))
        self.assertTrue(in_tent_zone(80.0, 25.0))
        self.assertTrue(in_tent_zone(80.0, -25.0))
        self.assertFalse(in_tent_zone(80.0, 25.5))
        self.assertFalse(in_tent_zone(64.9, 0.0))
        self.assertFalse(in_tent_zone(115.1, 0.0))


class PolicyTestCase(unittest.TestCase):
    def setUp(self):
        self.reset_policy()
        # Most transitions under test start from an established laptop run.
        # Cold-start behaviour is covered separately below.
        self.hold(0.0)

    def reset_policy(self, **timing):
        self.config = PolicyConfig(**timing)
        self.policy = Policy(self.config)
        self.now = 0.0

    def step(self, pitch=0., hardware=False, *, dt=0.1, magnitude=GRAVITY, roll=0., **preferences):
        self.now += dt
        self.policy.update(self.now, sample(pitch, magnitude, roll, stamp=self.now),
                           hardware, **preferences)
        return self.policy.mode

    def hold(self, pitch=0., hardware=False, *, seconds=2.5, dt=0.1, **options):
        for _ in range(max(1, round(seconds / dt))):
            self.step(pitch, hardware, dt=dt, **options)
        return self.policy.mode

    def feed_invalid(self, kind, dt=0.1):
        self.now += dt
        vector = INVALID_VECTORS[kind]
        # Bad vectors carry current timestamps, so staleness alone cannot reject them.
        reading = SensorReading(vector, self.now if vector is not None else None, "iio")
        self.policy.update(self.now, reading, False)
        return self.policy.mode


class SoftwareTransitionTests(PolicyTestCase):
    def start_tent_transfer(self):
        self.reset_policy()
        self.hold(80.0)
        self.step(175.0, dt=0.6)
        self.step(175.0, dt=0.6)
        self.assertEqual(self.policy.mode, MODE_TENT)

    def test_software_postures_switch_without_laptop_or_prompt(self):
        for start, finish, path, expected in (
            (80.0, 175.0, [120.0, 135.0, 150.0, 165.0], MODE_STAND),
            (175.0, 80.0, [125.0, 110.0, 125.0, 110.0], MODE_TENT),
        ):
            for dt in (0.1, 0.6):
                with self.subTest(start=start, dt=dt):
                    self.reset_policy()
                    self.hold(start)
                    modes = [self.step(pitch, dt=dt, stand_prompt=True)
                             for pitch in path + [finish] * 30]
                    self.assertEqual(modes[-1], expected)
                    self.assertTrue(set(modes) <= {MODE_TENT, MODE_STAND}, modes)
                    self.assertIsNone(self.policy.pending_prompt)

    def test_abandoned_transfer_still_releases_for_laptop(self):
        self.start_tent_transfer()
        self.hold(0.0)
        self.assertEqual(self.policy.mode, MODE_LAPTOP)

    def test_fold_grace_avoids_a_temporary_laptop_before_the_switch_fires(self):
        for folded, expected in ((True, MODE_HARDWARE), (False, MODE_LAPTOP)):
            with self.subTest(folded=folded):
                self.reset_policy()
                self.hold(80.)
                for _ in range(15):
                    self.assertEqual(self.step(0.), MODE_TENT)
                self.assertEqual(self.hold(0., folded, seconds=0.7), expected)

    def test_pending_transfer_never_masks_hardware_or_sensor_loss(self):
        for hardware, expected in ((True, MODE_HARDWARE), (None, MODE_DISABLED)):
            with self.subTest(hardware=hardware):
                self.start_tent_transfer()
                self.step(175.0, hardware=hardware)
                self.assertEqual(self.policy.mode, expected)
        self.start_tent_transfer()
        self.feed_invalid("missing", dt=self.config.stale_seconds + 0.1)
        self.assertEqual(self.policy.mode, MODE_DISABLED)

    def test_disabling_tent_during_transfer_releases_immediately(self):
        self.start_tent_transfer()
        self.step(175.0, tent_enabled=False)
        self.assertEqual(self.policy.mode, MODE_LAPTOP)


class StartupTests(PolicyTestCase):
    def test_only_a_fresh_stable_pose_is_adopted_at_startup_or_resume(self):
        for resume in (False, True):
            for pitch, expected in ((0., MODE_LAPTOP), (80., MODE_TENT), (175., MODE_STAND)):
                with self.subTest(resume=resume, pitch=pitch):
                    self.reset_policy()
                    if resume:
                        self.hold(175.)
                        self.policy.reset_after_suspend()
                    self.assertEqual(self.feed_invalid("missing"), MODE_DISABLED)
                    modes = [self.step(pitch, stand_prompt=True) for _ in range(12)]
                    self.assertEqual(modes[0], MODE_DISABLED)
                    self.assertEqual(modes[-1], expected)
                    self.assertEqual(set(modes), {MODE_DISABLED, expected})
                    self.assertIsNone(self.policy.pending_notification)


class PostureClassificationTests(PolicyTestCase):
    def test_confirmed_tent_holds_outside_entry_zone_until_laptop(self):
        self.assertEqual(self.hold(80.), MODE_TENT_PROMPT)
        self.assertTrue(self.policy.confirm(self.policy.pending_notification))
        self.assertEqual(self.hold(55.), MODE_TENT)
        self.assertEqual(self.hold(0.), MODE_LAPTOP)

    def test_opposite_vertical_is_not_tent(self):
        self.hold(-90.0)
        self.assertEqual(self.policy.mode, MODE_LAPTOP)

    def test_unknown_hardware_blocks(self):
        self.hold(180.0, hardware=None)
        self.assertEqual(self.policy.mode, MODE_DISABLED)

    def test_hardware_wins_even_with_missing_or_malformed_samples(self):
        for vector in (None, (0, None, 9.81), (10**400, 0, 0)):
            with self.subTest(vector=vector):
                self.reset_policy()
                self.hold(0.0)
                for now in (4., 40.):
                    self.policy.update(now, SensorReading(vector, now), True)
                    self.assertEqual(self.policy.mode, MODE_HARDWARE)

    def test_unfold_waits_for_a_stable_pose_without_laptop_fallback(self):
        for dt in (0.1, 0.5):
            for pitch, expected in ((175., MODE_STAND), (80., MODE_TENT)):
                with self.subTest(dt=dt, pitch=pitch):
                    self.reset_policy()
                    self.hold(180., hardware=True)
                    self.assertFalse(self.policy.posture_pending)
                    self.assertEqual(self.step(pitch, dt=dt, stand_prompt=True), MODE_DISABLED)
                    self.assertTrue(self.policy.posture_pending)
                    modes = [self.step(pitch, dt=dt, stand_prompt=True) for _ in range(20)]
                    self.assertEqual(modes[-1], expected)
                    self.assertTrue(set(modes) <= {MODE_DISABLED, expected})
                    self.assertFalse(self.policy.posture_pending)
                    self.assertIsNone(self.policy.pending_notification)

    def test_hardware_release_respects_disabled_tent_mode(self):
        self.hold(180.0, hardware=True)
        self.hold(80.0, tent_enabled=False)
        self.assertEqual(self.policy.mode, MODE_LAPTOP)
        self.assertIsNone(self.policy.pending_notification)

    def test_suspend_cancels_pending_hardware_release(self):
        self.hold(180.0, hardware=True)
        self.step(175.0)
        self.policy.reset_after_suspend()
        self.assertFalse(self.policy.posture_pending)
        self.hold(0.0)
        self.hold(80.0)
        self.assertEqual(self.policy.mode, MODE_TENT_PROMPT)

    def test_unfold_cannot_reuse_missing_or_pre_release_samples(self):
        for missing in (False, True):
            with self.subTest(missing=missing):
                self.reset_policy()
                self.hold(175., hardware=True)
                reading = SensorReading() if missing else sample(175., stamp=self.now)
                for dt in (0.1, 1., self.config.stale_seconds):
                    self.now += dt
                    self.policy.update(self.now, reading, False)
                    self.assertEqual(self.policy.mode, MODE_DISABLED)
                    self.assertFalse(self.policy.stable)
                self.assertFalse(self.policy.posture_pending)
                self.assertEqual(self.hold(175.), MODE_STAND)

    def test_hardware_release_through_unknown_switch_rebuilds_stable_run(self):
        self.hold(180.0, hardware=True)
        self.hold(175.0, hardware=None)
        self.assertEqual(self.policy.mode, MODE_DISABLED)
        self.assertEqual(self.step(175.0), MODE_DISABLED)
        self.assertFalse(self.policy.stable)
        self.hold(175.0)
        self.assertEqual(self.policy.mode, MODE_STAND)

    def test_hardware_reentry_cancels_unconfirmed_release(self):
        self.hold(180.0, hardware=True)
        self.step(175.0)
        self.assertEqual(self.step(175.0, hardware=True), MODE_HARDWARE)
        self.assertEqual(self.step(0.0), MODE_DISABLED)
        self.hold(0.0)
        self.assertEqual(self.policy.mode, MODE_LAPTOP)
        self.hold(80.0)
        self.assertEqual(self.policy.mode, MODE_TENT_PROMPT)

    def test_old_notification_cannot_confirm(self):
        self.hold(80.0)
        stale_epoch = self.policy.epoch
        self.hold(175.0)
        self.assertEqual(self.policy.mode, MODE_STAND)
        self.assertFalse(self.policy.confirm(stale_epoch))
        self.assertEqual(self.policy.mode, MODE_STAND)

    def test_stand_survives_an_iio_to_sysfs_handoff(self):
        self.hold(175.0)
        self.assertEqual(self.policy.mode, MODE_STAND)

        # Live traces showed a 2.3 second IIO silence before sysfs supplied
        # the next sample.  That must not release the stand takeover, even
        # though it exceeds the old two-second stale window.
        for _ in range(23):
            self.feed_invalid("missing")
        self.assertEqual(self.policy.mode, MODE_STAND)

        self.hold(175.0)
        self.assertEqual(self.policy.mode, MODE_STAND)

    def test_wrap_does_not_exit_stand(self):
        self.hold(179.0)
        self.assertEqual(self.policy.mode, MODE_STAND)
        for _ in range(30):
            self.step(-179.0)
            self.step(179.0)
        self.assertEqual(self.policy.mode, MODE_STAND)

    def test_sideways_and_invalid_force_do_not_trigger(self):
        self.assertEqual(self.hold(0., roll=90.), MODE_LAPTOP)
        self.assertEqual(self.hold(80., magnitude=20.), MODE_LAPTOP)

    def test_motion_and_short_visit_do_not_prompt(self):
        for index in range(60):
            self.step(68.0 if index % 2 else 110.0)
        self.assertEqual(self.policy.mode, MODE_LAPTOP)
        self.hold(80.0, seconds=0.5)
        self.assertEqual(self.policy.mode, MODE_LAPTOP)

    def test_stand_holds_through_noise_but_not_a_settled_departure(self):
        self.assertEqual(self.hold(175.), MODE_STAND)
        self.assertEqual(self.hold(135.), MODE_STAND)
        for _ in range(12):
            self.assertEqual(self.step(120.), MODE_STAND)
        self.assertEqual(self.hold(175.), MODE_STAND)
        self.assertEqual(self.hold(120., seconds=2.2), MODE_LAPTOP)

    def test_stand_does_not_leave_on_an_unstable_departure(self):
        self.hold(175.0)
        self.assertEqual(self.policy.mode, MODE_STAND)

        # Rapid, alternating samples below the hold edge look like motion or
        # sensor noise, not a settled laptop posture.  They must not release
        # the takeover even when the excursion lasts longer than leave_seconds.
        for _ in range(30):
            self.step(100.0)
            self.step(125.0)
            self.assertEqual(self.policy.mode, MODE_STAND)

        # A settled departure is still accepted.
        self.hold(120.0, seconds=self.config.stand_leave_seconds + 0.2)
        self.assertEqual(self.policy.mode, MODE_LAPTOP)

    def test_direct_tent_does_not_disable_later_laptop_prompt(self):
        self.hold(175.0)
        self.hold(80.0)
        self.assertEqual(self.policy.mode, MODE_TENT)
        self.hold(0.0)
        self.assertEqual(self.policy.mode, MODE_LAPTOP)
        self.hold(80.0)
        self.assertEqual(self.policy.mode, MODE_TENT_PROMPT)

    def test_hardware_release_through_intermediate_pose_keeps_direct_tent(self):
        self.hold(180.0, hardware=True)
        self.assertEqual(self.policy.mode, MODE_HARDWARE)

        # The switch can turn off before the hinge reaches the tent zone.  An
        # unconfirmed transition must not turn the fold into a laptop-origin
        # tent transition that prompts again.
        self.step(30.0, hardware=False)
        self.assertEqual(self.policy.mode, MODE_DISABLED)
        modes = [self.step(80.0) for _ in range(30)]

        self.assertEqual(self.policy.mode, MODE_TENT)
        self.assertNotIn(MODE_TENT_PROMPT, modes)

    def test_entering_hardware_cancels_prompt(self):
        self.hold(80.0)
        self.assertEqual(self.policy.mode, MODE_TENT_PROMPT)
        epoch = self.policy.epoch
        self.assertIsNotNone(self.policy.pending_notification)
        self.step(80.0, hardware=True)
        self.assertEqual(self.policy.mode, MODE_HARDWARE)
        self.assertGreater(self.policy.epoch, epoch)
        self.assertIsNone(self.policy.pending_notification)
        self.assertFalse(self.policy.confirm(epoch))
        self.assertFalse(self.policy.confirm(self.policy.epoch))

    def test_cached_samples_cannot_finish_stability_or_entry_timers(self):
        for frames, stable in ((2, False), (7, True)):
            with self.subTest(frames=frames):
                self.reset_policy()
                self.hold(0.)
                for _ in range(frames):
                    self.step(80.)
                reading = sample(80., stamp=self.now)
                for _ in range(3):
                    self.now += 0.5
                    self.policy.update(self.now, reading, False)
                    self.assertEqual(self.policy.stable, stable)
                    self.assertIsNone(self.policy.pending_notification)
                self.assertEqual(self.hold(80.), MODE_TENT_PROMPT)

    def test_slow_samples_interleaved_with_cached_readings(self):
        for pitch, expected in ((180., MODE_STAND), (80., MODE_TENT_PROMPT)):
            with self.subTest(pitch=pitch):
                self.reset_policy()
                self.hold(0.)
                for tick in range(60):
                    self.now += 0.1
                    if tick % 7 == 0:
                        reading = sample(pitch, stamp=self.now)
                    self.policy.update(self.now, reading, False)
                self.assertEqual(self.policy.mode, expected)


class ConfirmationTests(PolicyTestCase):
    def test_confirmation_requires_current_geometry_inside_the_entry_zone(self):
        for pitch, outside, expected in ((80., 60., MODE_TENT), (80., 150., MODE_TENT),
                                         (175., 150., MODE_STAND)):
            with self.subTest(pitch=pitch, outside=outside):
                self.reset_policy()
                self.hold(0.)
                confirm = self.policy.confirm if expected == MODE_TENT else self.policy.confirm_stand
                self.hold(pitch, stand_prompt=True)
                epoch = self.policy.pending_notification
                self.assertTrue(self.policy.confirmation_ready)
                self.hold(outside, stand_prompt=True)
                self.assertFalse(self.policy.confirmation_ready)
                self.assertFalse(confirm(epoch))
                self.hold(pitch, stand_prompt=True)
                self.assertTrue(confirm(epoch))
                self.assertEqual(self.policy.mode, expected)

    def test_latest_sample_must_agree_with_smoothed_angle(self):
        self.assertEqual(self.hold(67.), MODE_TENT_PROMPT)
        epoch = self.policy.pending_notification
        self.assertTrue(self.policy.confirmation_ready)
        self.assertEqual(self.step(63.), MODE_TENT_PROMPT)
        self.assertFalse(self.policy.confirmation_ready)
        self.assertFalse(self.policy.confirm(epoch))

    def test_stand_prompt_is_invalidated_outside_hold_band(self):
        self.assertEqual(self.hold(175., stand_prompt=True), MODE_STAND_PROMPT)
        epoch = self.policy.pending_notification
        self.assertEqual(self.hold(120., stand_prompt=True), MODE_LAPTOP)
        self.assertFalse(self.policy.confirm_stand(epoch))

    def test_disabling_automatic_tent_cancels_prompt_or_takeover_but_permits_stand(self):
        for prompt, mode in ((True, MODE_TENT_PROMPT), (False, MODE_TENT)):
            with self.subTest(prompt=prompt):
                self.reset_policy()
                self.hold(0.)
                self.assertEqual(self.hold(80., tent_prompt=prompt), mode)
                self.assertEqual(self.step(80., tent_enabled=False), MODE_LAPTOP)
                self.assertIsNone(self.policy.pending_notification)
                self.assertEqual(self.hold(175., tent_enabled=False), MODE_STAND)


class TentReentryTests(PolicyTestCase):
    def confirm_tent(self):
        self.hold(80.0)
        self.assertEqual(self.policy.mode, MODE_TENT_PROMPT)
        self.assertTrue(self.policy.confirm(self.policy.epoch))
        self.assertEqual(self.policy.mode, MODE_TENT)

    def leave_tent(self):
        self.hold(0.0, seconds=self.config.tent_leave_seconds + 0.2)
        self.assertEqual(self.policy.mode, MODE_LAPTOP)

    def test_intermediate_exit_still_allows_direct_reentry(self):
        self.confirm_tent()
        self.hold(-80.0, seconds=self.config.tent_leave_seconds + 0.2)
        self.assertEqual(self.policy.mode, MODE_LAPTOP)
        modes = [self.step(80.0) for _ in range(30)]
        self.assertEqual(self.policy.mode, MODE_TENT)
        self.assertNotIn(MODE_TENT_PROMPT, modes)
        self.assertIsNone(self.policy.pending_notification)

    def test_laptop_after_intermediate_exit_closes_reentry_window(self):
        self.confirm_tent()
        self.hold(-80.0, seconds=self.config.tent_leave_seconds + 0.2)
        self.assertEqual(self.policy.mode, MODE_LAPTOP)
        self.leave_tent()
        self.hold(80.0)
        self.assertEqual(self.policy.mode, MODE_TENT_PROMPT)

    def test_settled_laptop_still_requires_confirmation_after_grace(self):
        self.confirm_tent()
        self.leave_tent()
        self.hold(0., seconds=self.config.tent_reentry_seconds + 0.2)
        self.assertEqual(self.hold(80.), MODE_TENT_PROMPT)

    def test_unconfirmed_tent_does_not_open_reentry_window(self):
        self.hold(80.0)
        self.assertEqual(self.policy.mode, MODE_TENT_PROMPT)
        self.hold(0.0)
        self.assertEqual(self.policy.mode, MODE_LAPTOP)
        self.hold(80.0)
        self.assertEqual(self.policy.mode, MODE_TENT_PROMPT)

    def test_hardware_takeover_closes_reentry_window(self):
        self.confirm_tent()
        self.hold(80.0, hardware=True, seconds=0.2)
        self.assertEqual(self.policy.mode, MODE_HARDWARE)
        self.hold(0.0, hardware=False)
        self.hold(80.0)
        self.assertEqual(self.policy.mode, MODE_TENT_PROMPT)


class InvalidSampleTests(PolicyTestCase):
    def test_bad_frame_does_not_release_a_valid_posture_or_cancel_a_prompt(self):
        for mode in (MODE_STAND, MODE_TENT_PROMPT, MODE_TENT):
            for kind in INVALID_VECTORS:
                with self.subTest(mode=mode, kind=kind):
                    self.reset_policy()
                    self.hold(0.)
                    self.hold(175. if mode == MODE_STAND else 80.)
                    if mode == MODE_TENT:
                        self.assertTrue(self.policy.confirm(self.policy.pending_notification))
                    epoch = self.policy.epoch
                    self.assertEqual(self.feed_invalid(kind), mode)
                    self.assertEqual(self.policy.epoch, epoch)
                    if mode == MODE_TENT_PROMPT:
                        self.assertEqual(self.policy.pending_notification, epoch)
                        self.assertTrue(self.policy.confirm(epoch))

    def test_invalid_data_cannot_refresh_stale_pose_or_skip_recovery(self):
        for kind in INVALID_VECTORS:
            with self.subTest(kind=kind):
                self.reset_policy(stale_seconds=0.5)
                self.assertEqual(self.hold(175.), MODE_STAND)
                self.assertEqual(self.feed_invalid(kind, dt=0.5), MODE_STAND)
                self.assertEqual(self.feed_invalid(kind), MODE_DISABLED)
                self.assertFalse(self.policy.stable)
                self.assertFalse(self.policy.fresh)
                self.assertEqual(self.hold(0.), MODE_LAPTOP)
                self.assertEqual(self.hold(175.), MODE_STAND)


class SuspendResetTests(PolicyTestCase):
    def test_reset_invalidates_old_prompt_epoch(self):
        self.hold(80.0)
        epoch = self.policy.epoch
        self.assertEqual(self.policy.mode, MODE_TENT_PROMPT)
        self.policy.reset_after_suspend()
        self.assertEqual(self.policy.epoch, epoch + 1)
        self.assertFalse(self.policy.confirm(epoch))
        # A settled laptop followed by a new transition can still prompt.
        self.hold(0.0)
        self.hold(80.0)
        self.assertEqual(self.policy.mode, MODE_TENT_PROMPT)
        self.assertGreater(self.policy.epoch, epoch)
        self.assertTrue(self.policy.confirm(self.policy.epoch))
        self.assertEqual(self.policy.mode, MODE_TENT)

    def test_screen_on_waits_for_late_samples_then_restores_normal_prompts(self):
        self.hold(0.0)
        self.policy.adopt_next_stable_pose()
        self.now += 10
        self.policy.update(self.now, SensorReading(), False)
        self.assertEqual(self.policy.mode, MODE_DISABLED)
        self.hold(80.0)
        self.assertEqual(self.policy.mode, MODE_TENT)
        self.hold(0.0)
        self.hold(80.0)
        self.assertEqual(self.policy.mode, MODE_TENT_PROMPT)


class ConfigTests(PolicyTestCase):
    def test_config_controls_enter_timer(self):
        self.reset_policy(enter_seconds=1.5)
        self.hold(0.)
        self.assertEqual(self.hold(175., seconds=1.), MODE_LAPTOP)
        self.assertEqual(self.hold(175., seconds=1.5), MODE_STAND)

    def test_settled_pose_uses_only_samples_within_the_smoothing_window(self):
        for options, expected in (({}, MODE_LAPTOP), ({"history_max_samples": 1}, MODE_TENT),
                                  ({"history_seconds": 0.05}, MODE_TENT)):
            with self.subTest(options=options):
                self.reset_policy(**options)
                # Older samples below 65 degrees only affect the decision when retained.
                self.assertEqual(self.hold(63., seconds=0.5), MODE_DISABLED)
                self.assertEqual(self.step(66.), expected)

    def test_config_rejects_invalid_values(self):
        for kwargs in (
            {"enter_seconds": -1.0},
            {"tent_reentry_seconds": -1.0},
            {"stand_leave_seconds": -1.0},
            {"stale_seconds": float("nan")},
            {"history_seconds": -0.1},
            {"history_max_samples": 0},
            {"history_max_samples": 1.5},
            {"history_max_samples": True},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    PolicyConfig(**kwargs)


if __name__ == "__main__":
    unittest.main()
