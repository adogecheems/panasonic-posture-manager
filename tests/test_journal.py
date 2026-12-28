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

    # -- happy path -------------------------------------------------------

    def test_missing_journal_is_none(self):
        self.assertIsNone(self.journal.load())

    def test_round_trip_is_atomic_and_private(self):
        data = document()
        self.journal.save(data)
        self.assertEqual(self.journal.load(), data)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        leftovers = [entry.name for entry in self.directory.iterdir() if entry.name != "display.json"]
        self.assertEqual(leftovers, [])
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), data)

    def test_save_overwrites_previous_document(self):
        self.journal.save(document())
        updated = document(original_transform=1)
        self.journal.save(updated)
        self.assertEqual(self.journal.load(), updated)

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

    def test_clear_removes_the_file(self):
        self.journal.save(document())
        self.journal.clear()
        self.assertIsNone(self.journal.load())
        self.assertFalse(self.path.exists())
        self.journal.clear()  # idempotent

    def test_read_failure_does_not_hide_existing_ownership(self):
        self.journal.save(document())
        with patch.object(Path, 'read_text', side_effect=PermissionError('fixture denied')):
            with self.assertRaises(OSError):
                self.journal.load()
        self.assertEqual(self.journal.load(), document())

    def test_failed_quarantine_is_not_reported_as_an_absent_journal(self):
        self.directory.mkdir(parents=True)
        self.path.write_bytes(b'{')
        with patch.object(Path, 'replace', side_effect=PermissionError('fixture denied')):
            with self.assertRaises(OSError):
                self.journal.load()
        self.assertEqual(self.path.read_bytes(), b'{')

    def test_failed_clear_keeps_ownership_retryable(self):
        self.journal.save(document())
        with patch.object(Path, 'unlink', side_effect=PermissionError('fixture denied')):
            with self.assertRaises(OSError):
                self.journal.clear()
        self.assertEqual(self.journal.load(), document())

    # -- corruption isolation --------------------------------------------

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

    def test_invalid_field_types_are_quarantined(self):
        for override in (
            {"spec": ["eDP-1"]},
            {"spec": ["eDP-1", "AUO", "panel", 1]},
            {"original_transform": "0"},
            {"original_lock": 0},
            {"written_lock": "true"},
            {"pending_lock": "false"},
            {"written_transform": 2.5},
            {"pending_transform": False},
            {"original_policy": 0},
            {"backend": "plasma", "spec": ["eDP-1", "extra"]},
            {"original_shell_mode": True},
            {"original_shell_mode": ""},
            {"original_shell_mode": None, "written_shell_mode": 1},
            {"original_shell_mode": 0, "written_shell_mode": False},
            {"original_shell_mode": 0, "pending_shell_mode": 1.5},
        ):
            with self.subTest(override=override), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "display.json"
                data = document(**override)
                if any(key.endswith("_shell_mode") for key in override):
                    data.update(backend="windows", spec=["panel-1"])
                path.write_text(json.dumps(data), encoding="utf-8")
                self.assertIsNone(Journal(path, clock=lambda: 1234).load())
                self.assertTrue((path.parent / "display.json.corrupt-1234").is_file())

    def test_corrupt_files_do_not_overwrite_each_other(self):
        self.directory.mkdir(parents=True)
        fixed_clock = lambda: 7
        journal = Journal(self.path, clock=fixed_clock)
        self.path.write_text("{", encoding="utf-8")
        self.assertIsNone(journal.load())
        self.path.write_text("{", encoding="utf-8")
        self.assertIsNone(journal.load())
        names = sorted(entry.name for entry in self.directory.iterdir())
        self.assertEqual(
            names,
            ["display.json.corrupt-7", "display.json.corrupt-7-1"],
        )

    # -- invalid writes ---------------------------------------------------

    def test_save_rejects_invalid_documents(self):
        for invalid in (None, [], {}, document(version=2), document(original_lock="yes")):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    self.journal.save(invalid)  # type: ignore[arg-type]
                self.assertFalse(self.path.exists())

    @unittest.skipIf(os.name == "nt", "Windows does not enforce POSIX mode bits")
    def test_read_error_does_not_quarantine(self):
        self.directory.mkdir(parents=True)
        self.path.write_text(json.dumps(document()), encoding="utf-8")
        os.chmod(self.path, 0o000)
        try:
            with self.assertRaises(PermissionError):
                self.journal.load()
        finally:
            os.chmod(self.path, 0o600)
        self.assertTrue(self.path.exists())


if __name__ == "__main__":
    unittest.main()
