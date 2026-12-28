"""Qt event delivery and cleanup when notifier setup fails."""
import os
import unittest
from unittest.mock import Mock

try:
    from PyQt6.QtWidgets import QApplication
except ModuleNotFoundError:
    QApplication = None


@unittest.skipIf(QApplication is None, 'PyQt6 is not installed')
class WindowLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])

    def tearDown(self):
        self.app.processEvents()

    def test_notifier_failure_closes_open_event_once(self):
        from panasonic_posture.windows.ui.wake import WakeWatch

        wake = Mock(handle=7)
        watch = WakeWatch(Mock(), wake=wake, notifier_factory=Mock(side_effect=OSError))
        wake.open.assert_called_once_with()
        wake.close.assert_called_once_with()
        watch.close()
        wake.close.assert_called_once_with()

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
