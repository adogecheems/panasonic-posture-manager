"""Regression tests for the repository-wide i18n gate."""

import ast
from collections import Counter
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from tests import check_i18n


class I18nCheckTests(unittest.TestCase):
    def test_installer_launch_label_is_required_in_all_cultures(self):
        for culture in ('en-US', 'zh-CN', 'ja-JP'):
            with self.subTest(culture=culture), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                target = root / check_i18n.MSI_LOCALIZATION_DIR
                target.mkdir(parents=True)
                for source in (check_i18n.REPO_ROOT / check_i18n.MSI_LOCALIZATION_DIR).glob('Setup.*.wxl'):
                    tree = ET.parse(source)
                    if tree.getroot().get('Culture') == culture:
                        for element in list(tree.getroot()):
                            if element.get('Id') == 'LaunchFrontendText':
                                tree.getroot().remove(element)
                    tree.write(target / source.name, encoding='utf-8')
                errors = []
                with patch.object(check_i18n, 'REPO_ROOT', root):
                    check_i18n._check_installer_metadata(errors)
                self.assertTrue(any(
                    f'MSI localization {culture} misses strings' in error
                    and 'LaunchFrontendText' in error for error in errors
                ), errors)

    def test_linux_metadata_requires_japanese_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for relative in (check_i18n.DESKTOP_ENTRY, check_i18n.POLKIT_POLICY):
                source = (check_i18n.REPO_ROOT / relative).read_text(encoding='utf-8')
                target = root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(
                    '\n'.join(line for line in source.splitlines()
                              if not line.startswith('Name[ja]=')
                              and '<description xml:lang="ja">' not in line),
                    encoding='utf-8',
                )
            errors = []
            with patch.object(check_i18n, 'REPO_ROOT', root):
                check_i18n._check_desktop_metadata(errors)
                check_i18n._check_polkit_metadata(errors)
            self.assertEqual(len(errors), 2, errors)
            self.assertIn('Name[ja]', errors[0])
            self.assertIn('ja description', errors[1])

    def test_source_scan_uses_python_syntax_and_handles_adjacent_literals(self):
        tree = ast.parse(
            "\"\"\"_('not a source string')\"\"\"\n"
            "# _('not a comment')\n"
            "# ErrorCode.OLD: _('removed')\n"
            "messages = {ErrorCode.DISPLAY: _('First ' 'line.')}\n"
        )
        self.assertEqual(check_i18n.extracted_msgids(tree), ['First line.'])
        self.assertEqual(check_i18n._error_mapping(tree), {'DISPLAY': 'First line.'})

    def test_only_po_flags_mark_entries_as_fuzzy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'sample.po'
            path.write_text(
                '#. Includes fuzzy search\nmsgid "Search"\nmsgstr "搜索"\n'
                '#, python-format, fuzzy\nmsgid "Open"\nmsgstr ""\n'
                'msgid "Save"\nmsgstr "保存"\n',
                encoding='utf-8',
            )
            entries, errors = check_i18n.parse_po(path)
            self.assertEqual(errors, [])
            self.assertEqual([(e.msgid, e.fuzzy, e.msgstr) for e in entries],
                             [('Search', False, '搜索'), ('Open', True, ''), ('Save', False, '保存')])

    def test_catalog_reports_bad_literals_and_preserves_escaped_backslashes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'sample.po'
            path.write_text(
                'msgid "Path"\nmsgstr "C:\\\\notes"\n'
                'msgid "Bad"\nmsgstr "unclosed\n',
                encoding='utf-8',
            )
            entries, errors = check_i18n.parse_po(path)
            self.assertEqual(entries[0].msgstr, r'C:\notes')
            self.assertEqual(errors, [f'{path}:4: malformed msgstr line'])

    def test_placeholder_parity_checks_printf_and_braces(self):
        self.assertEqual(
            check_i18n.placeholders('Hello %(name)s {version}'),
            (Counter({'%(name)s': 1}), Counter({'version': 1})),
        )
        source = check_i18n.placeholders('Version {version} is available')
        translated = check_i18n.placeholders('可更新到新版本')
        self.assertNotEqual(source, translated)

    def test_repository_metadata_and_catalog_pass(self):
        self.assertEqual(check_i18n.run(), 0)

    def test_check_uses_its_own_checkout_from_other_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, str(check_i18n.REPO_ROOT / 'tests/check_i18n.py')],
                cwd=directory, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
