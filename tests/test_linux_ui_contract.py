"""Python UI contracts and real widget checks on a private Broadway display."""
from concurrent.futures import Future
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import Mock

from tests._test_support import require_linux

require_linux()

from panasonic_posture.contracts import ALL_ERROR_CODES
from panasonic_posture.model import StateSnapshot, Target
from panasonic_posture.linux.ui.errors import describe_error, ServiceUnavailable
from panasonic_posture.linux.session.errors import ERROR_MESSAGES, error_text
from panasonic_posture.linux.ui.service import PostureService, parse_state
from panasonic_posture.linux.ui.common import DATA_ROOT, _
from gi.repository import GLib

ROOT = Path(__file__).resolve().parents[1]


def state(**values):
    result = StateSnapshot().to_dict()
    result.update(generation=1, target=Target(mode='laptop', tablet=False, rotation=0).to_dict(), session_connected=True,
                  supported=True, support_tier='validated', sensor_source='sysfs',
                  hardware=False, hardware_status='ok')
    result.update(values)
    return result


class FakeService(PostureService):
    def __init__(self):
        self.calls = []
        self.refreshes = 0
        self.stopped = False

    def call(self, method, parameters=None):
        future = Future()
        self.calls.append((method, parameters.unpack() if parameters else None, future))
        return future

    def retry(self, mode):
        return self.call('Retry')

    def refresh(self):
        self.refreshes += 1

    def start(self, on_state, on_unavailable):
        self.on_state, self.on_unavailable = on_state, on_unavailable

    def stop(self):
        self.stopped = True


class ProtocolTests(unittest.TestCase):
    def test_operation_adapter_encodes_existing_bus_contract(self):
        service = PostureService()
        fake = FakeService()
        service.call = fake.call
        service.set_mode('stand')
        service.set_preference('tent_enabled', False)
        service.set_preference('tent_prompt', True)
        service.set_preference('stand_prompt', False)
        service.confirm_prompt('tent', 7)
        service.confirm_prompt('stand', 8)
        service.calibrate()
        service.reset_calibration()
        self.assertEqual([call[:2] for call in fake.calls], [
            ('SetMode', ('stand',)), ('SetTentEnabled', (False,)),
            ('SetTentPrompt', (True,)), ('SetStandPrompt', (False,)),
            ('ConfirmTent', (7,)), ('ConfirmStand', (8,)),
            ('CalibrateSensor', None), ('ResetSensorCalibration', None)])

    def test_error_mapping_shared_and_details_hidden(self):
        self.assertEqual(set(ERROR_MESSAGES), set(ALL_ERROR_CODES))
        for code in ALL_ERROR_CODES:
            message = describe_error(Exception(f'GDBus.Error:work.mmoe.panasonic.Posture.Error: {code}: PRIVATE'))
            self.assertEqual(message, error_text(code))
            self.assertNotIn('PRIVATE', message)
        self.assertEqual(describe_error(ServiceUnavailable()), _('Background service unavailable'))
        self.assertEqual(describe_error(Exception('AccessDenied: PRIVATE')), error_text('access-denied'))

    def test_removed_suspend_wake_fields_do_not_reappear_in_state(self):
        decoded = parse_state(json.dumps(state(
            suspend_touch_wake=True, suspend_touch_wake_available=True)))
        self.assertNotIn('suspend_touch_wake', decoded)
        self.assertNotIn('suspend_touch_wake_available', decoded)

    def test_parse_state_strict_and_compatible_defaults(self):
        raw = state()
        for field in ('tent_enabled', 'posture_pending', 'touch_wake'):
            raw.pop(field)
        decoded = parse_state(json.dumps(raw))
        self.assertTrue(decoded['tent_enabled'])
        self.assertFalse(decoded['posture_pending'])
        self.assertIsNone(decoded['touch_wake'])
        for change in ({'version': 999}, {'generation': True}, {'target': []},
                       {'posture_pending': 1}, {'applied': []}, {'manual': 'invalid'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                parse_state(json.dumps(dict(raw, **change)))

    def test_retry_fallback_only_for_unknown_method(self):
        service = PostureService()
        fake = FakeService()
        service.call = fake.call
        result = service.retry('tent')
        fake.calls[0][2].set_exception(Exception('UnknownMethod'))
        self.assertEqual(fake.calls[1][:2], ('SetMode', ('tent',)))
        fake.calls[1][2].set_result(None)
        self.assertIsNone(result.result())
        result = service.retry('tent')
        fake.calls[-1][2].set_exception(Exception('AccessDenied'))
        self.assertIn('AccessDenied', str(result.exception()))
        self.assertEqual(len(fake.calls), 3)

    def test_old_proxy_refresh_action_and_signal_are_ignored(self):
        class Proxy:
            def __init__(self):
                self.pending = []
                self.disconnected = []
            def call(self, *args):
                self.pending.append(args[-1])
            def call_finish(self, result):
                if isinstance(result, BaseException):
                    raise result
                return GLib.Variant('(s)', (json.dumps(state()),))
            def disconnect(self, handler):
                self.disconnected.append(handler)
        old, new = Proxy(), Proxy()
        service = PostureService()
        states, unavailable = [], []
        service._on_state = states.append
        service._on_unavailable = lambda: unavailable.append(True)
        service._proxy = old
        service._handlers = [1, 2]
        service.refresh()
        action = service.call('SetMode')
        service._drop_proxy()
        self.assertEqual(old.disconnected, [1, 2])
        service._proxy = new
        old.pending[0](old, None)
        old.pending[1](old, None)
        self.assertIsInstance(action.exception(), ServiceUnavailable)
        service._signal(old, '', 'StateChanged', GLib.Variant('(s)', (json.dumps(state()),)))
        self.assertEqual(states, [])
        self.assertEqual(unavailable, [])
        service.refresh()
        new.pending[0](new, None)
        self.assertEqual(len(states), 1)
        service.stop()

    def test_late_refresh_cannot_replace_a_newer_signal(self):
        service = PostureService()
        self.addCleanup(service.stop)
        proxy = Mock()
        service._proxy = proxy
        states = []
        service._on_state = states.append
        pending = state()
        applied = state(applied=pending['target'])

        service.refresh()
        finish = proxy.call.call_args.args[-1]
        service._signal(proxy, ':1.1', 'StateChanged',
                        GLib.Variant('(s)', (json.dumps(applied),)))
        proxy.call_finish.return_value = GLib.Variant('(s)', (json.dumps(pending),))
        finish(proxy, None)

        self.assertEqual([snapshot['applied'] for snapshot in states], [applied['applied']])

    def test_replaced_owner_invalidates_connection_and_pending_actions(self):
        class Proxy:
            def get_name_owner(self):
                return ':1.2'
        service = PostureService()
        service._proxy = Proxy()
        service._owner = ':1.1'
        unavailable = []
        service._on_unavailable = lambda: unavailable.append(True)
        service._owner_changed(service._proxy)
        self.assertEqual(unavailable, [True])
        self.assertIsNone(service._proxy)
        self.assertTrue(service._retry_id)
        service.stop()
        self.assertFalse(service._retry_id)

    def test_malformed_signal_does_not_break_connection(self):
        service = PostureService()
        self.addCleanup(service.stop)
        proxy = Mock()
        service._proxy = proxy
        service.refresh()
        request = service._state_request
        with self.assertLogs('panasonic_posture.linux.ui.service', level='ERROR'):
            service._signal(proxy, '', 'StateChanged', GLib.Variant('()', ()))
            service._signal(proxy, '', 'StateChanged', GLib.Variant('(s)', ('[]',)))
        self.assertIs(service._state_request, request)
        self.assertFalse(request.is_cancelled())
        self.assertIs(service._proxy, proxy)

    def test_bad_state_and_render_error_do_not_drop_connection(self):
        service = PostureService()
        proxy = object()
        service._proxy = proxy
        service._on_state = lambda value: (_ for _ in ()).throw(RuntimeError('widget'))
        with self.assertLogs('panasonic_posture.linux.ui.service', level='ERROR'):
            service._emit_state('[]')
            service._emit_state(json.dumps(state()))
        self.assertIs(service._proxy, proxy)
        service.stop()

    def test_per_uid_name_remains_valid(self):
        from gi.repository import Gio
        from panasonic_posture.linux.contracts import session_name
        self.assertTrue(Gio.dbus_is_name(session_name(1000)))

    def test_python_entry_and_packaging(self):
        import inspect
        from panasonic_posture.linux.app.cli import launch_ui
        self.assertNotIn('execv', inspect.getsource(launch_ui))
        for name in ('packaging/linux/aur/PKGBUILD', 'packaging/linux/aur/.SRCINFO',
                     'packaging/linux/aur-bin/PKGBUILD.in', 'packaging/linux/deb/control.in',
                     'packaging/linux/rpm/panasonic-posture-manager.spec.in'):
            self.assertNotIn('gjs', (ROOT / name).read_text())
        self.assertFalse(list((ROOT / 'data/ui').glob('*.js')))


class WidgetTests(unittest.TestCase):
    """Run each scenario in a new process so GTK never uses the real display."""
    @classmethod
    def setUpClass(cls):
        broadway = shutil.which('gtk4-broadwayd')
        if not broadway:
            raise unittest.SkipTest('gtk4-broadwayd is required')
        cls.temp = tempfile.TemporaryDirectory()
        cls.env = dict(os.environ, GDK_BACKEND='broadway', GTK_A11Y='none',
                       XDG_RUNTIME_DIR=cls.temp.name, LANG='C', LANGUAGE='C',
                       GIO_USE_VFS='local', GSETTINGS_BACKEND='memory',
                       PYTHONPATH=str(ROOT / 'src') + ':' + str(ROOT / 'tests'))
        config = Path(cls.temp.name) / 'bus.conf'
        bus_config = ET.Element('busconfig')
        ET.SubElement(bus_config, 'type').text = 'session'
        ET.SubElement(bus_config, 'listen').text = f'unix:tmpdir={cls.temp.name}'
        ET.SubElement(bus_config, 'auth').text = 'EXTERNAL'
        policy = ET.SubElement(bus_config, 'policy', {'context': 'default'})
        ET.SubElement(policy, 'allow', {'send_destination': '*'})
        ET.SubElement(policy, 'allow', {'own': '*'})
        ET.SubElement(policy, 'allow', {'eavesdrop': 'true'})
        config.write_text(ET.tostring(bus_config, encoding='unicode') + '\n')
        cls.bus_config = config
        # Choose a private socket and port; never attach to an existing display.
        import socket
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        number = port
        cls.env['BROADWAY_DISPLAY'] = f':{number}'
        cls.server = subprocess.Popen([broadway, '--port', str(port), f':{number}'], env=cls.env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        socket_path = Path(cls.temp.name) / f'broadway{number + 1}.socket'
        deadline = time.monotonic() + 5
        while not socket_path.exists() and time.monotonic() < deadline and cls.server.poll() is None:
            time.sleep(.02)
        if not socket_path.exists():
            cls.server.terminate()
            _, error = cls.server.communicate(timeout=5)
            cls.temp.cleanup()
            raise RuntimeError(f'Private Broadway failed: {error!r}')

    @classmethod
    def tearDownClass(cls):
        cls.server.terminate()
        cls.server.communicate(timeout=5)
        cls.temp.cleanup()

    def run_ui(self, body):
        prelude = '''
from test_linux_ui_contract import FakeService, state
from panasonic_posture.linux.ui import app
from panasonic_posture.linux.ui.posture import PosturePage
from panasonic_posture.linux.ui.settings import SettingsPage
from gi.repository import Adw, Gtk, Gdk, GLib
Adw.init()
service = FakeService()
toasts = []
page = PosturePage(service, toasts.append)
settings = SettingsPage(service, toasts.append)
s = state()
page.update(s)
settings.update(s)
'''
        result = subprocess.run(['dbus-run-session', '--config-file', str(self.bus_config), '--', sys.executable, '-c', prelude + body],
                                env=self.env, text=True, capture_output=True, timeout=40)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        self.assertNotIn('CRITICAL', result.stderr)

    def test_pages_and_window_shell(self):
        self.run_ui('''
application = app.Application(application_id='work.mmoe.Posture.Test', service_factory=lambda: service)
assert application.register(None)
application.ensure_ui()
assert application.window.get_default_size() == (500, 660)
assert application.stack.get_visible_child_name() == 'posture'
service.on_state(s)
assert application.settings_page.radios['auto'].get_active()
service.on_unavailable()
assert not application.settings_page.radios['auto'].get_sensitive()
loop = GLib.MainLoop()
GLib.timeout_add(150, lambda: (loop.quit(), False)[1])
loop.run()
application._shutdown(application)
assert service.stopped
page.close()
''')

    def test_real_second_launch_ignores_the_retired_settings_option(self):
        self.run_ui('''
import subprocess, sys
application = app.Application(service_factory=lambda: service)
assert application.register(None)
application.ensure_ui()
remote = subprocess.Popen([sys.executable, '-m', 'panasonic_posture.linux.app.cli', '--settings'],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
loop = GLib.MainLoop()
expired = []
def poll():
    if remote.poll() is not None:
        loop.quit()
        return False
    return True
def timeout():
    expired.append(True)
    remote.terminate()
    loop.quit()
    return False
poll_id = GLib.timeout_add(10, poll)
timeout_id = GLib.timeout_add(5000, timeout)
loop.run()
if expired:
    GLib.source_remove(poll_id)
else:
    GLib.source_remove(timeout_id)
output, errors = remote.communicate(timeout=5)
assert not expired, errors
assert remote.returncode == 0, errors
assert application.stack.get_visible_child_name() == 'posture'
application._shutdown(application)
page.close()
''')

    def test_displayed_pose_and_readiness(self):
        self.run_ui('''
assert page.detail.get_label() == ''
assert not page.detail.get_visible()
for pose, expected in [('tent','Tent'),('stand','Stand'),('tablet','Tablet'),('laptop','Laptop')]:
    page.update(state(pose=pose, applied={'mode': 'laptop'}))
    assert page.heading.get_label() == expected
page.update(state(manual='tent', target={'mode':'tent'}, pose='laptop'))
assert page.heading.get_label() == 'Tent'
page.update(state(manual='tent', target={'mode':'tent'}, pose='laptop', error_code='internal-error'))
assert page.heading.get_label() == 'Laptop'
assert page.detail.get_label() == 'Mode change failed. An unexpected error occurred. Try again.'
page.update(state(pose='unknown', target={'mode':'unavailable'}, hardware=True))
assert page.heading.get_label() == 'Tablet'
assert not page.detail.get_visible()
page.update(state(target={'mode':'unavailable'}, hardware=None))
assert page.detail.get_label() == 'Cannot tell if the screen is folded back. Open the device like a laptop and try again.'
page.update(state(target={'mode':'unavailable'}, sensor_source='starting'))
assert page.detail.get_label() == 'Waiting for sensor readings. Keep the device still. Switching will resume automatically.'
page.update(state(supported=False))
assert 'does not support' in page.detail.get_label()
page.update(state(support_tier='compatible'))
assert not page.detail.get_visible()
page.update(state(session_connected=False))
assert page.detail.get_label() == 'Waiting for the desktop…'
page.set_unavailable()
assert page.detail.get_label() == 'Background service unavailable'
page.close()
''')

    def test_startup_waits_for_the_first_physical_reading(self):
        self.run_ui('''
for folded, label in ((True, 'Tablet'), (False, 'Laptop')):
    page.update(state(hardware_status='absent', applied={'mode': 'laptop'}))
    assert page.heading.get_label() == 'Posture unconfirmed'
    assert not page.drawing.get_visible()
    assert 'fold it all the way back' in page.detail.get_label()
    page.update(state(hardware=folded, hardware_status='ok'))
    assert page.heading.get_label() == label
    assert page.drawing.get_visible() and page._pixbuf is not None
    assert not page.detail.get_visible()
page.close()
''')

    def test_transition_timer_and_generation_cleanup(self):
        self.run_ui('''
assert not page.detail.get_visible()
loop = GLib.MainLoop()
GLib.timeout_add(2150, lambda: (loop.quit(), False)[1])
loop.run()
assert 'longer than usual' in page.detail.get_label()
page.update(state(generation=2))
assert not page._slow
page.update(state(generation=2, applied={'mode':'laptop'}))
assert page._timer == 0
page.update(state(generation=3))
page.set_unavailable()
assert page._timer == 0
page.close()
''')

    def test_return_to_automatic_and_disconnect(self):
        self.run_ui('''
assert not page.auto_button.get_visible()
page.update(state(manual='tent', target={'mode':'tent'}))
assert page.auto_button.get_visible()
page.auto_button.emit('clicked')
assert service.calls[-1][:2] == ('SetMode', ('auto',))
assert not page.auto_button.get_sensitive()
page.auto_button.emit('clicked')
assert len(service.calls) == 1
service.calls[-1][2].set_exception(Exception('internal-error'))
assert page.auto_button.get_sensitive()
page.update(state(manual='auto'))
assert not page.auto_button.get_visible()
page.update(state(manual='stand'))
page.set_unavailable()
assert not page.auto_button.get_visible()
page.close()
''')

    def test_confirmation_dedup_and_current_prompt(self):
        self.run_ui('''
page.update(state(pending_notification=8, pending_prompt='tent'))
page.confirm_button.emit('clicked')
assert service.calls[-1][:2] == ('ConfirmTent', (8,))
assert not page.confirm_button.get_sensitive()
page.confirm_button.emit('clicked')
assert len(service.calls) == 1
page.update(state(pending_notification=9, pending_prompt='stand'))
service.calls[0][2].set_result(None)
assert page.confirm_button.get_label() == 'Enter stand mode'
assert page.confirm_button.get_sensitive()
page.retry_button.emit('clicked')
assert service.calls[-1][0] == 'Retry'
service.calls[-1][2].set_exception(Exception('internal-error: PRIVATE'))
assert 'PRIVATE' not in page.detail.get_label()
page.close()
''')

    def test_settings_coalesce_and_failure_resync(self):
        self.run_ui('''
assert 'tablet' not in settings.radios
settings.radios['tent'].set_active(True)
settings.radios['stand'].set_active(True)
assert len(service.calls) == 1
settings.update(s)
assert settings.radios['stand'].get_active()
service.calls[0][2].set_exception(Exception('old failure'))
assert service.calls[1][:2] == ('SetMode', ('stand',))
assert not toasts
service.calls[1][2].set_exception(Exception('internal-error'))
assert settings.radios['auto'].get_active()
assert len(toasts) == 1
assert 'suspend_touch_wake' not in settings.switches
for field, method in [('tent_enabled','SetTentEnabled'),('tent_prompt','SetTentPrompt'),('stand_prompt','SetStandPrompt')]:
    initial = settings.switches[field].get_active()
    settings.switches[field].set_active(not initial)
    settings.switches[field].set_active(initial)
    before = len(service.calls)
    assert service.calls[-1][0] == method
    service.calls[-1][2].set_result(None)
    assert len(service.calls) == before + 1
    service.calls[-1][2].set_result(None)
page.close()
''')

    def test_keyboard_and_hardware_safety(self):
        self.run_ui('''
window = Gtk.Window()
window.set_child(settings.widget)
window.present()
settings.radios['auto'].grab_focus()
assert settings.browse_modes(settings.radios['auto'], Gdk.KEY_Down)
assert settings.radios['auto'].get_active()
assert not service.calls
settings.update(state(hardware=True))
assert not any(b.get_sensitive() for b in settings.radios.values())
settings.update(state(tent_enabled=False))
assert settings.radios['tent'].get_sensitive()
assert not settings.switches['tent_prompt'].get_sensitive()
settings.set_unavailable()
assert not any(b.get_sensitive() for b in settings.radios.values())
page.close()
''')

    def test_calibration_and_stale_results(self):
        self.run_ui('''
settings._calibrate()
assert service.calls[-1][0] == 'CalibrateSensor'
assert not settings.calibrate_button.get_sensitive()
service.calls[-1][2].set_result(None)
assert toasts[-1] == 'Sensor calibrated.'
settings.update(state(sensor_calibrated=True))
assert settings.reset_button.get_visible()
settings._calibrate(True)
service.calls[-1][2].set_exception(Exception('calibration-not-ready: PRIVATE'))
assert 'PRIVATE' not in toasts[-1]
assert toasts[-1] == (
    'Could not reset calibration. Open the device like a laptop on a level desk. '
    'Leave it still for about two seconds and try again.'
)
settings.radios['tent'].set_active(True)
old = service.calls[-1][2]
settings.set_unavailable()
settings.update(s)
settings.radios['stand'].set_active(True)
old.set_exception(Exception('old failure'))
assert settings.radios['stand'].get_active()
page.update(state(pending_notification=1))
page.confirm_button.emit('clicked')
old = service.calls[-1][2]
page.set_unavailable()
old.set_exception(Exception('old failure'))
before = len(service.calls)
page.confirm_button.emit('clicked')
assert len(service.calls) == before
assert page.detail.get_label() == 'Background service unavailable'
page.close()
''')

    def test_real_async_bus_connection_signal_retry_and_reconnect(self):
        self.run_ui('''
from gi.repository import Gio
from panasonic_posture.linux.ui.service import PostureService
from panasonic_posture.linux.contracts import NAME, PATH, IFACE, DBUS_XML
bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
flags = Gio.DBusCallFlags.NONE
bus.call_sync('org.freedesktop.DBus','/org/freedesktop/DBus','org.freedesktop.DBus',
              'RequestName', GLib.Variant('(su)', (NAME, 0)), None, flags, 1000, None)
methods = []
def invoke(connection, sender, path, interface, method, parameters, invocation):
    methods.append((method, parameters.unpack()))
    if method == 'GetState':
        import json
        invocation.return_value(GLib.Variant('(s)', (json.dumps(s),)))
    else:
        invocation.return_value(None)
registration = bus.register_object(PATH, Gio.DBusNodeInfo.new_for_xml(DBUS_XML).interfaces[0], invoke, None, None)
client = PostureService(bus)
states, unavailable = [], []
def on_state(snapshot):
    states.append(snapshot)
    page.update(snapshot)
client.start(on_state, lambda: unavailable.append(True))
def wait_until(predicate):
    loop = GLib.MainLoop()
    expired = []
    def check():
        if predicate():
            loop.quit()
            return False
        return True
    def timeout():
        expired.append(True)
        loop.quit()
        return False
    check_id = GLib.timeout_add(10, check)
    timeout_id = GLib.timeout_add(5000, timeout)
    loop.run()
    if expired:
        GLib.source_remove(check_id)
    else:
        GLib.source_remove(timeout_id)
    assert not expired, 'async operation timed out'
wait_until(lambda: len(states) == 1)
result = client.call('SetTentEnabled', GLib.Variant('(b)', (False,)))
wait_until(result.done)
assert result.exception() is None
assert methods[-1] == ('SetTentEnabled', (False,))
import json
s = state(generation=2)
bus.emit_signal(None, PATH, IFACE, 'StateChanged', GLib.Variant('(s)', (json.dumps(s),)))
wait_until(lambda: len(states) == 2 and states[-1]['generation'] == 2)
wait_until(lambda: page._slow)
assert 'longer than usual' in page.detail.get_label()
# The service commits the display during the same generation. Simulate a lost
# final signal and require the live client to read back the applied snapshot.
s = dict(s, applied=s['target'])
wait_until(lambda: len(states) == 3 and states[-1]['applied'] == s['target'])
assert not page.detail.get_visible()
reads = methods.count(('GetState', ()))
wait_until(lambda: methods.count(('GetState', ())) > reads and client._state_request is None)
assert len(states) == 3
bus.call_sync('org.freedesktop.DBus','/org/freedesktop/DBus','org.freedesktop.DBus',
              'ReleaseName', GLib.Variant('(s)', (NAME,)), None, flags, 1000, None)
wait_until(lambda: bool(unavailable))
assert client._proxy is None
assert not client._poll_id
bus.call_sync('org.freedesktop.DBus','/org/freedesktop/DBus','org.freedesktop.DBus',
              'RequestName', GLib.Variant('(su)', (NAME, 0)), None, flags, 1000, None)
wait_until(lambda: len(states) == 4)
client.stop()
assert not client._poll_id
bus.unregister_object(registration)
page.close()
''')

    def test_four_illustrations_all_themes_cache_and_missing_assets(self):
        self.run_ui('''
from panasonic_posture.linux.ui.illustration import POSES, posture_pixbuf, _CACHE, CACHE_LIMIT
from panasonic_posture.linux.ui.common import DATA_ROOT
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
assert POSES == {'laptop', 'stand', 'tent', 'tablet'}
assert not (DATA_ROOT / 'unknown.svg').exists()
for pose in POSES:
    for dark in (False, True):
        for hc in (False, True):
            pixbuf = posture_pixbuf(DATA_ROOT, pose, dark, hc)
            assert (pixbuf.get_width(), pixbuf.get_height()) == (640, 480)
assert len(_CACHE) <= CACHE_LIMIT
assert posture_pixbuf(DATA_ROOT, '../bad') is None
assert posture_pixbuf(DATA_ROOT, 'unknown') is None
with tempfile.TemporaryDirectory() as directory:
    with patch('panasonic_posture.linux.ui.posture.DATA_ROOT', Path(directory)):
        with unittest.TestCase().assertLogs('panasonic_posture.linux.ui.posture', level='ERROR'):
            page.refresh_theme()
        assert page._pixbuf is None
page.close()
''')


if __name__ == '__main__':
    unittest.main()
