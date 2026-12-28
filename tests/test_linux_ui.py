"""Regression coverage for the Python UI; widgets run on an isolated display."""
import json
import unittest

from tests._test_support import require_linux

require_linux()

from panasonic_posture.linux.ui.service import parse_state


class StateTests(unittest.TestCase):
    def test_validated_state(self):
        state = parse_state(json.dumps({'version': 2, 'generation': 1, 'target': {'mode': 'laptop'}}))
        self.assertTrue(state['tent_enabled'])
        self.assertFalse(state['posture_pending'])
        self.assertIsNone(state['touch_wake'])
        for field, value in (('version', 9), ('target', []), ('generation', True),
                             ('posture_pending', 1), ('applied', []), ('manual', 'invalid')):
            with self.subTest(field=field), self.assertRaises(ValueError):
                parse_state(json.dumps({**state, field: value}))
