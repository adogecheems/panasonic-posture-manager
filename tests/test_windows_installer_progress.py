from pathlib import Path
import unittest
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]


class InstallerProgressLayoutTests(unittest.TestCase):
    def test_status_text_has_room_above_the_progress_bar(self):
        for culture in ('en-US', 'zh-CN', 'ja-JP'):
            with self.subTest(culture=culture):
                root = ET.parse(ROOT / 'packaging/windows/msi' / f'Setup.{culture}.wxl')
                controls = {e.get('Control'): e for e in root.findall("{*}UI[@Dialog='ProgressDlg']")}
                bar_top = int(controls['ProgressBar'].get('Y'))
                for name in ('StatusLabel', 'ActionText'):
                    label = controls[name]
                    height = int(label.get('Height'))
                    self.assertGreaterEqual(height, 15, 'Leave space for the CJK text')
                    self.assertLessEqual(int(label.get('Y')) + height, bar_top)
