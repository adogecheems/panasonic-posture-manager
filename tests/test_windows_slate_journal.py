"""Registry posture records reject malformed or oversized state."""
from pathlib import Path
import tempfile
import unittest

from panasonic_posture.windows.hardware.slate_journal import MAX_JOURNAL_BYTES, SlateJournal


class SlateJournalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'slate.json'
        self.journal = SlateJournal(self.path)

    def test_boolean_version_is_quarantined(self):
        self.path.write_text('{"version":true,"original":false,"desired":true}', encoding='utf-8')
        self.assertIsNone(self.journal.load())
        self.assertFalse(self.path.exists())
        self.assertEqual(len(list(self.path.parent.glob('slate.json.corrupt-*'))), 1)

    def test_nested_corruption_can_be_inspected_read_only_then_isolated(self):
        corrupt = ('[' * 1500 + '0' + ']' * 1500).encode('utf-8')
        self.path.write_bytes(corrupt)
        self.assertIsNone(self.journal.load(quarantine=False))
        self.assertEqual(self.path.read_bytes(), corrupt)
        self.assertIsNone(self.journal.load())
        self.assertFalse(self.path.exists())

    def test_byte_limit_accepts_boundary_and_preserves_oversized_record_for_quarantine(self):
        self.journal.save(False, True)
        valid = self.path.read_bytes()
        boundary = valid + b' ' * (MAX_JOURNAL_BYTES - len(valid))
        self.path.write_bytes(boundary)
        self.assertIsNotNone(self.journal.load())
        self.path.write_bytes(boundary + b' ')
        self.assertIsNone(self.journal.load(quarantine=False))
        self.assertEqual(self.path.read_bytes(), boundary + b' ')
        self.assertIsNone(self.journal.load())
        quarantined = list(self.path.parent.glob('slate.json.corrupt-*'))
        self.assertEqual(len(quarantined), 1)
        self.assertEqual(quarantined[0].read_bytes(), boundary + b' ')
