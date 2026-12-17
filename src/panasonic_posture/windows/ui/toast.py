"""One high-priority, ordinary Windows banner owned by the resident UI."""
from collections.abc import Callable
import logging
from pathlib import Path
from xml.etree import ElementTree as ET

from ..app.identity import APP_USER_MODEL_ID
from ..app.resources import asset_path

log = logging.getLogger(__name__)
ICON = 'icons/work.mmoe.panasonic.PostureManager.png'


def toast_xml(title: str, body: str) -> str:
    root = ET.parse(Path(__file__).with_name('posture.xml')).getroot()
    heading, detail = root.findall('./visual/binding/text')
    heading.text, detail.text = title, body
    root.find('./visual/binding/image').set('src', asset_path(ICON).resolve().as_uri())
    return ET.tostring(root, encoding='unicode')


def _bindings():
    # Avoid loading WinRT into the login shell until the first posture prompt.
    from winrt.windows.data.xml.dom import XmlDocument
    from winrt.windows.ui import notifications
    return notifications, XmlDocument


class HighToast:
    def __init__(self, clicked: Callable, failed: Callable):
        self._clicked = clicked
        self._failed = failed
        self._banner = self._shell = None
        self._subscriptions = []

    def show(self, title: str, body: str) -> bool:
        try:
            api, document_type = _bindings()
            document = document_type()
            document.load_xml(toast_xml(title, body))
            self._shell = api.ToastNotificationManager.create_toast_notifier(APP_USER_MODEL_ID)
            banner = self._banner = api.ToastNotification(document)
            banner.priority = api.ToastNotificationPriority.HIGH
            self._subscriptions.append((banner.remove_activated,
                                        banner.add_activated(self._on_click)))
            self._subscriptions.append((banner.remove_failed,
                                        banner.add_failed(self._on_failure)))
            self._shell.show(banner)
        except (ImportError, AttributeError, OSError, RuntimeError, ValueError, ET.ParseError):
            log.warning('Native posture notification unavailable', exc_info=True)
            self.close()
            return False
        return True

    def _on_click(self, sender, args):
        self._clicked(self)

    def _on_failure(self, sender, args):
        self._failed(self)

    def close(self) -> None:
        while self._subscriptions:
            remove, token = self._subscriptions.pop()
            try:
                remove(token)
            except (OSError, RuntimeError):
                log.debug('Cannot detach toast callback', exc_info=True)
        if self._banner is not None:
            try:
                self._shell.hide(self._banner)
            except (OSError, RuntimeError):
                log.debug('Cannot withdraw posture notification', exc_info=True)
            self._banner = self._shell = None
