"""Shared engine-operation mapping used by every Windows entry point."""
import unittest
from unittest.mock import Mock, call

from panasonic_posture.service.engine import Engine
from panasonic_posture.windows.common.operations import dispatch_engine_operation


class DispatchEngineOperationTests(unittest.TestCase):
    def test_routes_each_validated_operation_to_the_shared_engine(self):
        for method, params, expected in (
            ('set_mode', dict(mode='tent'), call.set_mode('tent')),
            ('set_preference', dict(field='tent_enabled', enabled=False), call.set_tent_enabled(False)),
            ('set_preference', dict(field='tent_prompt', enabled=True), call.set_tent_prompt(True)),
            ('set_preference', dict(field='stand_prompt', enabled=False), call.set_stand_prompt(False)),
            ('retry', dict(fallback_mode=None), call.retry()),
            ('confirm_prompt', dict(prompt='tent', epoch=7), call.confirm_tent(7)),
            ('confirm_prompt', dict(prompt='stand', epoch=8), call.confirm_stand(8)),
            ('calibrate', {}, call.calibrate_sensor()),
            ('reset_calibration', {}, call.reset_sensor_calibration()),
        ):
            with self.subTest(method=method, params=params):
                engine = Mock(spec=Engine)
                dispatch_engine_operation(engine, method, params)
                self.assertEqual(engine.mock_calls, [expected])

    def test_retry_hook_and_fallback_keep_the_legacy_order(self):
        actions = Mock()
        actions.engine = Mock(spec=Engine)
        dispatch_engine_operation(actions.engine, 'retry', {'fallback_mode': 'stand'},
                                  before_retry=actions.hook)
        self.assertEqual(actions.mock_calls, [call.hook(), call.engine.set_mode('stand'), call.engine.retry()])

    def test_invalid_operations_are_rejected_without_calling_the_engine(self):
        for method, params, error in (
            ('session_update', dict(generation=1), 'unknown method'),
            ('set_preference', dict(field='sideways', enabled=True), 'unknown preference'),
            ('confirm_prompt', dict(prompt='folded', epoch=1), 'unknown prompt'),
        ):
            with self.subTest(method=method):
                engine = Mock(spec=Engine)
                with self.assertRaisesRegex(ValueError, error):
                    dispatch_engine_operation(engine, method, params)
                self.assertEqual(engine.mock_calls, [])


if __name__ == '__main__':
    unittest.main()
