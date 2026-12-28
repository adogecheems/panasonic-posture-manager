"""Framework-free UI rules, including stale callbacks and failed writes."""
from concurrent.futures import CancelledError, Future
import subprocess
import sys
import unittest

from panasonic_posture.frontend.state import PostureModel, Detail, notice_confirmable, notice_token
from panasonic_posture.frontend.actions import SettingsModel, ActionRunner
from panasonic_posture.model import StateSnapshot


def state(**values):
    result = StateSnapshot().to_dict()
    result.update(instance='one', generation=1, target={'mode': 'tent'},
                  manual='tent', pose='laptop', hardware=False, hardware_status='ok',
                  session_connected=True, supported=True, support_tier='validated',
                  sensor_source='test-sensor')
    result.update(values)
    return result


class Client:
    def __init__(self):
        self.calls = []
        self.refreshes = 0

    def set_mode(self, value):
        future = Future()
        self.calls.append(('mode', value, future))
        return future

    def set_preference(self, field, value):
        future = Future()
        self.calls.append((field, value, future))
        return future

    def refresh(self):
        self.refreshes += 1


class FrontendTests(unittest.TestCase):
    def test_automatic_laptop_default_waits_for_the_first_switch_reading(self):
        for source, hardware, mode in (
            ('absent switch', False, 'laptop'),
            ('waiting for event', None, 'unavailable'),
        ):
            with self.subTest(source=source):
                model = PostureModel()
                initial = state(manual='auto', hardware=hardware, hardware_status='absent',
                                target={'mode': mode}, applied={'mode': 'laptop'} if hardware is False else None)
                model.update(initial, 0)
                model.update(initial, 30)
                self.assertEqual(model.pose, 'unknown')
                self.assertEqual(model.detail, Detail.FOLD)
                model.update(dict(initial, hardware=True, hardware_status='ok'), 31)
                self.assertEqual(model.pose, 'tablet')
                self.assertEqual(model.detail, Detail.NONE)

    def test_startup_prompt_cannot_confirm_a_laptop_without_a_switch(self):
        for prompt, applied in (('tent', None), ('stand', {'mode': 'laptop'})):
            with self.subTest(prompt=prompt):
                model = PostureModel()
                initial = state(manual='auto', pose=prompt, hardware_status='absent',
                                target={'mode': 'laptop'}, applied=applied,
                                pending_notification=1, pending_prompt=prompt)
                model.update(initial, 0)
                self.assertEqual(model.pose, 'unknown')
                model.update(dict(initial, hardware=True, hardware_status='ok'), 1)
                self.assertEqual(model.pose, 'tablet')

    def test_no_switch_does_not_hide_software_postures_or_a_real_laptop_reading(self):
        for manual, mode, status in (
            ('auto', 'laptop', 'ok'), ('laptop', 'laptop', 'absent'),
            ('auto', 'tent', 'absent'), ('auto', 'stand', 'absent'),
        ):
            with self.subTest(manual=manual, mode=mode, status=status):
                model = PostureModel()
                model.update(state(manual=manual, pose=mode, hardware_status=status,
                                   target={'mode': mode}, applied={'mode': mode}), 0)
                self.assertEqual(model.pose, mode)
                self.assertEqual(model.detail, Detail.NONE)

    def test_failed_initial_read_does_not_show_a_laptop_or_a_fold_instruction(self):
        for status in ('permission', 'read_error', 'ambiguous'):
            with self.subTest(status=status):
                model = PostureModel()
                model.update(state(manual='auto', hardware=None, hardware_status=status,
                                   target={'mode': 'unavailable'}), 0)
                self.assertEqual(model.pose, 'unknown')
                self.assertEqual(model.detail, Detail.SWITCH)

    def test_platform_mode_capabilities_restrict_selection_without_changing_defaults(self):
        model = SettingsModel(Client(), lambda: None, lambda error: None)
        model.update(state())
        self.assertFalse(model.mode_enabled('tablet'))
        model.update(state(available_modes=['auto', 'laptop', 'tent', 'stand']))
        self.assertTrue(model.mode_enabled('tent'))
        self.assertFalse(model.mode_enabled('tablet'))
    def test_preference_capability_does_not_enable_device_controls(self):
        model = SettingsModel(Client(), lambda: None, lambda error: None)
        model.update(state(supported=False, support_tier='unsupported', preferences_available=True))
        self.assertTrue(model.preference_enabled('tent_enabled'))
        self.assertFalse(model.mode_enabled('tent'))
        model.update(state(supported=False, support_tier='unsupported'))
        self.assertFalse(model.preference_enabled('tent_enabled'))

    def test_settings_render_signature_tracks_only_visible_control_content(self):
        model = SettingsModel(Client(), lambda: None, lambda error: None)
        model.update(state())
        baseline = model.render_signature()

        model.update(state(generation=99, pose='stand',
                           target={'mode': 'laptop'}, applied={'mode': 'laptop'}))
        self.assertEqual(model.render_signature(), baseline)

        model.update(state(tent_enabled=False))
        self.assertNotEqual(model.render_signature(), baseline)

        model.update(state(manual='stand'))
        self.assertNotEqual(model.render_signature(), baseline)

        model.queue('stand_prompt', True)
        self.assertNotEqual(model.render_signature(), baseline)

    def test_import_without_gui_or_linux(self):
        result = subprocess.run([sys.executable, '-S', '-c', '''
import sys
class Block:
    def find_spec(self, name, path=None, target=None):
        if name == 'gi' or name.startswith(('PyQt', 'PySide', 'panasonic_posture.linux')):
            raise AssertionError(name)
sys.meta_path.insert(0, Block())
from panasonic_posture.frontend import ports, state, actions
'''], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_transition_evidence_and_invalidation(self):
        model = PostureModel()
        model.update(state(), 10)
        self.assertEqual(model.pose, 'tent')
        self.assertEqual(model.detail, Detail.NONE)
        model.update(state(), 11)
        self.assertEqual(model.deadline, 12)
        model.advance(12)
        self.assertEqual(model.detail, Detail.SLOW)
        model.update(state(instance='two'), 13)
        self.assertFalse(model.slow)
        model.update(state(instance='two', applied={'mode': 'tent'}), 14)
        self.assertIsNone(model.deadline)
        model.update(state(error_code='internal-error'), 15)
        self.assertEqual(model.pose, 'laptop')
        self.assertEqual(model.detail, Detail.ERROR)
        model.disconnect()
        self.assertIsNone(model.deadline)
        self.assertEqual(model.detail, Detail.DISCONNECTED)

    def test_clicked_notice_requires_the_same_current_actionable_snapshot(self):
        current = state(pending_notification=4, pending_prompt='tent')
        notice = notice_token(current)
        self.assertTrue(notice_confirmable(current, notice))
        for changes in (
            {'instance': 'two'}, {'pending_notification': 5}, {'pending_prompt': 'stand'},
            {'session_connected': False}, {'supported': False},
            {'error_code': 'display-unavailable'}, {'hardware': True},
        ):
            with self.subTest(changes=changes):
                changed = dict(pending_notification=4, pending_prompt='tent')
                changed.update(changes)
                self.assertFalse(notice_confirmable(state(**changed), notice))
        self.assertFalse(notice_confirmable(None, notice))
        self.assertFalse(notice_confirmable(current, None))

    def test_return_auto_requires_supported_connected_manual_state(self):
        model = PostureModel()
        self.assertFalse(model.can_return_auto)
        for values, expected in (({'manual': 'tent'}, True),
                                 ({'manual': 'auto'}, False),
                                 ({'hardware': True}, False),
                                 ({'supported': False}, False)):
            model.update(state(**values), 0)
            self.assertEqual(model.can_return_auto, expected)
        model.disconnect()
        self.assertFalse(model.can_return_auto)
        settings = SettingsModel(Client(), lambda: None, lambda error: None)
        settings.update(state(tent_enabled=False, hardware=False))
        self.assertTrue(settings.mode_enabled('tent'))

    def test_display_and_detail_priority(self):
        model = PostureModel()
        model.update(state(manual='auto', applied={'mode': 'laptop'}, pose='stand'), 0)
        self.assertEqual(model.pose, 'stand')
        model.update(state(applied={'mode': 'hardware'}), 0)
        self.assertEqual(model.pose, 'tablet')
        model.update(state(pose='unknown', manual='auto', target={'mode': 'unavailable'}), 1)
        self.assertEqual(model.pose, 'tablet')
        self.assertEqual(model.detail, Detail.NONE)
        model.update(state(session_connected=False, supported=False), 2)
        self.assertEqual(model.detail, Detail.SESSION)
        model.update(state(target={'mode': 'unavailable'}, hardware=None), 3)
        self.assertEqual(model.detail, Detail.SWITCH)

    def test_unconfirmed_auto_prompt_keeps_the_last_confirmed_pose(self):
        for prompt, detected in (('tent', 'tent'), ('stand', 'stand')):
            with self.subTest(prompt=prompt):
                model = PostureModel()
                model.update(state(
                    manual='auto', target={'mode': 'laptop'},
                    applied={'mode': 'laptop'}, pose=detected,
                    pending_notification=7, pending_prompt=prompt,
                ), 0)
                self.assertEqual(model.pose, 'laptop')

                model.update(state(
                    manual='auto', target={'mode': prompt},
                    applied={'mode': prompt}, pose=detected,
                    pending_notification=None, pending_prompt=None,
                ), 1)
                self.assertEqual(model.pose, prompt)

    def test_unconfirmed_auto_prompt_defaults_to_laptop_without_prior_result(self):
        model = PostureModel()
        model.update(state(
            manual='auto', target={'mode': 'laptop'}, applied=None, pose='tent',
            pending_notification=7, pending_prompt='tent',
        ), 0)
        self.assertEqual(model.pose, 'laptop')

    def test_settings_coalesce_failure_and_disconnect(self):
        client, errors, changes = Client(), [], []
        model = SettingsModel(client, lambda: changes.append(True), errors.append)
        model.update(state(manual='auto'))
        model.queue('manual', 'tent')
        model.queue('manual', 'stand')
        model.update(state(manual='auto'))
        self.assertEqual(model.value('manual'), 'stand')
        client.calls[0][2].set_exception(RuntimeError('old'))
        self.assertFalse(errors)
        self.assertEqual(client.calls[1][:2], ('mode', 'stand'))
        client.calls[1][2].set_exception(RuntimeError('current'))
        self.assertEqual(model.value('manual'), 'auto')
        self.assertEqual(len(errors), 1)
        model.queue('tent_enabled', False)
        old = client.calls[-1][2]
        model.disconnect()
        model.update(state())
        model.queue('tent_enabled', True)
        old.set_exception(RuntimeError('stale'))
        self.assertTrue(model.value('tent_enabled'))
        self.assertEqual(len(errors), 1)
        client.calls[-1][2].set_result(None)
        model.update(state(hardware=True, tent_enabled=False))
        self.assertFalse(model.mode_enabled('laptop'))
        self.assertFalse(model.preference_enabled('tent_prompt'))

    def test_synchronous_failure_does_not_stick(self):
        errors = []
        client = Client()
        def fail(value):
            raise OSError('transport')
        client.set_mode = fail
        model = SettingsModel(client, lambda: None, errors.append)
        model.update(state(manual='auto'))
        model.queue('manual', 'tent')
        self.assertEqual(model.value('manual'), 'auto')
        self.assertFalse(model.active)
        self.assertEqual(len(errors), 1)

    def test_action_results_release_busy_state_and_report_the_correct_outcome(self):
        for outcome in ('success', 'failure', 'cancelled', 'synchronous_failure'):
            with self.subTest(outcome=outcome):
                changes, errors, successes = [], [], []
                runner = ActionRunner(lambda: changes.append(runner.busy), errors.append,
                                      lambda: successes.append(True))
                future, failure = Future(), OSError('transport failed')

                def action():
                    if outcome == 'synchronous_failure':
                        raise failure
                    return future

                self.assertTrue(runner.run('confirm', action))
                if outcome != 'synchronous_failure':
                    self.assertEqual(runner.busy, 'confirm')
                    self.assertFalse(runner.run('retry', lambda: self.fail('duplicate action ran')))
                    if outcome == 'success':
                        future.set_result(None)
                    elif outcome == 'failure':
                        future.set_exception(failure)
                    else:
                        future.cancel()
                self.assertIsNone(runner.busy)
                self.assertEqual(changes, ['confirm', None])
                self.assertEqual(successes, [True] if outcome == 'success' else [])
                if outcome == 'cancelled':
                    self.assertEqual(len(errors), 1)
                    self.assertIsInstance(errors[0], CancelledError)
                else:
                    self.assertEqual(errors, [] if outcome == 'success' else [failure])

    def test_old_action_results_cannot_affect_a_new_connection(self):
        for outcome in ('success', 'failure', 'cancelled'):
            with self.subTest(outcome=outcome):
                events = []
                runner = ActionRunner(lambda: events.append('changed'),
                                      lambda error: events.append('failed'),
                                      lambda: events.append('succeeded'))
                old, new = Future(), Future()
                runner.run('confirm', lambda: old)
                runner.disconnect()
                runner.run('retry', lambda: new)
                before = events.copy()
                if outcome == 'success':
                    old.set_result(None)
                elif outcome == 'failure':
                    old.set_exception(RuntimeError('stale'))
                else:
                    old.cancel()
                self.assertEqual(events, before)
                self.assertEqual(runner.busy, 'retry')
                new.set_result(None)
                self.assertEqual(events[len(before):], ['succeeded', 'changed'])
                self.assertIsNone(runner.busy)

    def test_independent_settings_and_cancelled_request(self):
        client, errors = Client(), []
        model = SettingsModel(client, lambda: None, errors.append)
        model.update(state())
        model.queue('manual', 'stand')
        model.queue('tent_prompt', False)
        self.assertEqual(len(client.calls), 2)
        client.calls[0][2].cancel()
        self.assertEqual(model.active, {'tent_prompt'})
        self.assertEqual(len(errors), 1)
        client.calls[1][2].set_result(None)
        self.assertFalse(model.active)

    def test_disconnected_settings_do_not_write(self):
        client = Client()
        model = SettingsModel(client, lambda: None, lambda error: None)
        model.queue('manual', 'tent')
        self.assertFalse(client.calls)
        self.assertFalse(model.mode_enabled('tent'))
        self.assertFalse(model.preference_enabled('tent_enabled'))

    def test_widget_pages_do_not_encode_transport_messages(self):
        import ast
        from pathlib import Path
        root = Path(__file__).resolve().parents[1] / 'src/panasonic_posture'
        for filename in ('linux/ui/posture.py', 'linux/ui/settings.py', 'windows/ui/pages.py'):
            tree = ast.parse((root / filename).read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    self.assertNotIn(node.func.attr, ('call', 'Variant'), filename)
