"""Check Windows smoke-test decisions without importing the manual entry points."""
import ast
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from panasonic_posture.tasks import InlineExecutor
from panasonic_posture.windows.session.context import SessionPresence, WindowsSessionContext


MANUAL = Path(__file__).parent / 'manual' / 'windows'


def _power(notify, value):
    if value is not None:
        notify('display', value)
    return SimpleNamespace(close=lambda: None)


class PowerTransitionTests(unittest.TestCase):
    def test_wait_conditions_distinguish_lock_from_power_and_control_loss(self):
        path = MANUAL / 'windows_power_transition_smoke.py'
        tree = ast.parse(path.read_text(encoding='utf-8'))
        # Only the snapshot predicates are needed. Never call a Win32 function.
        accepts = {
            node.targets[0].id: eval(compile(ast.Expression(node.value.args[0]), str(path), 'eval'),
                                     {'__builtins__': {}})
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name) and node.value.func.id == 'wait'
        }
        for case, locked, power, console, expected in (
            ('ready', False, 1, 1, {'initial', 'unlocked', 'display_on'}),
            ('locked', True, 1, 1, {'locked', 'display_on'}),
            ('locked and off', True, 0, 1, {'locked', 'display_off'}),
            ('only off', False, 0, 1, {'display_off'}),
            ('other console', True, 1, 2, set()),
            ('unknown power', True, None, 1, set()),
        ):
            with self.subTest(case=case):
                context = WindowsSessionContext(
                    query=lambda: SessionPresence(1, console, True, locked),
                    power_factory=lambda notify: _power(notify, power),
                    executor=InlineExecutor(),
                    clock=lambda: 0.,
                )
                self.addCleanup(context.close)
                context.poll()
                state = context.snapshot()
                accepted = {name for name, check in accepts.items() if check(state)}
                self.assertEqual(accepted, expected)


class DisplayCleanupTests(unittest.TestCase):
    def setUp(self):
        path = MANUAL / 'windows_display_only_smoke.py'
        tree = ast.parse(path.read_text(encoding='utf-8'))
        # Isolate the controller's finally block. Only fake processes and
        # displays are in scope, even on a Windows host with a real panel.
        controller, = (node for node in ast.walk(tree) if isinstance(node, ast.With))
        cleanup, = (node.finalbody for node in controller.body if isinstance(node, ast.Try))
        self.cleanup = compile(ast.Module(cleanup, []), str(path), 'exec')
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.finished = directory / 'finished'
        self.display = Mock()
        self.watchdog = Mock()
        self.scope = dict(
            __builtins__={'Exception': Exception}, sys=SimpleNamespace(exception=sys.exception),
            worker=None, watchdog=self.watchdog,
            directory=directory, heartbeat=directory / 'heartbeat',
            WindowsDisplay=Mock(return_value=self.display), journal=Mock(),
        )

    def cleanup_after_failure(self):
        try:
            raise RuntimeError('rotation failed')
        finally:
            exec(self.cleanup, self.scope)

    def test_failure_before_worker_start_restores_display_and_keeps_original_error(self):
        with self.assertRaisesRegex(RuntimeError, 'rotation failed'):
            self.cleanup_after_failure()
        self.display.restore.assert_called_once_with()
        self.assertTrue(self.finished.exists())
        self.watchdog.wait.assert_called_once_with(timeout=3)

    def test_live_worker_is_stopped_before_recovery(self):
        worker = self.scope['worker'] = Mock()
        worker.poll.return_value = None
        self.display.restore.side_effect = lambda: worker.wait.assert_called_once_with(timeout=3)
        exec(self.cleanup, self.scope)
        worker.kill.assert_called_once_with()
        self.assertTrue(self.finished.exists())

    def test_unconfirmed_worker_exit_defers_recovery_to_watchdog(self):
        worker = self.scope['worker'] = Mock()
        worker.poll.return_value = None
        worker.wait.side_effect = TimeoutError('still running')
        with self.assertRaisesRegex(TimeoutError, 'still running'):
            exec(self.cleanup, self.scope)
        self.display.restore.assert_not_called()
        self.assertFalse(self.finished.exists())
        self.watchdog.wait.assert_not_called()

    def test_failed_restore_keeps_watchdog_armed_and_reports_both_errors(self):
        self.display.restore.side_effect = OSError('restore failed')
        with self.assertRaisesRegex(RuntimeError, 'rotation failed') as raised:
            self.cleanup_after_failure()
        self.assertIn('restore failed', '\n'.join(raised.exception.__notes__))
        self.assertFalse(self.finished.exists())
        self.watchdog.wait.assert_not_called()

    def test_standalone_cleanup_failure_is_not_suppressed(self):
        worker = self.scope['worker'] = Mock()
        worker.poll.return_value = 0
        self.display.restore.side_effect = OSError('restore failed')
        with self.assertRaisesRegex(OSError, 'restore failed'):
            exec(self.cleanup, self.scope)
        worker.kill.assert_not_called()
        self.assertFalse(self.finished.exists())
