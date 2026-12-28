"""Tests for the pure accelerometer calibration helpers."""

from __future__ import annotations

import math
import unittest

from panasonic_posture.calibration import (
    REFERENCE_GRAVITY,
    apply_calibration,
    calibration_matrix_from_gravity,
    parse_calibration_matrix,
    stable_gravity_vector,
)
from panasonic_posture.model import SensorReading


def reading(vector, stamp):
    return SensorReading(vector=vector, stamp=stamp, source="iio")


class CalibrationMatrixTests(unittest.TestCase):
    def test_maps_gravity_to_the_reference_without_changing_magnitude(self):
        for measured in ((0., 0., -9.8), (2., -1., -9.7), (0., 0., 9.8)):
            with self.subTest(measured=measured):
                matrix = calibration_matrix_from_gravity(measured)
                self.assertEqual(parse_calibration_matrix(matrix), matrix)
                x, y, z = apply_calibration(measured, matrix)
                self.assertAlmostEqual(x, 0.)
                self.assertAlmostEqual(y, 0.)
                self.assertAlmostEqual(z, -math.hypot(*measured))

    def test_apply_without_calibration_is_identity(self):
        self.assertEqual(apply_calibration((1.0, 2.0, 3.0), None), (1.0, 2.0, 3.0))

    def test_repeated_use_revalidates_input_types_and_changed_entries(self):
        vector = (0., 0., -9.81)
        for invalid in (True, 1.0001, -1):
            with self.subTest(invalid=invalid):
                matrix = [1, 0, 0, 0, 1, 0, 0, 0, 1]
                self.assertEqual(apply_calibration(vector, matrix), vector)
                matrix[0] = invalid
                with self.assertRaises(ValueError):
                    apply_calibration(vector, matrix)

    def test_parse_rejects_invalid_matrices(self):
        for value in (
            [],
            [1, 0, 0, 0, 1, 0, 0, 0],
            [1, 0, 0, 0, 1, 0, 0, 0, "x"],
            [1, 0, 0, 0, 1, 0, 0, 0, float("nan")],
            [1, 0, 0, 0, 1, 0, 0, 0, 10**400],
            [2, 0, 0, 0, 2, 0, 0, 0, 2],
            [1, 0, 0, 0, 1, 0, 0, 0, -1],
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_calibration_matrix(value)

    def test_invalid_gravity_direction_rejected(self):
        for x in (0.0, 10**400):
            with self.subTest(x=x), self.assertRaises(ValueError):
                calibration_matrix_from_gravity((x, 0.0, 0.0))


class StableGravityVectorTests(unittest.TestCase):
    def test_free_fall_or_shock_invalidates_the_previous_run(self):
        for magnitude in (0., 0.5, 30.):
            with self.subTest(magnitude=magnitude):
                samples = [reading((0., 0., -9.81), i) for i in range(3)]
                samples.append(reading((0., 0., -magnitude), 3))
                samples.extend(reading((0., 0., -9.81), i) for i in (4, 5))
                with self.assertRaises(ValueError):
                    stable_gravity_vector(samples)
                samples.append(reading((0., 0., -9.81), 6))
                self.assertEqual(stable_gravity_vector(samples), REFERENCE_GRAVITY)

    def test_uses_latest_stable_run(self):
        samples = [
            reading((8.0, 0.0, -2.0), 1.0),
            reading((0.1, 0.0, -9.8), 2.0),
            reading((0.2, 0.0, -9.8), 3.0),
            reading((0.15, 0.0, -9.8), 4.0),
        ]
        vector = stable_gravity_vector(samples)
        self.assertLess(abs(vector[0]), 0.05)
        self.assertLess(abs(vector[2] + 1.0), 0.01)

    def test_rejects_moving_or_missing_samples(self):
        with self.assertRaises(ValueError):
            stable_gravity_vector([])
        with self.assertRaises(ValueError):
            stable_gravity_vector(
                [
                    reading((0.0, 0.0, -9.8), 1.0),
                    reading((9.8, 0.0, 0.0), 2.0),
                    reading((0.0, 0.0, -9.8), 3.0),
                ]
            )


if __name__ == "__main__":
    unittest.main()
