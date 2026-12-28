"""Identity and service failures must stay unambiguous across transports."""

import unittest

from panasonic_posture.contracts import ErrorCode
from panasonic_posture.service.ports import SessionOwner
from panasonic_posture.session.failures import FailureKind, ServiceError


class PlatformSeparationTests(unittest.TestCase):
    def test_session_owners_cannot_collide_across_transports(self):
        self.assertNotEqual(SessionOwner("linux", "1000"), SessionOwner("other", "1000"))
        with self.assertRaises(ValueError):
            SessionOwner("", "1000")

    def test_rejection_is_explicit_and_diagnostics_cannot_change_it(self):
        denied = ServiceError(ErrorCode.ACCESS_DENIED, kind=FailureKind.TRANSIENT)
        self.assertEqual(denied.kind, FailureKind.REJECTED)
        transient = ServiceError(detail="not-session-adapter", kind=FailureKind.TRANSIENT)
        self.assertEqual(transient.kind, FailureKind.TRANSIENT)
