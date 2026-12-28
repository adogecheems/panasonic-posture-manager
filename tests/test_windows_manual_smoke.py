"""Watchdog safety after a failed display check, without running manual scripts."""
import ast
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

MANUAL = Path(__file__).parent / 'manual' / 'windows'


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
        self.watchdog.wait.assert_called_once()

    def test_live_worker_is_stopped_before_recovery(self):
        worker = self.scope['worker'] = Mock()
        worker.poll.return_value = None
        self.display.restore.side_effect = lambda: worker.wait.assert_called_once()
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
