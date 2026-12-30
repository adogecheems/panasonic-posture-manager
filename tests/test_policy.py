"""Tests for the pure posture policy state machine.

Exercise transitions using timestamped gravity samples and the physical switch.
"""

import math
import unittest
from unittest import mock

from panasonic_posture import policy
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
    in_tent_zone,
)

GRAVITY = 9.80665


def sample(pitch, stamp):
    angle = math.radians(pitch)
    vector = (0., -GRAVITY * math.sin(angle), -GRAVITY * math.cos(angle))
    return SensorReading(vector, stamp, "iio")


INVALID_VECTORS = {
    "missing": None,
    "zero": (0., 0., 0.),
    "overflow": (10**400, 0., 0.),
    "nan": (float("nan"), 0., -GRAVITY),
    "overrange": (0., 0., -20.),
    "underrange": (0., 0., -2.),
}


class GeometryTests(unittest.TestCase):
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

    def step(self, pitch=0., hardware=False, *, dt=0.1, **preferences):
        self.now += dt
        self.policy.update(self.now, sample(pitch, self.now), hardware, **preferences)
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

    def test_hardware_wins_even_with_missing_or_malformed_samples(self):
        for vector in (None, (0, None, 9.81), (10**400, 0, 0)):
            with self.subTest(vector=vector):
                self.reset_policy()
                self.hold(0.0)
                for now in (4., 40.):
                    self.policy.update(now, SensorReading(vector, now), True)
                    self.assertEqual(self.policy.mode, MODE_HARDWARE)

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

    def test_refolding_cancels_an_unconfirmed_release(self):
        self.hold(180., hardware=True)
        self.assertEqual(self.step(175.), MODE_DISABLED)
        self.assertEqual(self.step(175., hardware=True), MODE_HARDWARE)
        self.assertFalse(self.policy.posture_pending)

    def test_stand_survives_an_iio_to_sysfs_handoff(self):
        # A measured 2.3 s interruption exceeds the old 2 s stale window.
        self.assertEqual(self.hold(175.), MODE_STAND)
        self.assertEqual(self.feed_invalid("missing", dt=2.3), MODE_STAND)
        self.assertEqual(self.step(175.), MODE_STAND)

    def test_wrap_does_not_exit_stand(self):
        self.hold(179.0)
        self.assertEqual(self.policy.mode, MODE_STAND)
        for _ in range(30):
            self.step(-179.0)
            self.step(179.0)
        self.assertEqual(self.policy.mode, MODE_STAND)

    def test_sideways_screen_does_not_trigger_automatic_takeover(self):
        for _ in range(25):
            self.now += 0.1
            self.policy.update(self.now, SensorReading((GRAVITY, 0., 0.), self.now), False)
        self.assertEqual(self.policy.mode, MODE_LAPTOP)

    def test_motion_and_short_visit_do_not_prompt(self):
        for index in range(60):
            self.step(68.0 if index % 2 else 110.0)
        self.assertEqual(self.policy.mode, MODE_LAPTOP)
        self.hold(80.0, seconds=0.5)
        self.assertEqual(self.policy.mode, MODE_LAPTOP)

    def test_stand_only_releases_after_a_settled_departure(self):
        self.assertEqual(self.hold(175.), MODE_STAND)
        self.assertEqual(self.hold(135.), MODE_STAND)
        self.assertEqual(self.hold(120., seconds=1.2), MODE_STAND)
        self.assertEqual(self.hold(175.), MODE_STAND)
        # Motion below the hold edge outlasts the normal release timeout.
        for _ in range(30):
            self.step(100.)
            self.assertEqual(self.step(125.), MODE_STAND)
        self.assertEqual(self.hold(120.), MODE_LAPTOP)

    def test_hardware_release_through_intermediate_pose_keeps_direct_tent(self):
        # The switch can release before the hinge reaches the tent zone.
        self.hold(180., hardware=True)
        self.assertEqual(self.step(30.), MODE_DISABLED)
        modes = [self.step(80., dt=0.5) for _ in range(6)]
        self.assertEqual(modes[-1], MODE_TENT)
        self.assertTrue(set(modes) <= {MODE_DISABLED, MODE_TENT})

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

    def test_repeated_prompt_checks_reuse_only_the_current_sample_window(self):
        self.assertEqual(self.hold(67.), MODE_TENT_PROMPT)
        self.step(70.)
        smoothed = self.policy.current_geometry
        self.assertLess(smoothed[0], 70.)
        with mock.patch.object(policy, "geometry", wraps=policy.geometry) as compute:
            for stamp in (self.now, self.now - 0.1):
                self.policy.update(self.now, sample(0., stamp), False)
                self.assertTrue(self.policy.confirmation_ready)
                self.assertEqual(self.policy.current_geometry, smoothed)
            compute.assert_not_called()
        # Time alone can remove earlier samples from the smoothing window.
        self.policy.update(self.now + self.config.history_seconds, SensorReading(), False)
        self.assertAlmostEqual(self.policy.current_geometry[0], 70.)
        self.policy.reset_after_suspend()
        self.assertIsNone(self.policy.current_geometry[0])


class ConfirmationTests(PolicyTestCase):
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
        self.assertEqual(self.hold(0.), MODE_LAPTOP)
        self.hold(80.0)
        self.assertEqual(self.policy.mode, MODE_TENT_PROMPT)

    def test_expired_or_disabled_reentry_requires_a_new_confirmation(self):
        for grace, away in ((5., 8.), (0., 2.2)):
            with self.subTest(grace=grace):
                self.reset_policy(tent_reentry_seconds=grace)
                self.hold(0.)
                self.confirm_tent()
                self.assertEqual(self.hold(-80., seconds=away), MODE_LAPTOP)
                self.assertEqual(self.hold(80.), MODE_TENT_PROMPT)
                self.assertTrue(self.policy.confirmation_ready)

    def test_stand_transfer_does_not_depend_on_tent_reentry_grace(self):
        self.reset_policy(tent_reentry_seconds=0.)
        self.hold(0.)
        self.confirm_tent()
        self.assertEqual(self.hold(-80., seconds=2.2), MODE_LAPTOP)
        self.assertEqual(self.hold(175., stand_prompt=True), MODE_STAND)
        self.assertEqual(self.hold(80.), MODE_TENT)


class InvalidSampleTests(PolicyTestCase):
    def test_bad_frame_keeps_the_prompt_actionable(self):
        self.assertEqual(self.hold(80.), MODE_TENT_PROMPT)
        epoch = self.policy.pending_notification
        self.assertEqual(self.feed_invalid("nan"), MODE_TENT_PROMPT)
        self.assertTrue(self.policy.confirm(epoch))
        self.assertEqual(self.feed_invalid("missing"), MODE_TENT)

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
    def test_profile_angles_apply_at_startup_confirmation_and_after_unfolding(self):
        for options, angle, mode, prompt in (
            ({"tent_min_pitch": 60}, 62., MODE_TENT, MODE_TENT_PROMPT),
            ({"stand_min_flat": 145}, 150., MODE_STAND, MODE_STAND_PROMPT),
        ):
            with self.subTest(mode=mode):
                self.reset_policy(**options)
                self.assertEqual(self.hold(angle), mode)
                self.assertEqual(self.hold(0.), MODE_LAPTOP)
                self.assertEqual(self.hold(angle, stand_prompt=True), prompt)
                self.assertTrue(self.policy.confirmation_ready)
                confirm = self.policy.confirm if mode == MODE_TENT else self.policy.confirm_stand
                self.assertTrue(confirm(self.policy.pending_notification))
                self.assertEqual(self.step(angle, hardware=True), MODE_HARDWARE)
                self.assertEqual(self.hold(angle), mode)
                self.assertEqual(self.step(angle, hardware=None), MODE_DISABLED)

    def test_hold_limits_and_exit_delays_apply_to_their_own_pose(self):
        for options, start, edge, mode in (
            ({"tent_hold_min_pitch": 55, "tent_leave_seconds": 0.8}, 80., 50., MODE_TENT),
            ({"stand_hold_min_flat": 140, "stand_leave_seconds": 0.8}, 170., 135., MODE_STAND),
        ):
            with self.subTest(mode=mode):
                self.reset_policy(**options)
                self.assertEqual(self.hold(start), mode)
                self.assertEqual(self.hold(edge, seconds=0.6), mode)
                self.assertEqual(self.hold(edge, seconds=0.6), MODE_LAPTOP)

    def test_settled_pose_uses_only_samples_within_the_smoothing_window(self):
        for options, expected in (({}, MODE_LAPTOP), ({"history_max_samples": 1}, MODE_TENT),
                                  ({"history_seconds": 0.05}, MODE_TENT)):
            with self.subTest(options=options):
                self.reset_policy(**options)
                # Older samples below 65 degrees only affect the decision when retained.
                self.assertEqual(self.hold(63., seconds=0.5), MODE_DISABLED)
                self.assertEqual(self.step(66.), expected)


if __name__ == "__main__":
    unittest.main()
