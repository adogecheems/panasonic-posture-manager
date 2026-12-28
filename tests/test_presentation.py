"""The snapshot keeps the last visible pose while sensor evidence settles."""

import unittest

from panasonic_posture.model import Pose
from panasonic_posture.policy import PolicyConfig
from panasonic_posture.presentation import PosePresentation


class PresentationTests(unittest.TestCase):
    def test_new_candidate_restarts_the_delay_but_an_unknown_frame_does_not(self):
        p = PosePresentation()
        self.assertEqual(p.update(0.0, "tent", False, 0.0), Pose.LAPTOP)
        self.assertEqual(p.update(0.2, "stand", False, 0.2), Pose.LAPTOP)
        self.assertEqual(p.update(0.4, "stand", False, 0.4), Pose.LAPTOP)
        self.assertEqual(p.update(0.45, Pose.UNKNOWN, False, 0.45), Pose.LAPTOP)
        self.assertIs(p.update(0.51, "stand", False, 0.51), Pose.STAND)

    def test_sensor_outage_keeps_last_pose_and_restarts_confirmation(self):
        for stamp in (None, 0.5, 2.0):
            with self.subTest(stamp=stamp):
                p = PosePresentation(config=PolicyConfig(stale_seconds=0.5))
                p.update(0.0, Pose.TENT, False, 0.0)
                self.assertEqual(p.update(0.4, Pose.TENT, False, 0.4), Pose.TENT)
                p.update(0.5, Pose.STAND, False, 0.5)
                self.assertEqual(p.update(1.1, Pose.STAND, False, stamp), Pose.TENT)
                self.assertEqual(p.update(1.2, Pose.STAND, False, 1.2), Pose.TENT)
                self.assertEqual(p.update(1.6, Pose.STAND, False, 1.6), Pose.STAND)


if __name__ == "__main__":
    unittest.main()
