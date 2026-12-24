"""Qt wake watch that refreshes the hardware client on service publication.

The service publishes a signal-only named event whenever its published state
signature changes.  This watcher wakes the owner loop, which then issues one
authenticated ``get_state`` through the existing pipe client; no state is
ever read from the event itself.
"""
import logging

from PyQt6 import QtCore, sip

from panasonic_posture.windows.ipc.wake import WakeEvent

log = logging.getLogger(__name__)


class WakeWatch(QtCore.QObject):
    """Refresh the hardware client when the service publishes a change.

    When Qt lacks the native notifier or the event cannot be opened, the
    watcher stays inert and the client's polling refresh remains active.
    """

    def __init__(self, client, *, wake: WakeEvent | None = None,
                 notifier_factory=None, parent: QtCore.QObject | None = None):
        super().__init__(parent)
        self.client = client
        self._event = None
        self._notifier = None
        if notifier_factory is None:
            notifier_factory = getattr(QtCore, 'QWinEventNotifier', None)
            if notifier_factory is None:
                return
        try:
            self._event = wake or WakeEvent()
            self._event.open()
            self._notifier = notifier_factory(
                sip.voidptr(int(self._event.handle)), self
            )
        except OSError:
            self.close()
            log.debug(
                'hardware wake event is unavailable; polling refresh remains active'
            )
            return
        self._notifier.activated.connect(self._refresh)

    def _refresh(self):
        try:
            self.client.refresh()
        except (OSError, ValueError, RuntimeError):
            # A stopped or superseded client simply has nothing to refresh.
            log.debug('wake refresh rejected', exc_info=True)

    def close(self):
        if self._notifier is not None:
            self._notifier.setEnabled(False)
            self._notifier.deleteLater()
            self._notifier = None
        if self._event is not None:
            self._event.close()
            self._event = None


__all__ = ['WakeWatch']
