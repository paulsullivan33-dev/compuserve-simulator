"""Retry-safety tests for the weekly Commodore type-in generator.

The generator files a .BAS/.PRG pair in the library catalog and then
announces it in the forum, in separate steps. These tests run it
against a scratch data directory and prove that a rerun -- including
one after a crash between the catalog update and the forum post --
finishes the existing issue instead of filing a second copy.
"""

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import cis_storage

_SPEC = importlib.util.spec_from_file_location(
    "cbm_typein", Path(__file__).parent / "tools" / "cbm_typein.py")
cbm = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(cbm)


class TypeInGeneratorTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        (self.base / "downloads").mkdir()
        patchers = [
            patch.object(cbm, "BASE", self.base),
            patch.object(cbm, "DOWNLOADS", self.base / "downloads"),
            patch.object(cbm, "STATE_PATH", self.base / "cbm_typein_state.json"),
            patch.object(cbm, "LOG_PATH", self.base / "cbm_typein.log"),
            patch.object(cbm, "LOCK_PATH", self.base / "cbm_typein.lock"),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def _run_main(self):
        with patch.object(sys, "argv", ["cbm_typein.py", "--force-template"]):
            return cbm.main()

    def _catalog(self):
        data = cis_storage.load_json(self.base, "library_files.json", default={})
        return data.get(cbm.LIBRARY_SCREEN, [])

    def _posts(self):
        data = cis_storage.load_json(self.base, "forums.json", default={})
        return data.get(cbm.FORUM_SECTION, [])

    def _state(self):
        return json.loads((self.base / "cbm_typein_state.json").read_text(encoding="utf-8"))

    def test_rerun_on_the_same_day_files_nothing_twice(self):
        self.assertEqual(self._run_main(), 0)
        self.assertEqual(len(self._catalog()), 2)
        self.assertEqual(len(self._posts()), 1)
        self.assertEqual(self._run_main(), 0)
        self.assertEqual(len(self._catalog()), 2)
        self.assertEqual(len(self._posts()), 1)
        self.assertEqual(len(self._state()["history"]), 1)

    def test_crash_after_the_catalog_update_resumes_the_same_issue(self):
        original_update = cis_storage.update_json_atomic

        def crashing_update(base, filename, default, mutator):
            if filename == "forums.json":
                raise RuntimeError("simulated crash after the catalog update")
            return original_update(base, filename, default, mutator)

        with patch.object(cis_storage, "update_json_atomic", crashing_update):
            with self.assertRaises(RuntimeError):
                self._run_main()
        first_numbers = sorted(entry["number"] for entry in self._catalog())
        self.assertEqual(len(first_numbers), 2)
        self.assertEqual(self._posts(), [])
        self.assertIn("pending", self._state())

        self.assertEqual(self._run_main(), 0)
        self.assertEqual(sorted(entry["number"] for entry in self._catalog()), first_numbers)
        self.assertEqual(len(self._catalog()), 2)
        self.assertEqual(len(self._posts()), 1)
        state = self._state()
        self.assertEqual(len(state["history"]), 1)
        self.assertNotIn("pending", state)

    def test_interrupted_state_write_keeps_the_previous_checkpoint(self):
        self.assertEqual(self._run_main(), 0)
        before = (self.base / "cbm_typein_state.json").read_text(encoding="utf-8")
        with patch.object(cbm.os, "replace", side_effect=OSError("crash during replace")):
            with self.assertRaises(OSError):
                cbm.save_state({"history": [], "pending": {"title": "LOST"}})
        after = (self.base / "cbm_typein_state.json").read_text(encoding="utf-8")
        self.assertEqual(after, before)
        self.assertNotIn("pending", json.loads(after))

    def test_a_fresh_lock_makes_a_second_run_do_nothing(self):
        (self.base / "cbm_typein.lock").write_text("12345\n", encoding="utf-8")
        self.assertEqual(self._run_main(), 0)
        self.assertEqual(self._catalog(), [])
        self.assertEqual(self._posts(), [])
        (self.base / "cbm_typein.lock").unlink()
        self.assertEqual(self._run_main(), 0)
        self.assertEqual(len(self._catalog()), 2)


class TokenizerByteTests(unittest.TestCase):
    """Exact-byte regression tests for tokenize_line.

    Bare letters in code position are variable names and must be stored
    as literal bytes (A=0x41). The shifted PETSCII form (0xC1-0xDA) is a
    keyword-token range on the C64: 0xC1 is ATN, 0xC9 is RIGHT$. The
    round-trip check in validate_listing cannot catch that class of bug
    because detokenize_line maps the token range back to letters.
    """

    def test_let_variable_is_a_literal_byte(self):
        self.assertEqual(cbm.tokenize_line("LET A=1"),
                         bytes([0x88, 0x20, 0x41, 0xB2, 0x31]))

    def test_for_variable_is_a_literal_byte(self):
        self.assertEqual(cbm.tokenize_line("FOR I=1 TO 3"),
                         bytes([0x81, 0x20, 0x49, 0xB2, 0x31,
                                0x20, 0xA4, 0x20, 0x33]))

    def test_correct_bytes_list_back_as_the_source(self):
        self.assertEqual(
            cbm.detokenize_line(bytes([0x88, 0x20, 0x41, 0xB2, 0x31])),
            "LET A=1")

    def test_quoted_strings_keep_petscii_form(self):
        self.assertEqual(cbm.tokenize_line('PRINT "HI"'),
                         bytes([0x99, 0x20, 0x22, 0xC8, 0xC9, 0x22]))

    def test_rem_text_keeps_petscii_form(self):
        self.assertEqual(cbm.tokenize_line("REM AB"),
                         bytes([0x8F, 0x20, 0xC1, 0xC2]))


if __name__ == "__main__":
    unittest.main()
