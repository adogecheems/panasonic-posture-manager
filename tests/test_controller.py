"""Tests for the pure controller (target decisions + generation transaction)."""

import math
import unittest

from panasonic_posture.controller import Controller
from panasonic_posture.model import Mode, SensorReading, Target
from panasonic_posture.policy import PolicyConfig
from panasonic_posture.contracts import ErrorCode


def sample(pitch, stamp, magnitude=9.81):
    angle = math.radians(pitch)
    return SensorReading((0., -magnitude * math.sin(angle), -magnitude * math.cos(angle)),
                         stamp, "iio")


class ControllerTestCase(unittest.TestCase):
    def setUp(self):
        self.reset_controller()
        # Automatic-transition tests start from an established laptop run.
        self.hold(0.0)

    def reset_controller(self):
        self.controller = Controller()
        self.now = 0.0

    def step(self, pitch=0.0, hardware=False, dt=0.1):
        self.now += dt
        return self.controller.update(
            self.now, sample(pitch, stamp=self.now), hardware
        )

    def hold(self, pitch=0.0, hardware=False, seconds=2.5, dt=0.1):
        result = (self.controller.generation, self.controller.target)
        for _ in range(max(1, round(seconds / dt))):
            result = self.step(pitch, hardware, dt)
        return result


class StartupBaselineTests(ControllerTestCase):
    def setUp(self):
        self.reset_controller()

    def test_greeter_or_blank_desktop_allows_stable_transition_only(self):
        for pitch, mode in ((80, 'tent'), (175, 'stand')):
            with self.subTest(mode=mode):
                self.reset_controller()
                self.controller.stand_prompt = True
                self.hold(0.0)
                self.controller.set_session_context(True)
                self.step(pitch)
                self.assertEqual(self.controller.target.mode, 'laptop')
                self.hold(pitch)
                self.assertEqual(self.controller.target.mode, mode)
                self.assertIsNone(self.controller.applied)
                self.controller.set_session_context(False, continuing=True)
                self.hold(0.0, seconds=4)
                self.hold(pitch)
                self.assertEqual(self.controller.pending_prompt, mode)


class SessionContextTests(ControllerTestCase):
    def test_screen_on_settles_once_and_then_restores_normal_prompts(self):
        self.controller.set_session_context(True)
        self.controller.set_session_context(False, continuing=True)
        self.hold(80.0)
        self.assertEqual(self.controller.target.mode, 'tent')
        self.assertIsNone(self.controller.pending_prompt)
        self.hold(0.0)
        self.hold(80.0)
        self.assertEqual(self.controller.pending_prompt, 'tent')

    def test_context_loss_and_new_owner_keep_normal_confirmation(self):
        self.controller.set_session_context(True)
        self.controller.set_session_context(False)
        self.hold(80.0)
        self.assertEqual(self.controller.pending_prompt, 'tent')

    def test_repeated_screen_on_does_not_rearm_baseline(self):
        self.controller.set_session_context(True)
        self.controller.set_session_context(False, continuing=True)
        self.hold(0.0)
        self.controller.set_session_context(False, continuing=True)
        self.hold(80.0)
        self.assertEqual(self.controller.pending_prompt, 'tent')

    def test_suspend_discards_previous_session_context(self):
        self.controller.set_session_context(True)
        self.controller.reset_after_suspend()
        self.hold(0.0)
        self.hold(80.0)
        self.assertEqual(self.controller.pending_prompt, 'tent')

    def test_calibration_does_not_adopt_a_new_pose(self):
        self.controller.reset_after_calibration()
        self.hold(80.0)
        self.assertEqual(self.controller.pending_prompt, 'tent')


class ManualModeTests(ControllerTestCase):
    def test_manual_target_yields_to_hardware_and_returns_to_auto(self):
        for mode, rotation in (("laptop", 0), ("tent", 180), ("stand", 0)):
            for input_control in (True, False):
                with self.subTest(mode=mode, input_control=input_control):
                    controller = Controller(input_control=input_control)
                    controller.set_manual(mode)
                    _, target = controller.update(1.0, sample(0.0, 1.0), False)
                    takeover = mode != "laptop"
                    self.assertEqual(target, Target(mode, takeover, rotation, takeover and input_control))
                    self.assertIsNone(controller.applied)
                    _, target = controller.update(1.1, SensorReading(), True)
                    self.assertEqual(target, Target("hardware", True, None, False))
                    self.assertEqual(controller.manual, Mode.AUTO)

    def test_invalid_mode_rejected_with_stable_code(self):
        for mode in ("shell-command", "tablet", Mode.TABLET):
            with self.subTest(mode=mode), self.assertRaises(ValueError) as caught:
                self.controller.set_manual(mode)
            self.assertEqual(str(caught.exception), ErrorCode.INVALID_MODE)

    def test_hardware_prevents_manual_override(self):
        self.controller.update(1.0, sample(0.0, stamp=1.0), True)
        with self.assertRaises(ValueError) as caught:
            self.controller.set_manual(Mode.LAPTOP)
        self.assertEqual(str(caught.exception), ErrorCode.HARDWARE_PRIORITY)
        # auto is always allowed, even while folded.
        self.controller.set_manual(Mode.AUTO)


class AutomaticModeTests(ControllerTestCase):
    def test_tent_reentry_after_laptop_keeps_input_enabled_until_confirmed(self):
        self.hold(80.0)
        old_epoch = self.controller.pending_notification
        self.assertTrue(self.controller.confirm_tent(old_epoch))
        self.step(80.0)
        self.assertEqual(self.controller.target.mode, "tent")
        self.hold(0.0, seconds=self.controller.config.tent_leave_seconds + 0.2)
        self.assertEqual(self.controller.target.mode, "laptop")
        generation = self.controller.generation
        for _ in range(30):
            _, target = self.step(80.0)
            self.assertEqual(target.mode, "laptop")
            self.assertFalse(target.disable_internal_input)
            self.assertEqual(self.controller.generation, generation)
        self.assertEqual(self.controller.pending_prompt, "tent")
        self.assertNotEqual(self.controller.pending_notification, old_epoch)
        self.assertFalse(self.controller.confirm_tent(old_epoch))
        self.assertTrue(self.controller.confirm_tent(self.controller.pending_notification))
        self.step(80.0)
        self.assertEqual(self.controller.target.mode, "tent")
        self.assertTrue(self.controller.target.disable_internal_input)
        self.assertIsNone(self.controller.applied)

    def test_only_a_confirmed_prompt_changes_the_target(self):
        for mode, pitch, rotation in (("tent", 80., 180), ("stand", 175., 0)):
            with self.subTest(mode=mode):
                self.reset_controller()
                self.hold(0.)
                controller = self.controller
                controller.stand_prompt = True
                _, target = self.hold(pitch)
                self.assertEqual(target, Target("laptop", False, 0))
                self.assertEqual(controller.pending_prompt, mode)
                epoch = controller.pending_notification
                confirm = getattr(controller, f"confirm_{mode}")
                wrong = controller.confirm_tent if mode == "stand" else controller.confirm_stand
                self.assertFalse(wrong(epoch))
                self.assertFalse(confirm(epoch - 1))
                self.assertFalse(confirm(epoch + 1))
                self.assertTrue(confirm(epoch))
                self.assertFalse(confirm(epoch))
                self.assertIsNone(controller.pending_notification)
                self.assertEqual(self.step(pitch)[1], Target(mode, True, rotation, True))

    def test_hardware_release_to_stand_never_targets_laptop(self):
        self.hold(180.0, hardware=True)
        old_generation = self.controller.generation
        self.controller.acknowledge(old_generation, True)
        generation, target = self.step(175.0)
        self.assertEqual(target, Target())
        self.assertIsNone(self.controller.applied)
        self.assertFalse(self.controller.acknowledge(old_generation, True))
        for _ in range(20):
            if self.controller.sensor_stable:
                break
            _, target = self.step(175.0)
            self.assertIn(target.mode, ("unavailable", "stand"))
        self.assertTrue(self.controller.sensor_stable)
        self.assertEqual(target.mode, "stand")
        self.assertGreater(self.controller.generation, generation)
        self.assertIsNone(self.controller.applied)
        self.assertFalse(self.controller.acknowledge(generation, True))
        self.assertTrue(self.controller.acknowledge(self.controller.generation, True))
        self.assertEqual(self.controller.applied, target)

    def test_hardware_exit_can_use_tent_evidence_from_before_unfold(self):
        _, hardware = self.hold(80., hardware=True, seconds=0.5)
        self.assertEqual(hardware.mode, "hardware")
        self.assertEqual(self.controller.hardware_release_pose, "tent")
        _, target = self.step(80., hardware=False, dt=0.01)
        self.assertEqual(target, Target("tent", True, 180, True))
        self.assertTrue(self.controller.posture_pending)

    def test_release_discards_cached_tent_when_new_evidence_rules_it_out(self):
        for reason in ("disabled", "laptop", "stand", "manual"):
            with self.subTest(reason=reason):
                self.reset_controller()
                self.hold(80.0, hardware=True, seconds=0.5)
                self.assertEqual(self.controller.hardware_release_pose, "tent")
                if reason == "disabled":
                    self.controller.tent_enabled = False
                if reason == "manual":
                    self.step(80.0, hardware=False)
                    self.controller.set_manual(Mode.LAPTOP)
                pitch = {"laptop": 0., "stand": 175.}.get(reason, 80.)
                _, target = self.step(pitch, hardware=False)
                self.assertTrue(self.controller.posture_pending)
                self.assertEqual(target, Target())
                self.assertIsNone(self.controller.hardware_release_pose)
                # Re-entering the zone before settling cannot revive a stale grab.
                self.controller.tent_enabled = True
                self.assertEqual(self.step(80., hardware=False)[1], Target())

    def test_release_candidate_requires_new_valid_sensor_evidence(self):
        for kind in ("invalid", "duplicate"):
            with self.subTest(kind=kind):
                self.reset_controller()
                self.hold(0.0)
                self.hold(80.0, hardware=True, seconds=0.2)
                cached = sample(80.0, stamp=self.now)
                for _ in range(8):
                    self.now += 0.1
                    reading = (
                        sample(80.0, magnitude=0.0, stamp=self.now)
                        if kind == "invalid" else cached
                    )
                    self.controller.update(self.now, reading, True)
                self.assertIsNone(self.controller.hardware_release_pose)

    def test_stale_sensor_clears_the_cached_release_pose(self):
        self.controller = Controller(config=PolicyConfig(stale_seconds=0.5))
        self.now = 0.0
        self.hold(0.0)
        self.hold(80.0, hardware=True, seconds=0.5)
        self.assertEqual(self.controller.hardware_release_pose, "tent")
        for _ in range(8):
            self.now += 0.1
            self.controller.update(
                self.now, sample(80.0, magnitude=0.0, stamp=self.now), True
            )
        self.assertFalse(self.controller.sensor_fresh)
        self.assertIsNone(self.controller.hardware_release_pose)
        _, target = self.step(0.0, hardware=False, dt=0.01)
        self.assertNotEqual(target.mode, "tent")

    def test_return_to_auto_requires_confirmation_only_from_manual_laptop(self):
        for mode in (Mode.LAPTOP, Mode.TENT, Mode.STAND):
            with self.subTest(mode=mode):
                self.reset_controller()
                self.hold(0.)
                self.controller.set_manual(mode)
                self.hold(80.)
                self.assertIsNone(self.controller.pending_prompt)
                self.controller.set_manual(Mode.AUTO)
                _, target = self.step(80.)
                if mode == Mode.LAPTOP:
                    self.assertEqual(target.mode, "laptop")
                    self.assertEqual(self.controller.pending_prompt, "tent")
                else:
                    self.assertEqual(target.mode, "tent")
                    self.assertIsNone(self.controller.pending_prompt)

    def test_unconfirmable_prompt_is_hidden_until_back_in_the_entry_zone(self):
        for prompt, pitch in (("tent", 80.), ("stand", 175.)):
            with self.subTest(prompt=prompt):
                self.reset_controller()
                self.hold(0.)
                self.controller.stand_prompt = prompt == "stand"
                confirm = getattr(self.controller, f"confirm_{prompt}")
                self.hold(pitch)
                epoch = self.controller.pending_notification
                self.assertEqual(self.controller.pending_prompt, prompt)

                self.hold(150.)
                self.assertIsNone(self.controller.pending_prompt)
                self.assertIsNone(self.controller.pending_notification)
                self.assertFalse(confirm(epoch))

                self.hold(pitch)
                self.assertEqual(self.controller.pending_prompt, prompt)
                self.assertEqual(self.controller.pending_notification, epoch)
                self.assertTrue(confirm(epoch))

    def test_disabling_prompt_releases_the_pending_target(self):
        for mode, pitch in (("tent", 80.), ("stand", 175.)):
            with self.subTest(mode=mode):
                self.reset_controller()
                self.hold(0.)
                self.controller.stand_prompt = True
                self.hold(pitch)
                self.assertEqual(self.controller.pending_prompt, mode)
                setattr(self.controller, f"{mode}_prompt", False)
                self.assertIsNone(self.controller.pending_notification)
                self.assertEqual(self.step(pitch)[1].mode, mode)

    def test_disabling_automatic_tent_only_affects_auto_mode(self):
        self.controller.set_manual(Mode.TENT)
        self.hold(80.)
        self.controller.tent_enabled = False
        self.assertEqual(self.step(80.)[1].mode, "tent")
        self.controller.set_manual(Mode.AUTO)
        self.assertEqual(self.hold(80.)[1].mode, "laptop")
        self.assertIsNone(self.controller.pending_prompt)
        self.controller.set_manual(Mode.TENT)
        self.assertEqual(self.step(80.)[1].mode, "tent")


class UnknownHardwareTests(ControllerTestCase):
    def test_unknown_switch_suspends_but_does_not_forget_manual_selection(self):
        self.controller.set_manual(Mode.TENT)
        self.assertEqual(self.step(0.)[1].mode, "tent")
        self.assertEqual(self.step(0., hardware=None)[1], Target())
        self.assertEqual(self.controller.manual, Mode.TENT)
        self.assertEqual(self.step(0.)[1].mode, "tent")

    def test_stale_sensor_releases_manual_mode(self):
        self.controller.set_manual(Mode.TENT)
        _, target = self.step(0.0)
        self.assertEqual(target.mode, "tent")
        self.now += self.controller.config.stale_seconds + 0.1
        _, target = self.controller.update(self.now, SensorReading(), False)
        self.assertEqual(target.mode, "unavailable")
        self.assertIsNone(target.tablet)

    def test_invalid_hardware_type_rejected(self):
        with self.assertRaises(ValueError):
            self.controller.update(1.0, sample(0.0, stamp=1.0), "folded")


class GenerationTransactionTests(ControllerTestCase):
    def test_only_changed_targets_invalidate_the_current_receipt(self):
        generation, target = self.step()
        self.assertTrue(self.controller.acknowledge(generation, True))
        self.assertEqual(self.step(), (generation, target))
        self.assertEqual(self.controller.applied, target)
        self.controller.set_manual(Mode.STAND)
        self.assertEqual(self.controller.generation, generation)
        new_generation, stand = self.step()
        self.assertEqual(new_generation, generation + 1)
        self.assertIsNone(self.controller.applied)
        self.assertFalse(self.controller.acknowledge(generation, True))
        self.assertIsNone(self.controller.applied)
        self.assertTrue(self.controller.acknowledge(new_generation, True))
        self.assertEqual(self.controller.applied, stand)

    def test_failure_is_cleared_by_success_or_a_new_target(self):
        for recovery in ("retry", "fold"):
            with self.subTest(recovery=recovery):
                self.reset_controller()
                generation, target = self.hold(0.)
                c = self.controller
                code = ErrorCode.RELAY_EXITED if recovery == "retry" else None
                self.assertTrue(c.acknowledge(generation, False, code, "exit=5"))
                self.assertIsNone(c.applied)
                self.assertEqual(c.error_code, code or ErrorCode.INTERNAL)
                self.assertEqual(c.error_detail, "exit=5")
                if recovery == "retry":
                    self.assertTrue(c.acknowledge(generation, True))
                    self.assertEqual(c.applied, target)
                else:
                    self.assertEqual(self.step(hardware=True)[1].mode, "hardware")
                self.assertIsNone(c.error_code)
                self.assertIsNone(c.error_detail)


class SuspendResetTests(ControllerTestCase):
    def test_reset_after_suspend_resets_transaction(self):
        self.hold(80.0)
        epoch = self.controller.pending_notification
        self.assertTrue(self.controller.confirm_tent(epoch))
        generation, target = self.step(80.0)
        self.assertEqual(target.mode, "tent")
        self.assertTrue(self.controller.acknowledge(generation, True))
        self.assertIsNotNone(self.controller.applied)

        self.controller.reset_after_suspend()

        self.assertEqual(self.controller.manual, Mode.AUTO)
        self.assertEqual(self.controller.generation, generation + 1)
        self.assertIsNone(self.controller.applied)
        self.assertEqual(self.controller.target, Target())
        self.assertIsNone(self.controller.error_code)
        self.assertIsNone(self.controller.hardware)
        # Acknowledgements from before the sleep are transactional history.
        self.assertFalse(self.controller.acknowledge(generation, True))

        self.assertEqual(self.step(hardware=True)[1].mode, "hardware")


if __name__ == "__main__":
    unittest.main()
