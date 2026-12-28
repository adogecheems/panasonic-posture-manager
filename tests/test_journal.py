"""Tests for the display ownership journal (tempfile based, stdlib only)."""

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from panasonic_posture.session.journal_store import JOURNAL_VERSION, Journal


def document(**overrides):
    data = {
        "version": JOURNAL_VERSION,
        "spec": ["eDP-1", "AUO", "panel", "1"],
        "original_transform": 0,
        "original_lock": False,
        "written_lock": True,
        "written_transform": 2,
    }
    data.update(overrides)
    return data


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="posture-journal-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name) / "state"
        self.path = self.directory / "display.json"
        self.journal = Journal(self.path, clock=lambda: 1234)

    def test_replacing_and_releasing_private_ownership(self):
        self.assertIsNone(self.journal.load())
        self.journal.save(document())
        latest = document(original_transform=1)
        self.journal.save(latest)
        self.assertEqual(Journal(self.path).load(), latest)
        self.assertEqual(list(self.directory.iterdir()), [self.path])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        self.journal.clear()
        self.journal.clear()
        self.assertFalse(self.path.exists())

    def test_backend_specific_fields_round_trip(self):
        for data in (
            document(backend="plasma", spec=["eDP-1"], original_policy="in-tablet-mode"),
            document(backend="windows", spec=["panel-1"], original_shell_mode=0,
                     written_shell_mode=1, pending_shell_mode=0),
        ):
            with self.subTest(backend=data["backend"]):
                journal = Journal(self.directory / (data["backend"] + ".json"))
                journal.save(data)
                self.assertEqual(journal.load(), data)

    def test_failed_read_or_clear_preserves_ownership_for_retry(self):
        for operation, method in (("read_text", "load"), ("unlink", "clear")):
            with self.subTest(operation=method):
                self.journal.save(document())
                with patch.object(Path, operation, side_effect=PermissionError), self.assertRaises(OSError):
                    getattr(self.journal, method)()
                self.assertEqual(self.journal.load(), document())

    def test_failed_quarantine_is_not_reported_as_an_absent_journal(self):
        self.directory.mkdir(parents=True)
        self.path.write_bytes(b'{')
        with patch.object(Path, 'replace', side_effect=PermissionError('fixture denied')):
            with self.assertRaises(OSError):
                self.journal.load()
        self.assertEqual(self.path.read_bytes(), b'{')

    def test_invalid_journal_is_quarantined_before_reuse(self):
        cases = {
            "encoding": b"\xff\xfe\x00",
            "syntax": b"not json at all",
            "depth": b"[" * 20000 + b"0" + b"]" * 20000,
            "non-object": b"[1, 2, 3]",
            "version": json.dumps(document(version=99)).encode(),
        }
        for name, corrupt in cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "display.json"
                path.write_bytes(corrupt)
                journal = Journal(path, clock=lambda: 1234)
                self.assertIsNone(journal.load())
                self.assertFalse(path.exists())
                self.assertIsNone(journal.load())
                journal.save(document())
                self.assertEqual(journal.load(), document())
                self.assertEqual((path.parent / "display.json.corrupt-1234").read_bytes(), corrupt)

    def test_invalid_ownership_cannot_be_saved_or_replayed(self):
        windows = dict(backend="windows", spec=["panel-1"])
        for invalid in (
            None, [], {}, document(version=2),
            document(spec=["eDP-1"]),
            document(spec=["eDP-1", "AUO", "panel", 1]),
            document(original_transform="0"),
            document(original_lock=0),
            document(written_lock="true"),
            document(pending_lock="false"),
            document(written_transform=2.5),
            document(pending_transform=False),
            document(original_policy=0),
            document(backend="plasma", spec=["eDP-1", "extra"]),
            document(**windows, original_shell_mode=True),
            document(**windows, original_shell_mode=""),
            document(**windows, written_shell_mode=1),
            document(**windows, original_shell_mode=0, written_shell_mode=False),
            document(**windows, original_shell_mode=0, pending_shell_mode=1.5),
        ):
            with self.subTest(document=invalid), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "display.json"
                journal = Journal(path)
                with self.assertRaises(ValueError):
                    journal.save(invalid)
                self.assertFalse(path.exists())
                path.write_text(json.dumps(invalid), encoding="utf-8")
                self.assertIsNone(journal.load())
                self.assertFalse(path.exists())
                self.assertEqual(json.loads(next(path.parent.glob("*.corrupt-*")).read_text()), invalid)

    def test_corrupt_files_do_not_overwrite_each_other(self):
        self.directory.mkdir()
        for content in (b"{", b"["):
            self.path.write_bytes(content)
            self.assertIsNone(self.journal.load())
        self.assertCountEqual([p.read_bytes() for p in self.directory.iterdir()], [b"{", b"["])
