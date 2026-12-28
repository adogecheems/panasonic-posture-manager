"""UI responsiveness tuning: idle refresh cadence and lazy page construction."""
import os
import time
import unittest
from unittest.mock import Mock, patch

from panasonic_posture.model import StateSnapshot
from panasonic_posture.windows.ipc.client import (
    HardwareUIClient,
    IDLE_REFRESH_SECONDS,
)

try:
    from PyQt6.QtWidgets import QApplication
except ModuleNotFoundError:
    QApplication = None


class Clock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class Connection:
    def __init__(self):
        self.state = StateSnapshot(instance='one', hardware=False,
                                   sensor_source='windows-winrt')
        self.calls = []
        self.closed = False

    def request(self, method, params):
        self.calls.append((method, params))
        return dict(instance=self.state.instance, accepted=True,
                    state=self.state.to_dict())

    def close(self):
        self.closed = True


class IdleRefreshTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.connection = Connection()
        self.states, self.unavailable = [], []
        self.client = HardwareUIClient(
            factory=lambda: self.connection, clock=self.clock,
        )
        self.client.start(
            lambda state: self.states.append(state),
            lambda: self.unavailable.append(True),
        )
        self.addCleanup(self.stop)

    def stop(self):
        self.client.stop()
        self.client._thread.join(timeout=5)

    def until(self, predicate):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            self.client.poll()
            if predicate():
                return
            time.sleep(.01)
        self.fail('hardware UI client did not reach expected state')

    def test_idle_refresh_aligns_with_the_service_cadence(self):
        self.until(lambda: bool(self.states))
        self.assertEqual([call[0] for call in self.connection.calls],
                         ['get_state'])
        self.clock.advance(IDLE_REFRESH_SECONDS - 0.01)
        self.client.poll()
        self.assertEqual(len(self.connection.calls), 1)
        self.clock.advance(0.02)
        self.client.poll()
        self.until(lambda: len(self.connection.calls) >= 2)
        self.assertEqual(self.connection.calls[-1][0], 'get_state')
        self.assertFalse(self.unavailable)


@unittest.skipIf(QApplication is None, 'PyQt6 is not installed')
class LazySettingsTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])

    def tearDown(self):
        self.app.processEvents()

    def test_settings_page_builds_on_first_use_and_receives_latest_state(self):
        from panasonic_posture.windows.ui.app import Window
        from panasonic_posture.windows.ui.unavailable import UnavailableClient

        client = UnavailableClient()
        window = Window(client=client, language='en', start_client=False)
        self.addCleanup(window.shutdown)
        try:
            self.assertIsNone(window._settings)
            self.assertEqual(window.stackedWidget.count(), 1)
            state = StateSnapshot(instance='one', hardware=False,
                                  sensor_source='windows-winrt').to_dict()
            window.update_state(state)
            self.assertIsNone(window._settings)
            settings = window.settings
            self.assertIs(window._settings, settings)
            self.assertEqual(window.stackedWidget.count(), 2)
            self.assertEqual(settings.model.state, state)
        finally:
            window.shutdown()


@unittest.skipIf(QApplication is None, 'PyQt6 is not installed')
class WakeWatchTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])

    def tearDown(self):
        self.app.processEvents()

    def test_missing_qt_notifier_leaves_native_event_unopened(self):
        from PyQt6 import QtCore
        from panasonic_posture.windows.ui.wake import WakeWatch

        wake, client = Mock(), Mock()
        with patch.object(QtCore, 'QWinEventNotifier', None, create=True):
            watch = WakeWatch(client, wake=wake)
        self.assertIsNone(watch._notifier)
        watch.close()
        wake.open.assert_not_called()
        client.refresh.assert_not_called()

    def test_native_event_initialization_failure_leaves_watch_inert(self):
        from panasonic_posture.windows.ui.wake import WakeWatch

        notifier, client = Mock(), Mock()
        with patch('panasonic_posture.windows.ui.wake.WakeEvent', side_effect=OSError):
            watch = WakeWatch(client, notifier_factory=notifier)
        self.assertIsNone(watch._notifier)
        watch.close()
        notifier.assert_not_called()
        client.refresh.assert_not_called()

    def test_notifier_failure_closes_open_event_once(self):
        from panasonic_posture.windows.ui.wake import WakeWatch

        wake = Mock(handle=7)
        watch = WakeWatch(Mock(), wake=wake, notifier_factory=Mock(side_effect=OSError))
        wake.open.assert_called_once_with()
        wake.close.assert_called_once_with()
        watch.close()
        wake.close.assert_called_once_with()

    def test_watch_refreshes_on_publication_and_closes(self):
        from panasonic_posture.windows.ui.wake import WakeWatch

        wake, notifier, client = Mock(handle=7), Mock(), Mock()
        watch = WakeWatch(client, wake=wake, notifier_factory=Mock(return_value=notifier))
        wake.open.assert_called_once_with()
        callback, = notifier.activated.connect.call_args.args
        callback()
        client.refresh.assert_called_once_with()
        watch.close()
        wake.close.assert_called_once_with()
        notifier.setEnabled.assert_called_once_with(False)
        notifier.deleteLater.assert_called_once_with()

    def test_unavailable_event_leaves_watch_inert(self):
        from panasonic_posture.windows.ui.wake import WakeWatch

        wake, notifier, client = Mock(), Mock(), Mock()
        wake.open.side_effect = OSError('event not found')
        watch = WakeWatch(client, wake=wake, notifier_factory=notifier)
        self.assertIsNone(watch._notifier)
        watch.close()
        wake.close.assert_called_once_with()
        notifier.assert_not_called()
        client.refresh.assert_not_called()

    def test_real_notifier_receives_publication(self):
        from PyQt6.QtCore import QEventLoop, QSocketNotifier, QTimer
        from panasonic_posture.windows.ipc.wake import WakeEvent
        from panasonic_posture.windows.ui.wake import WakeWatch

        loop = QEventLoop()
        client = Mock()
        client.refresh.side_effect = loop.quit
        if os.name == 'nt':
            name = f'PanasonicPostureManager.Wake.UiTest.{os.getpid()}'
            publisher = WakeEvent(name=name)
            publisher.create()
            self.addCleanup(publisher.close)
            watch = WakeWatch(client, wake=WakeEvent(name=name))
            self.addCleanup(watch.close)
            publisher.publish()
        else:
            # Exercise the real Qt event loop with a private pipe where
            # Windows event handles and QWinEventNotifier are unavailable.
            reader, writer = os.pipe()
            self.addCleanup(os.close, reader)
            self.addCleanup(os.close, writer)

            def make_notifier(handle, parent):
                return QSocketNotifier(int(handle), QSocketNotifier.Type.Read, parent)

            watch = WakeWatch(client, wake=Mock(handle=reader), notifier_factory=make_notifier)
            self.addCleanup(watch.close)
            os.write(writer, b'1')
        QTimer.singleShot(3000, loop.quit)
        loop.exec()
        client.refresh.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
