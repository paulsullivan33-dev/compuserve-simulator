"""Unit tests for telnet_app._petscii_to_ascii (C64 input translation)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from telnet_app import _petscii_to_ascii


class PetsciiInputTests(unittest.TestCase):
    def test_shifted_return_maps_to_cr(self):
        # PETSCII SHIFT+RETURN (scroll/shift lock on) must still be Enter.
        self.assertEqual(_petscii_to_ascii(b"\x8d"), b"\r")
        self.assertEqual(_petscii_to_ascii(b"GO\x8d"), b"GO\r")

    def test_plain_cr_passes_through(self):
        self.assertEqual(_petscii_to_ascii(b"\r"), b"\r")

    def test_petscii_uppercase_maps_to_ascii(self):
        self.assertEqual(_petscii_to_ascii(b"\xc1\xd8"), b"AX")

    def test_c64_lowercase_maps_when_c64(self):
        self.assertEqual(_petscii_to_ascii(b"AB", is_c64=True), b"ab")
        self.assertEqual(_petscii_to_ascii(b"AB", is_c64=False), b"AB")

    def test_other_high_bytes_still_sanitized(self):
        self.assertEqual(_petscii_to_ascii(b"\x99"), b"?")


if __name__ == "__main__":
    unittest.main()
