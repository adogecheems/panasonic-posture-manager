"""Exercise Windows notification content without posting to the desktop."""
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from panasonic_posture.windows.ui import toast
from panasonic_posture.windows.ui.toast import toast_xml


class ToastTests(unittest.TestCase):
    def test_plain_banner_keeps_original_artwork_and_literal_text(self):
        title = '帐篷 & <支架>'
        body = 'Tap to enable the current posture.'
        root = ET.fromstring(toast_xml(title, body))
        self.assertEqual(root.tag, 'toast')
        self.assertEqual(root.attrib, {})
        self.assertIsNone(root.find('actions'))
        binding = root.find('visual/binding')
        self.assertEqual(binding.get('template'), 'ToastGeneric')
        self.assertEqual([node.text for node in binding.findall('text')], [title, body])
        logo = binding.find('image')
        self.assertEqual(logo.get('placement'), 'appLogoOverride')
        self.assertTrue(logo.get('src').startswith('file:'))
        self.assertTrue(logo.get('src').endswith('/work.mmoe.panasonic.PostureManager.png'))

    def test_high_priority_and_event_lifetime(self):
        api, xml, clicked, failed = Mock(), Mock(), Mock(), Mock()
        shell = api.ToastNotificationManager.create_toast_notifier.return_value
        banner = api.ToastNotification.return_value
        with patch.object(toast, '_bindings', return_value=(api, xml)):
            notice = toast.HighToast(clicked, failed)
            self.assertTrue(notice.show('Tent', 'Tap'))
        api.ToastNotificationManager.create_toast_notifier.assert_called_once_with(
            'work.mmoe.panasonic.PostureManager')
        xml.return_value.load_xml.assert_called_once_with(toast_xml('Tent', 'Tap'))
        self.assertIs(banner.priority, api.ToastNotificationPriority.HIGH)
        shell.show.assert_called_once_with(banner)
        banner.add_activated.call_args.args[0](banner, None)
        clicked.assert_called_once_with(notice)
        banner.add_failed.call_args.args[0](banner, None)
        failed.assert_called_once_with(notice)
        notice.close()
        notice.close()
        shell.hide.assert_called_once_with(banner)
        banner.remove_activated.assert_called_once_with(banner.add_activated.return_value)
        banner.remove_failed.assert_called_once_with(banner.add_failed.return_value)

    def test_unavailable_or_failed_native_delivery_allows_tray_fallback(self):
        for missing in (True, False):
            with self.subTest(missing=missing):
                api, xml = Mock(), Mock()
                shell = api.ToastNotificationManager.create_toast_notifier.return_value
                shell.show.side_effect = OSError('unavailable')
                with patch.object(toast, '_bindings', return_value=(api, xml),
                                  side_effect=ImportError if missing else None):
                    notice = toast.HighToast(Mock(), Mock())
                    with self.assertLogs(toast.log, level='WARNING'):
                        self.assertFalse(notice.show('Stand', 'Tap'))
                if not missing:
                    api.ToastNotification.return_value.remove_activated.assert_called_once()

    @unittest.skipUnless(sys.platform == 'win32', 'WinRT projection requires Windows')
    def test_real_winrt_priority_and_event_registration_without_delivery(self):
        api, document = toast._bindings()
        manager = Mock()
        bindings = SimpleNamespace(ToastNotification=api.ToastNotification,
                                   ToastNotificationPriority=api.ToastNotificationPriority,
                                   ToastNotificationManager=manager)
        notice = toast.HighToast(Mock(), Mock())
        self.addCleanup(notice.close)
        with patch.object(toast, '_bindings', return_value=(bindings, document)):
            self.assertTrue(notice.show('Tent', 'Tap'))
        shell = manager.create_toast_notifier.return_value
        self.assertEqual(shell.show.call_args.args[0].priority, api.ToastNotificationPriority.HIGH)
