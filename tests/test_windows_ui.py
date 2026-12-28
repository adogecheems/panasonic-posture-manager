"""Windows UI behavior with synthetic clients and optional isolated Qt widgets."""
import importlib.util
from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from panasonic_posture.windows.ui.unavailable import UnavailableClient, UnavailableError


class UnavailableClientTests(unittest.TestCase):
    def test_start_and_refresh_only_report_disconnection(self):
        client, unavailable = UnavailableClient(), []
        unexpected = lambda *args: self.fail('disconnected client published a connection or state')
        client.start(unexpected, lambda: unavailable.append(True), unexpected)
        client.refresh()
        client.stop()
        self.assertEqual(unavailable, [True, True])

    def test_all_operations_fail_without_synthesizing_success(self):
        client = UnavailableClient()
        for method, args in (
            ('set_mode', ('tent',)), ('set_preference', ('tent_enabled', False)),
            ('confirm_prompt', ('tent', 7)), ('calibrate', ()),
            ('reset_calibration', ()), ('retry', ('tent',)),
        ):
            with self.subTest(method=method):
                future = getattr(client, method)(*args)
                self.assertTrue(future.done())
                with self.assertRaises(UnavailableError):
                    future.result()


class CommandLineTests(unittest.TestCase):
    def test_cli_help_does_not_load_qt_or_gi(self):
        result = subprocess.run([sys.executable, '-S', '-m', 'panasonic_posture.windows.ui', '--help'],
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--background', result.stdout)
        for retired in ('--demo', '--backend', '--scenario', '--settings'):
            self.assertNotIn(retired, result.stdout)

    def test_retired_development_options_are_not_accepted(self):
        from panasonic_posture.windows.ui.__main__ import main

        for option in ('--demo', '--backend', '--scenario', '--settings',
                       '--native', '--native-backend', '--hardware-backend', '--simulate-backend'):
            error = io.StringIO()
            with self.subTest(option=option), redirect_stderr(error):
                with self.assertRaises(SystemExit) as caught:
                    main([option])
                self.assertEqual(caught.exception.code, 2)
                self.assertIn('unrecognized arguments', error.getvalue())

    def test_background_is_windows_only(self):
        from panasonic_posture.windows.ui.__main__ import main

        error = io.StringIO()
        with patch('sys.platform', 'linux'), redirect_stderr(error):
            with self.assertRaises(SystemExit) as caught:
                main(['--background'])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn('--background requires Windows', error.getvalue())


@unittest.skipUnless(importlib.util.find_spec('PyQt6') and importlib.util.find_spec('qfluentwidgets'),
                     'optional Fluent UI dependencies are not installed')
class FluentWidgetTests(unittest.TestCase):
    def test_appearance_survives_recreating_the_production_window(self):
        self.run_ui('''
from tempfile import TemporaryDirectory
from unittest.mock import patch
from qfluentwidgets import Theme, qconfig, setTheme
from panasonic_posture.windows.ui.launcher import _window_factory
with TemporaryDirectory() as directory, patch.dict(os.environ, LOCALAPPDATA=directory):
    create = _window_factory(language='en', client=window.client, startup=None)
    first = create()
    for index, theme in enumerate((Theme.AUTO, Theme.LIGHT, Theme.DARK)):
        first.settings.appearance.activated.emit(index)
        assert first.settings.appearance_store.load() == theme
    first.close()
    setTheme(Theme.LIGHT)
    second = create()
    assert qconfig.get(qconfig.themeMode) == Theme.DARK
    assert second.settings.appearance.currentIndex() == 2
    second.close()
''')

    def test_appearance_write_failure_keeps_the_previous_selection(self):
        self.run_ui('''
from tempfile import TemporaryDirectory
from unittest.mock import patch
from qfluentwidgets import Theme, qconfig
from panasonic_posture.windows.ui.launcher import _window_factory
with TemporaryDirectory() as directory, patch.dict(os.environ, LOCALAPPDATA=directory):
    other = _window_factory(language='en', client=window.client, startup=None)()
    settings = other.settings
    notices = []
    settings.notify = lambda *args: notices.append(args)
    with patch.object(settings.appearance_store, 'save', side_effect=PermissionError('denied')):
        settings.appearance.activated.emit(2)
    assert qconfig.get(qconfig.themeMode) == Theme.AUTO
    assert settings.appearance.currentIndex() == 0
    assert notices and notices[-1][0] is False
    other.close()
    QTest.qWait(10)
''')

    def test_invalid_appearance_is_preserved_and_cannot_be_overwritten(self):
        self.run_ui(r'''
from pathlib import Path
from tempfile import TemporaryDirectory
from qfluentwidgets import Theme
from panasonic_posture.windows.ui.appearance import AppearanceStore
with TemporaryDirectory() as directory:
    path = Path(directory) / 'appearance.ini'
    raw = b'[General]\nappearance=invalid\n'
    path.write_bytes(raw)
    store = AppearanceStore(path)
    for action in (store.load, lambda: store.save(Theme.DARK)):
        try:
            action()
        except ValueError:
            pass
        else:
            raise AssertionError('Invalid settings must be reported')
    assert path.read_bytes() == raw
''')

    def test_lazy_window_keeps_shortcut_activation_and_repairs_reconnect_tooltip(self):
        self.run_resident('''
class Activation:
    pending = False
    def poll(self):
        value, self.pending = self.pending, False
        return value
activation = Activation()
resident = ResidentTray(None, window_factory=lambda: window, client=client,
                        activation=activation, tray_factory=FakeTray, language='en')
resident.show_window()
assert resident.activation_timer.isActive()
window.close()
assert not window.isVisible()
activation.pending = True
QTest.qWait(350)
assert window.isVisible()
resident.update_state(client.state)
expected = resident.tray.tooltip
resident.unavailable()
assert resident.tray.tooltip != expected
resident.update_state(client.state)
assert resident.tray.tooltip == expected
resident.quit()
''')

    def test_quit_waits_for_session_recovery_and_keeps_ui_on_failure(self):
        self.run_resident('''
from concurrent.futures import Future
pending = []
def stop_control():
    future = Future()
    pending.append(future)
    return future
client.stop_control = stop_control
resident = ResidentTray(window, tray_factory=FakeTray)
window.hide()
client.scenario('prompt')
resident.quit()
assert not client._stopped and not resident.quitting
pending[-1].set_result(False)
QTest.qWait(150)
assert len(pending) == 2 and not client._stopped
import unittest
with unittest.TestCase().assertLogs('panasonic_posture.windows.ui.resident', level='ERROR'):
    pending[-1].set_exception(OSError('recovery failed'))
assert resident.quit_action.isEnabled() and not resident.quitting
assert resident.tray.messages[-1][:2] == (
    'Could not quit the app', 'The app is still running. Wait a moment and try quitting again.'
)
resident.tray.messageClicked.emit()
assert window.isVisible() and client.state['manual'] == 'auto'
resident.quit()
pending[-1].set_result(True)
assert client._stopped and resident.quitting
''')

    def test_home_shows_stable_error_reasons_and_action_failures(self):
        self.run_ui('''
from concurrent.futures import Future
from panasonic_posture.contracts import ErrorCode
from qfluentwidgets import InfoBar
from PyQt6.QtWidgets import QLabel
class StubBar:
    def __init__(self):
        self.titleLabel = QLabel()
        self.contentLabel = QLabel()
client = window.client
errors = []
InfoBar.error = lambda title, content, **kwargs: (
    errors.append((title, content)) or StubBar())
client.state['error_code'] = ErrorCode.DISPLAY_TRANSFORM
client.refresh()
assert window.home.detail.text() == (
    'Mode change failed. Could not rotate the screen. Try again.'
)
client.state['error_code'] = None
client.scenario('prompt')
def fail(*args):
    result = Future()
    result.set_exception(RuntimeError(ErrorCode.DISPLAY_LOCK))
    return result
client.confirm_prompt = fail
window.home.confirm()
assert window.home.detail.text() == (
    'Mode change failed. Could not change the rotation lock. Try again.'
)
assert errors[-1] == (
    'Action failed',
    'Could not change the rotation lock. Try again.',
)
''')

    def test_display_readiness_wait_is_bounded_and_does_not_offer_retry(self):
        self.run_ui('''
from unittest.mock import patch
from panasonic_posture.contracts import ErrorCode
client, home = window.client, window.home
with patch('panasonic_posture.windows.ui.pages.time.monotonic', return_value=100) as clock:
    client.scenario('disconnected')
    assert home.retry_button.isHidden()
    client.scenario('laptop')
    client.state.update(session_connected=False, error_code=ErrorCode.DISPLAY_UNAVAILABLE)
    client.refresh()
    assert home.retry_button.isHidden()
    assert home.detail.text() == 'Waiting for the desktop…'
    assert home.readiness_timer.isActive()
    clock.return_value = 104
    client.refresh()
    assert home.retry_button.isHidden()
    clock.return_value = 105
    home.readiness_timer.timeout.emit()
    assert not home.retry_button.isHidden()
    assert home.detail.text() == 'Mode change failed. Screen rotation is temporarily unavailable.'
    client.refresh()
    assert not home.retry_button.isHidden(), 'Repeated snapshots must not renew the wait'
    client.scenario('laptop')
    assert home.retry_button.isHidden()
    assert not home.readiness_timer.isActive()
    client.state.update(session_connected=False, error_code=ErrorCode.DISPLAY_LOCK)
    client.refresh()
    assert not home.retry_button.isHidden(), 'Other failures must remain visible immediately'
    client.state.update(session_connected=True, error_code=ErrorCode.DISPLAY_UNAVAILABLE)
    client.refresh()
    assert not home.retry_button.isHidden(), 'A ready session must report its display failure'
    client.state['session_connected'] = False
    client.refresh()
    assert home.retry_button.isHidden()
    client.scenario('disconnected')
    assert not home.readiness_timer.isActive()
    clock.return_value = 110
    home.readiness_timer.timeout.emit()
    assert home.retry_button.isHidden(), 'A stale timer must not revive disconnected actions'
''')

    def test_retry_button_reports_an_in_progress_request(self):
        self.run_ui('''
from concurrent.futures import Future
client = window.client
client.state['error_code'] = 'display-unavailable'
client.refresh()
pending = Future()
client.retry = lambda fallback_mode=None: pending
window.home.retry_button.click()
assert window.home.retry_button.text() == 'Retrying…'
assert not window.home.retry_button.isEnabled()
pending.set_result(None)
assert window.home.retry_button.text() == 'Retry'
''')

    def test_settings_failures_show_stable_error_reason(self):
        self.run_ui('''
from panasonic_posture.contracts import ErrorCode
from qfluentwidgets import InfoBar
from PyQt6.QtWidgets import QLabel
class StubBar:
    def __init__(self):
        self.titleLabel = QLabel()
        self.contentLabel = QLabel()
errors = []
InfoBar.error = lambda title, content, **kwargs: (
    errors.append((title, content)) or StubBar())
window.settings.action_failed(RuntimeError(ErrorCode.CONFIG_WRITE))
assert errors[-1] == (
    'Action failed',
    'Could not save the settings. Try again.',
)
window.settings.action_failed(RuntimeError('PRIVATE diagnostic detail'))
assert errors[-1] == (
    'Action failed',
    'An unexpected error occurred. Try again.',
)
assert all('PRIVATE' not in content for _, content in errors)
''')

    def test_update_check_retries_rate_limits_and_reports_failure(self):
        self.run_ui('''
from unittest.mock import Mock
from PyQt6.QtCore import QObject, QByteArray, QUrl, pyqtSignal
from panasonic_posture.windows.ui.update_check import UpdateChecker
from panasonic_posture.windows.ui.pages import APP_VERSION

class Reply(QObject):
    finished = pyqtSignal()

def response(status, location=b''):
    reply = Reply()
    reply.attribute = lambda key: status
    reply.rawHeader = lambda key: QByteArray(location if key == b'--location' else b'')
    reply.url = lambda: QUrl()
    return reply

blocked = response(403)
redirect = response(312, b'https://github.com/adogecheems/panasonic-posture-manager/releases/tag/v99.0.0')
denied, failed = response(403), response(403)
manager = Mock()
manager.get.side_effect = [blocked, redirect, denied, failed]
checker = UpdateChecker(APP_VERSION, manager=manager)
window.close()
window = Window(client=SyntheticClient(QTimer.singleShot), language='en', update_checker=checker)
window.show()
settings = window.settings
settings.update_button.click()
blocked.finished.emit()
redirect.finished.emit()
assert '99.0.0' in settings.version_card.contentLabel.text()
settings.update_button.click()
denied.finished.emit()
failed.finished.emit()
assert 'Unable to check for updates' in settings.version_card.contentLabel.text()
assert settings.update_button.isEnabled()
assert manager.get.call_count == 4
''')

    def run_resident(self, body):
        self.run_ui('''
from PyQt6.QtCore import QObject, QTimer, pyqtSignal
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QLabel, QSystemTrayIcon
from functools import partial
from panasonic_posture.windows.ui.resident import ResidentTray as NativeResident
ResidentTray = partial(NativeResident, toast_factory=None)
class FakeTray(QObject):
    available = True
    activated = pyqtSignal(object)
    messageClicked = pyqtSignal()
    def __init__(self, icon, parent):
        super().__init__(parent)
        self.icon = icon
        self.visible = False
        self.messages = []
    @classmethod
    def isSystemTrayAvailable(cls): return cls.available
    @staticmethod
    def supportsMessages(): return True
    def setContextMenu(self, menu): self.menu = menu
    def setToolTip(self, text): self.tooltip = text
    def show(self): self.visible = True
    def hide(self): self.visible = False
    def showMessage(self, *args): self.messages.append(args)
window.close()
client = SyntheticClient(QTimer.singleShot)
client.state.update(input_control_available=False,
                    available_modes=['auto', 'laptop', 'tent', 'stand'])
window = Window(client=client, language='en')
window.show()
''' + body)

    def test_resident_close_retains_backend_reopen_and_explicit_quit_stops_it(self):
        self.run_resident('''
from PyQt6 import sip
resident = ResidentTray(window, tray_factory=FakeTray)
assert resident.enabled and resident.tray.visible
assert not resident.tray.icon.pixmap(16, 16).isNull()
assert not app.quitOnLastWindowClosed()
window.close()
QTest.qWait(50)
assert not window.isVisible() and not sip.isdeleted(window)
assert not client._stopped
resident.open_action.trigger()
assert window.isVisible()
window.hide()
resident.tray.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)
QTest.qWait(250)
assert window.isVisible()
resident.quit_action.trigger()
QTest.qWait(50)
assert client._stopped
assert sip.isdeleted(window)
''')

    def test_no_tray_keeps_a_visible_exit_path_and_close_stops_backend(self):
        self.run_resident('''
from PyQt6.QtWidgets import QLabel
FakeTray.available = False
resident = ResidentTray(window, tray_factory=FakeTray)
assert not resident.enabled and window.isVisible()
assert any('Closing this window will quit the app' in label.text() for label in window.findChildren(QLabel))
window.close()
QTest.qWait(50)
assert client._stopped
resident.shutdown()
''')

    def test_external_application_quit_cleans_up_a_hidden_resident(self):
        self.run_resident('''
resident = ResidentTray(window, tray_factory=FakeTray)
window.close()
fallback = []
def emergency_quit():
    fallback.append(True)
    resident.quit()
QTimer.singleShot(100, app.quit)
QTimer.singleShot(1500, emergency_quit)
assert app.exec() == 0
assert not fallback, 'The close-to-tray filter must not prevent application shutdown'
assert client._stopped
''')

    def test_tray_notices_deduplicate_epochs_and_confirm_only_the_current_notice(self):
        self.run_resident('''
resident = ResidentTray(window, tray_factory=FakeTray)
window.hide()
client.scenario('prompt')
assert len(resident.tray.messages) == 1
assert resident.tray.messages[0][0] == 'Switch to tent mode?'
assert isinstance(resident.tray.messages[0][2], QIcon)
notice = resident.tray.messages[0][2].pixmap(256, 256).toImage()
original = window.windowIcon().pixmap(256, 256).toImage()
assert notice == original
assert notice.pixelColor(0, 0).alpha() == 0
epoch = client.state['pending_notification']
client.state['pending_notification'] = None
client.refresh()
client.state['pending_notification'] = epoch
client.refresh()
assert len(resident.tray.messages) == 1
client.state['session_connected'] = False
client.state['pending_notification'] = epoch + 1
client.refresh()
assert len(resident.tray.messages) == 1
resident.tray.messageClicked.emit()
assert window.isVisible()
assert client.state['manual'] == 'auto'
client.state['session_connected'] = True
client.refresh()
assert len(resident.tray.messages) == 2
assert client.state['pending_notification'] == epoch + 1
window.hide()
client.state['pending_notification'] = None
client.refresh()
assert resident.notice is not None
client.state['pending_notification'] = epoch + 1
client.refresh()
assert len(resident.tray.messages) == 2
resident.tray.messageClicked.emit()
QTest.qWait(450)
assert not window.isVisible()
assert client.state['manual'] == 'tent'
assert window.home.heading.text() == 'Tent'
resident.quit()
QTest.qWait(50)
''')

    def test_high_toasts_bind_clicks_and_fallback_to_the_exact_delivery(self):
        self.run_resident('''
banners = []
class Banner:
    def __init__(self, click, fail):
        self.click, self.fail = click, fail
        self.closed = 0
        banners.append(self)
    def show(self, title, body):
        self.text = title, body
        return True
    def close(self):
        self.closed += 1

resident = NativeResident(window, tray_factory=FakeTray, toast_factory=Banner)
window.hide()
client.scenario('prompt')
first, = banners
assert not resident.tray.messages
assert first.text == ('Switch to tent mode?', 'Tap to rotate the screen 180°.')
client.state['pending_notification'] += 1
client.refresh()
second = banners[-1]
assert first.closed and second is not first
first.fail(first)
first.click(first)
QTest.qWait(50)
assert window.isVisible() and not resident.tray.messages
assert client.state['manual'] == 'auto'
window.hide()
second.fail(second)
QTest.qWait(50)
assert second.closed and len(resident.tray.messages) == 1
assert resident.tray.messages[0][:2] == first.text
client.state['pending_notification'] += 1
client.refresh()
current = banners[-1]
current.click(current)
QTest.qWait(450)
assert client.state['manual'] == 'tent' and not window.isVisible()
assert current.closed == 1
resident.quit()
QTest.qWait(50)
''')

    def test_tray_clicks_only_confirm_an_idle_current_notice_once(self):
        self.run_resident('''
resident = ResidentTray(window, tray_factory=FakeTray)
window.hide()
client.scenario('prompt')
events = []
resident.show_window = lambda: events.append('show')
window.home.confirm = lambda: events.append('confirm')
resident.tray.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)
QTest.qWait(250)
assert events == ['show']
assert resident.notice is not None
assert client.state['manual'] == 'auto'
assert client.state['pending_notification'] is not None
window.home.actions.busy = 'retry'
resident.tray.messageClicked.emit()
assert events == ['show', 'show']
assert resident.notice is not None
window.home.actions.busy = None
resident._notice_click_until = 0
resident.tray.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)
resident.tray.messageClicked.emit()
assert events == ['show', 'show', 'confirm']
assert resident.notice is None
assert not window.isVisible()
QTest.qWait(800)
resident.tray.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)
QTest.qWait(250)
assert events == ['show', 'show', 'confirm', 'show']
resident.quit()
QTest.qWait(50)
''')

    def test_lazy_resident_confirms_a_notice_before_loading_the_window(self):
        self.run_resident('''
from concurrent.futures import Future
from unittest.mock import Mock, call
from windows_ui_fixture import result

client = SyntheticClient(QTimer.singleShot)
client.start = Mock(wraps=client.start)
client.poll = Mock()
first, latest = Future(), Future()
client.confirm_prompt = Mock(side_effect=[result(), first, latest])
made = []
def factory():
    made.append(Window(client=client, language='en', start_client=False))
    return made[-1]

resident = ResidentTray(None, window_factory=factory, client=client,
                       tray_factory=FakeTray, language='en')
assert resident.enabled and resident.tray.visible
client.start.assert_called_once()
assert made == []
client.state.update(pending_notification=7, pending_prompt='tent', pose='tent')
client.refresh()
assert len(resident.tray.messages) == 1
resident.open_notice()
client.confirm_prompt.assert_called_once_with('tent', 7)
assert resident.notice is None and made == []
client.state.update(pending_notification=8, pending_prompt='stand', pose='stand')
client.refresh()
assert resident.tray.messages[-1][:2] == (
    'Switch to stand mode?', 'Tap to keep the screen in landscape.'
)
resident.open_notice()
client.state.update(pending_notification=9, pending_prompt='tent', pose='tent')
client.refresh()
resident.open_notice()
assert client.confirm_prompt.call_args_list == [call('tent', 7), call('stand', 8), call('tent', 9)]
first.set_exception(RuntimeError('obsolete confirmation failed'))
assert resident.notice is None and len(resident.tray.messages) == 3
latest.set_exception(RuntimeError('confirmation failed'))
assert resident.notice == (client.state['instance'], 9, 'tent')
assert resident.tray.messages[-1][:2] == (
    'Could not confirm the mode change', 'Open the app and check the Current posture page.'
)
assert made == []
resident._notice_click_until = 0
resident.tray.messageClicked.emit()
assert client.confirm_prompt.call_count == 3
assert len(made) == 1 and resident.window._last_state == client.state
client.start.assert_called_once()
assert not resident.timer.isActive()
resident.quit()
QTest.qWait(50)
assert client._stopped
''')

    def test_startup_ui_reads_back_and_reverts_failures_without_requiring_backend(self):
        self.run_ui('''
from panasonic_posture.windows.app.startup import LoginStartup
class Registry:
    value = None
    fail = False
    initialized = False
    def read(self): return self.value
    def write(self, command):
        if self.fail: raise PermissionError('denied')
        self.value = command
    def delete(self):
        if self.fail: raise PermissionError('denied')
        self.value = None
    def read_initialized(self): return self.initialized
    def mark_initialized(self): self.initialized = True
registry = Registry()
startup = LoginStartup([sys.executable, 'fixed-entry.py'], registry=registry)
window.close()
window = Window(client=UnavailableClient(), language='en', startup=startup)
window.show()
assert window.settings.startup_switch.isEnabled()
window.settings.startup_switch.setChecked(True)
assert registry.value == startup.command
registry.fail = True
window.settings.startup_switch.setChecked(False)
assert window.settings.startup_switch.isChecked()
registry.value = 'different program'
window.settings.refresh_startup()
assert not window.settings.startup_switch.isEnabled()
assert 'another app or location' in window.settings.startup_card.contentLabel.text()
registry.value = None
window.settings.refresh_startup()
assert window.settings.startup_card.contentLabel.text() == 'Start in the system tray when you sign in.'
window.unavailable()
assert window.settings.startup_switch.isEnabled()
''')

    def test_startup_without_an_indicator_waits_for_a_physical_event(self):
        self.run_ui('''
client = window.client
client.state.update(hardware=None, hardware_status='absent', applied=None,
                    target={'mode': 'unavailable'}, session_connected=False)
client.refresh()
assert window.home.heading.text() == 'Posture unconfirmed'
assert window.home.illustration.isHidden()
assert 'fold it all the way back' in window.home.detail.text()
client.state.update(hardware_status='ok', session_connected=True)
client.scenario('hardware')
assert window.home.heading.text() == 'Tablet'
assert window.home.illustration.isVisible()
assert window.home.illustration.accessibleName() == 'Tablet'
assert window.home.detail.isHidden()
''')

    def test_native_hardware_client_updates_widgets_via_the_wire_contract(self):
        self.run_ui('''
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from panasonic_posture.model import SensorInfo
from panasonic_posture.service.settings_store import SettingsStore
from panasonic_posture.windows.ipc.client import HardwareUIClient
from panasonic_posture.windows.service.host import HardwareHost, ConsoleIdentity
from panasonic_posture.windows.service.ipc import HardwareConnection, PipePoll
from windows_fixture import Simulation
window.close()

def wait_for(condition):
    deadline = time.monotonic() + 8
    while not condition() and time.monotonic() < deadline:
        QTest.qWait(25)
    assert condition(), window.latest_state

with TemporaryDirectory() as directory:
    simulation = Simulation(
        SettingsStore(Path(directory) / 'settings.json'),
        'fluent-hardware-fixture',
    )
    # Synthetic ports supply native-shaped snapshots for this widget test.
    # No SYSTEM process, sensor, display or input device is used here.
    simulation.sensor.info = SensorInfo(ready=True, backend='windows-winrt')
    peer = ConsoleIdentity('S-1-5-21-1000', 100, 1, 42, 100000)
    host = HardwareHost(simulation.engine, authorize=lambda value: value == peer)
    closed = threading.Event()
    class Pipes:
        reply = None
        def connect(self, name):
            return 1
        def write(self, handle, request):
            # Building widgets must not age the simulated sensor or expire its lease.
            simulation.advance(simulation.now + 0.1)
            self.reply = host.dispatch(peer, request)
            self.reply['error'] = None
            return PipePoll.ready()
        def read(self, handle):
            reply, self.reply = self.reply, None
            return PipePoll.ready(reply) if reply is not None else PipePoll.idle()
        def close(self, handle):
            closed.set()
    client = HardwareUIClient(factory=lambda: HardwareConnection(pipes=Pipes()))
    window = Window(client=client, language='en')
    window.show()
    wait_for(lambda: window.latest_state is not None)
    settings = window.settings
    assert settings.model.state is not None
    assert 'tablet' not in settings.radios
    assert settings.radios['tent'].isEnabled()
    settings.radios['tent'].click()
    wait_for(lambda: (settings.model.state['applied'] or {}).get('mode') == 'tent')
    assert window.home.heading.text() == 'Tent'
    for field, value in (('tent_prompt', False), ('stand_prompt', True), ('tent_enabled', False)):
        assert settings.switches[field].isEnabled()
        settings.switches[field].setChecked(value)
        wait_for(lambda: settings.model.state[field] == value and field not in settings.model.active)
        assert getattr(SettingsStore(Path(directory) / 'settings.json').load(), field) == value
    assert not closed.is_set()
    window.close()
    assert closed.wait(3)
    simulation.close()
''')

    def run_ui(self, body):
        env = dict(os.environ, QT_QPA_PLATFORM='offscreen', QT_SCALE_FACTOR='1',
                   LANGUAGE='en', LANG='C.UTF-8')
        if sys.platform == 'win32':
            # The generic offscreen plugin does not discover Windows fonts.
            # Use the same installed fonts as the native Windows renderer.
            env.setdefault('QT_QPA_FONTDIR', str(Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'Fonts'))
        root = Path(__file__).resolve().parents[1]
        python_path = [str(root / 'src')]
        ui_dependencies = os.environ.get('PANASONIC_POSTURE_UI_DEPENDENCIES')
        if ui_dependencies:
            python_path.extend(
                path for path in ui_dependencies.split(os.pathsep) if path
            )
        env['PYTHONPATH'] = os.pathsep.join(python_path)
        prelude = f'''
import os, sys
for directory in os.environ.get('PANASONIC_POSTURE_DLL_DIRECTORIES', '').split(os.pathsep):
    if directory:
        os.add_dll_directory(directory)
sys.path[:0] = [{str(root / "src")!r}, {str(root / "tests")!r}]
class Block:
    def find_spec(self, name, path=None, target=None):
        if name == 'gi' or name.startswith('panasonic_posture.linux'):
            raise AssertionError(name)
sys.meta_path.insert(0, Block())
from PyQt6.QtWidgets import QApplication
from PyQt6.QtGui import QFontDatabase
from PyQt6.QtTest import QTest
from PyQt6.QtCore import QTimer
from panasonic_posture.windows.ui.app import Window
from panasonic_posture.windows.ui.unavailable import UnavailableClient
from windows_ui_fixture import SyntheticClient
app = QApplication([])
assert QFontDatabase.families(), 'GUI verification requires installed system fonts'
window = Window(client=SyntheticClient(QTimer.singleShot), language='en')
window.show()
QTest.qWait(100)
'''
        cleanup = '''
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6 import sip
if not sip.isdeleted(window):
    window.close()
QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
assert sip.isdeleted(window), 'Closed windows must be destroyed before interpreter shutdown'
'''
        result = subprocess.run([sys.executable, '-c', prelude + body + cleanup],
                                env=env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_mode_settings_and_calibration(self):
        self.run_ui('''
window.settings.radios['tent'].click()
QTest.qWait(450)
assert window.home.heading.text() == 'Tent'
window.settings.switches['tent_enabled'].setChecked(False)
assert window.settings.radios['tent'].isEnabled()
assert window.client.state['manual'] == 'tent'
assert window.home.auto_button.isVisibleTo(window.home)
window.settings.calibration.run('calibrate', window.client.calibrate)
assert window.settings.reset_button.isVisibleTo(window.settings)
window.home.auto_button.click()
assert window.client.state['manual'] == 'auto'
assert not window.home.auto_button.isVisible()
''')

    def test_scenarios_disconnect_and_restore(self):
        self.run_ui('''
window.client.scenario('hardware')
assert not any(button.isEnabled() for button in window.settings.radios.values())
assert window.home.heading.text() == 'Tablet'
window.client.scenario('prompt')
assert window.home.confirm_button.isVisibleTo(window.home)
window.home.confirm_button.click()
QTest.qWait(450)
assert window.home.heading.text() == 'Tent'
window.client.scenario('disconnected')
assert not window.settings.calibrate_button.isEnabled()
assert not window.home.auto_button.isVisible()
window.client.scenario('laptop')
assert window.settings.radios['laptop'].isEnabled()
''')

    def test_startup_does_not_flash_connecting_copy(self):
        self.run_ui('''
class DelayedClient:
    def start(self, on_state, on_unavailable, on_connected=None):
        self.on_state, self.on_unavailable = on_state, on_unavailable
        self._on_connected = on_connected
    def refresh(self):
        pass
    def stop(self):
        pass
window.close()
window = Window(client=DelayedClient(), language='en')
window.show()
QTest.qWait(50)
assert window.home.detail.text() == ''
assert not window.home.detail.isVisible()
window.unavailable()
assert 'not connected' in window.home.detail.text().lower()
assert window.home.detail.isVisible()
''')

    def test_hardware_backend_failure_has_actionable_message(self):
        self.run_ui('''
client = UnavailableClient()
client.startup_failure = 'backend-startup-failed'
hardware = Window(client=client, language='en')
assert hardware.home.detail.text() == (
    'Could not start posture control. Reopen the app and try again.'
)
hardware.close()
''')

    def test_default_start_uses_platform_safe_client(self):
        self.run_ui('''
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from panasonic_posture.contracts import TICK_SECONDS
from panasonic_posture.windows.ipc.client import HardwareUIClient
from panasonic_posture.windows.ui.unavailable import UnavailableClient
import os, time
with TemporaryDirectory() as directory, patch.dict(os.environ, LOCALAPPDATA=directory):
    normal = Window(language='en')
    normal.show()
    if sys.platform == 'win32':
        assert isinstance(normal.client, HardwareUIClient)
        assert normal.settings.model.state is None
        assert normal.backend_timer.interval() == max(1, round(TICK_SECONDS * 1000))
    else:
        assert isinstance(normal.client, UnavailableClient)
        assert normal.settings.model.state is None
    assert not normal.settings.radios['tent'].isEnabled()
    normal.close()
''')

    def test_keyboard_browsing_and_late_confirmation(self):
        self.run_ui('''
from PyQt6.QtCore import Qt
window.switchTo(window.settings)
radio = window.settings.radios['auto']
radio.setFocus()
QTest.keyClick(radio, Qt.Key.Key_Down)
assert window.client.state['manual'] == 'auto'
assert window.settings.radios['auto'].isChecked()
window.client.scenario('slow')
QTest.qWait(2100)
assert 'longer than usual' in window.home.detail.text()
window.client.scenario('disconnected')
assert not window.home.timer.isActive()
''')

    def test_localized_dark_and_minimum_layout(self):
        for language, laptop, calibrate, error in (
            ('zh_CN', '笔记本', '校准', '模式切换失败。无法旋转屏幕，请重试。'),
            ('ja', 'ノートパソコン', '補正', 'モードを切り替えられませんでした。画面を回転できませんでした。もう一度お試しください。'),
        ):
            with self.subTest(language=language):
                self.run_ui(f'''
from qfluentwidgets import setTheme, Theme
from panasonic_posture.windows.ui.app import configure_application
from panasonic_posture.contracts import ErrorCode
translated = Window(client=SyntheticClient(QTimer.singleShot), language={language!r})
translated.resize(500, 660)
translated.show()
assert translated.windowTitle() == configure_application({language!r})
setTheme(Theme.DARK)
QTest.qWait(100)
assert translated.home.heading.text() == {laptop!r}
translated.client.state['error_code'] = ErrorCode.DISPLAY_TRANSFORM
translated.client.refresh()
assert translated.home.detail.text() == {error!r}
assert translated.home.horizontalScrollBar().maximum() == 0
translated.client.state['error_code'] = None
translated.client.refresh()
translated.switchTo(translated.settings)
QTest.qWait(100)
assert translated.settings.calibrate_button.text() == {calibrate!r}
assert translated.settings.horizontalScrollBar().maximum() == 0
assert translated.grab().width() == 500
translated.resize(420, 560)
QTest.qWait(150)
assert translated.settings.horizontalScrollBar().maximum() == 0
for card, controls in translated.settings.cards:
    if not card.contentLabel.isHidden():
        assert card.contentLabel.height() >= card.contentLabel.heightForWidth(card.contentLabel.width())
    for control in controls:
        if control.isVisibleTo(card):
            assert card.rect().contains(control.mapTo(card, control.rect().bottomRight()))
translated.close()
''')

    def test_touch_drag_scrolls_without_changing_mode(self):
        self.run_ui('''
from PyQt6.QtWidgets import QScroller
from PyQt6.QtCore import QPointF, Qt
window.switchTo(window.settings)
QTest.qWait(100)
scroller = QScroller.scroller(window.settings.viewport())
assert QScroller.grabbedGesture(window.settings.viewport()) != 0
scroller.handleInput(QScroller.Input.InputPress, QPointF(200, 300), 0)
scroller.handleInput(QScroller.Input.InputMove, QPointF(200, 280), 40)
scroller.handleInput(QScroller.Input.InputMove, QPointF(200, 100), 140)
scroller.handleInput(QScroller.Input.InputRelease, QPointF(200, 100), 160)
QTest.qWait(200)
assert window.settings.verticalScrollBar().value() > 0
assert window.client.state['manual'] == 'auto'
assert window.client.state['tent_enabled'] is True
scroller.stop()
window.settings.verticalScrollBar().setValue(0)
QTest.mouseClick(window.settings.switches['tent_enabled'].indicator, Qt.MouseButton.LeftButton)
assert window.client.state['tent_enabled'] is False
''')

    def test_rapid_navigation_keeps_last_page_interactive(self):
        self.run_ui('''
window.navigation.items['settings'].click()
QTest.qWait(25)
window.navigation.items['posture'].click()
window.navigation.items['settings'].click()
assert window.stackedWidget.currentWidget() is window.settings
window.settings.radios['stand'].click()
QTest.qWait(450)
assert window.navigation.currentRouteKey() == 'settings'
assert window.home.heading.text() == 'Stand'
''')
