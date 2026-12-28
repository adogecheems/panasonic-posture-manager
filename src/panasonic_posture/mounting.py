"""Pure sensor mounting transforms; acquisition chooses the matrix."""

import math
from functools import lru_cache
from typing import Sequence

# Real profiles use integer rotations, so a tight orthonormal tolerance is safe.
MOUNT_TOLERANCE = 1e-3


def vector_components(vector: Sequence[float]) -> tuple[float, float, float]:
    """Convert one accelerometer vector, reporting malformed samples uniformly."""
    try:
        x, y, z = map(float, vector)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("vector must contain three finite numbers") from None
    if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
        raise ValueError("vector must contain three finite numbers")
    return x, y, z


def orthonormal_matrix(
    entries: Sequence[object], *, tolerance: float, name: str
) -> tuple[float, ...]:
    """Validate the nine entries after the caller has checked the shape."""
    numbers = []
    for item in entries:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ValueError(f"{name} entries must be numbers")
        try:
            number = float(item)
        except OverflowError:
            raise ValueError(f"{name} entries must be finite") from None
        if not math.isfinite(number):
            raise ValueError(f"{name} entries must be finite")
        numbers.append(number)
    matrix = tuple(numbers)
    if not _orthonormal(matrix, tolerance):
        raise ValueError(f"{name} is not orthonormal")
    return matrix


# Calibration runs on each sample. Only cache immutable, validated numeric
# values: a boolean compares equal to 0 or 1 and must never hit this cache.
@lru_cache(maxsize=8)
def _orthonormal(matrix: tuple[float, ...], tolerance: float) -> bool:
    for row in range(3):
        for column in range(row + 1):
            dot = sum(
                matrix[3 * row + offset] * matrix[3 * column + offset]
                for offset in range(3)
            )
            expected = 1.0 if row == column else 0.0
            if not math.isclose(dot, expected, rel_tol=0.0, abs_tol=tolerance):
                return False
    return True


def parse_mount_matrix(value: object) -> tuple[float, ...] | None:
    """Validate a row-major 3x3 mount matrix.

    Raises :class:`ValueError` for wrong shapes, non-finite values or matrices
    that are not approximately orthonormal (those would make every attitude
    sample permanently invalid).
    """
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or len(value) != 9:
        raise ValueError("mount_matrix must be a list of 9 numbers")
    return orthonormal_matrix(value, tolerance=MOUNT_TOLERANCE, name="mount_matrix")


def apply_mount(
    vector: Sequence[float], matrix: Sequence[float] | None
) -> tuple[float, float, float]:
    """Apply a row-major 3x3 mount matrix to an ``(x, y, z)`` vector."""
    if len(vector) != 3:
        raise ValueError("vector must have three components")
    x, y, z = vector
    if not matrix:
        return x, y, z
    if len(matrix) != 9:
        raise ValueError("mount matrix must have nine entries")
    return (
        matrix[0] * x + matrix[1] * y + matrix[2] * z,
        matrix[3] * x + matrix[4] * y + matrix[5] * z,
        matrix[6] * x + matrix[7] * y + matrix[8] * z,
    )
