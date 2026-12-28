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
from panasonic_posture.linux.ui.service import PostureService
from panasonic_posture.linux.ui.common import _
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
        self.stopped = False

    def call(self, method, parameters=None):
        future = Future()
        self.calls.append((method, parameters.unpack() if parameters else None, future))
        return future

    def retry(self, mode):
        return self.call('Retry')

    def refresh(self):
        pass

    def start(self, on_state, on_unavailable):
        self.on_state, self.on_unavailable = on_state, on_unavailable

    def stop(self):
        self.stopped = True


class ProtocolTests(unittest.TestCase):
    def test_error_mapping_shared_and_details_hidden(self):
        self.assertEqual(set(ERROR_MESSAGES), set(ALL_ERROR_CODES))
        for code in ALL_ERROR_CODES:
            message = describe_error(Exception(f'GDBus.Error:work.mmoe.panasonic.Posture.Error: {code}: PRIVATE'))
            self.assertEqual(message, error_text(code))
            self.assertNotIn('PRIVATE', message)
        self.assertEqual(describe_error(ServiceUnavailable()), _('Background service unavailable'))
        self.assertEqual(describe_error(Exception('AccessDenied: PRIVATE')), error_text('access-denied'))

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
        service = PostureService()
        self.addCleanup(service.stop)
        old, new = Mock(), Mock()
        states = []
        service._on_state = states.append
        service._proxy = old
        service.refresh()
        action = service.call('SetMode')
        service._drop_proxy()
        service._proxy = new

        reply = GLib.Variant('(s)', (json.dumps(state()),))
        old.call_finish.return_value = reply
        for call in old.call.call_args_list:
            call.args[-1](old, None)
        service._signal(old, '', 'StateChanged', reply)
        self.assertIsInstance(action.exception(), ServiceUnavailable)
        self.assertEqual(states, [])

        new.call_finish.return_value = reply
        service.refresh()
        new.call.call_args.args[-1](new, None)
        self.assertEqual(len(states), 1)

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
        with self.assertLogs('panasonic_posture.linux.ui.service', level='ERROR'):
            service._signal(proxy, ':1.1', 'StateChanged', GLib.Variant('(s)', ('[]',)))
        service._signal(proxy, ':1.1', 'StateChanged',
                        GLib.Variant('(s)', (json.dumps(applied),)))
        proxy.call_finish.return_value = GLib.Variant('(s)', (json.dumps(pending),))
        finish(proxy, None)

        self.assertEqual([snapshot['applied'] for snapshot in states], [applied['applied']])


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
import time
from test_linux_ui_contract import FakeService, state
from panasonic_posture.linux.ui import app
from panasonic_posture.linux.ui.posture import PosturePage
from panasonic_posture.linux.ui.settings import SettingsPage
from gi.repository import Adw, Gtk, Gdk, GLib
def wait_until(predicate):
    deadline = time.monotonic() + 5
    context = GLib.MainContext.default()
    while not predicate():
        assert time.monotonic() < deadline, 'async operation timed out'
        if not context.iteration(False):
            time.sleep(0.01)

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

    def test_real_second_launch_ignores_the_retired_settings_option(self):
        self.run_ui('''
import subprocess, sys
application = app.Application(service_factory=lambda: service)
assert application.register(None)
application.ensure_ui()
service.on_state(s)
assert application.settings_page.radios['auto'].get_active()
service.on_unavailable()
assert not application.settings_page.radios['auto'].get_sensitive()
remote = subprocess.Popen([sys.executable, '-m', 'panasonic_posture.linux.app.cli', '--settings'],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
try:
    wait_until(lambda: remote.poll() is not None)
finally:
    if remote.poll() is None:
        remote.terminate()
    output, errors = remote.communicate(timeout=5)
assert remote.returncode == 0, errors
assert application.stack.get_visible_child_name() == 'posture'
application._shutdown(application)
assert service.stopped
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

    def test_calibration_dialog_and_reset_failure(self):
        self.run_ui('''
settings.calibrate_button.emit('clicked')
dialog, = (w for w in Gtk.Window.get_toplevels() if isinstance(w, Adw.MessageDialog))
dialog.response('calibrate')
assert service.calls[-1][0] == 'CalibrateSensor'
assert not settings.calibrate_button.get_sensitive()
service.calls[-1][2].set_result(None)
assert toasts[-1] == 'Sensor calibrated.'
settings.update(state(sensor_calibrated=True))
assert settings.reset_button.get_visible()
settings.reset_button.emit('clicked')
service.calls[-1][2].set_exception(Exception('calibration-not-ready: PRIVATE'))
assert 'PRIVATE' not in toasts[-1]
assert 'Could not reset calibration' in toasts[-1]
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
wait_until(lambda: len(states) == 1)
result = client.set_preference('tent_enabled', False)
wait_until(result.done)
assert result.exception() is None
assert methods[-1] == ('SetTentEnabled', (False,))
import json
s = state(generation=2)
bus.emit_signal(None, PATH, IFACE, 'StateChanged', GLib.Variant('(s)', (json.dumps(s),)))
wait_until(lambda: len(states) == 2 and states[-1]['generation'] == 2)
wait_until(lambda: 'longer than usual' in page.detail.get_label())
# The service commits the display during the same generation. Simulate a lost
# final signal and require the live client to read back the applied snapshot.
s = dict(s, applied=s['target'])
wait_until(lambda: len(states) == 3 and states[-1]['applied'] == s['target'])
assert not page.detail.get_visible()
reads = methods.count(('GetState', ()))
wait_until(lambda: methods.count(('GetState', ())) > reads)
assert len(states) == 3
bus.call_sync('org.freedesktop.DBus','/org/freedesktop/DBus','org.freedesktop.DBus',
              'ReleaseName', GLib.Variant('(s)', (NAME,)), None, flags, 1000, None)
wait_until(lambda: bool(unavailable))
bus.call_sync('org.freedesktop.DBus','/org/freedesktop/DBus','org.freedesktop.DBus',
              'RequestName', GLib.Variant('(su)', (NAME, 0)), None, flags, 1000, None)
wait_until(lambda: len(states) == 4)
client.stop()
bus.unregister_object(registration)
page.close()
''')

    def test_posture_illustrations_and_missing_assets(self):
        self.run_ui('''
from panasonic_posture.linux.ui.illustration import POSES, posture_pixbuf
from panasonic_posture.linux.ui.common import DATA_ROOT
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
for pose in POSES:
    assert posture_pixbuf(DATA_ROOT, pose) is not None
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
