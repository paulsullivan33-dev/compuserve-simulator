"""Adapter tests: Sector Run hosted in the simulator.

Drives cis_sectorrun.play with a fake app and scripted input, proving
the wiring (identity, output, state file, resume) without a terminal.
The engine's own rules are covered by test_sector_run.py.
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cis_sectorrun


class FakeApp:
    current_user_id = "70000,0001"
    current_handle = "BYTE RIDER"

    def __init__(self, base):
        self.BASE_DIR = Path(base)
        self.out = []

    def ansi_scroll(self, text, delay=0):
        self.out.append(text)


class SectorRunAdapterTests(unittest.TestCase):
    def setUp(self):
        cis_sectorrun._game = None

    def run_game(self, app, commands):
        remaining = iter(commands)
        with mock.patch.object(cis_sectorrun, "input",
                               lambda prompt="": next(remaining)):
            cis_sectorrun.play(app)
        return "\n".join(app.out)

    def test_trade_round_trip_and_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            out = self.run_game(FakeApp(directory),
                                ["buy ore all", "go 2", "sell ore all", "quit"])
            self.assertIn("SECTOR RUN", out)
            self.assertIn("Bought 20 ore", out)
            self.assertIn("Sold 20 ore", out)
            self.assertTrue((Path(directory) / "sector_run.json").exists())
            resumed = self.run_game(FakeApp(directory), ["status", "quit"])
            self.assertIn("380 credits", resumed)

    def test_disconnect_saves_and_exits_cleanly(self):
        with tempfile.TemporaryDirectory() as directory:
            app = FakeApp(directory)

            def disconnect(prompt=""):
                raise EOFError

            with mock.patch.object(cis_sectorrun, "input", disconnect):
                cis_sectorrun.play(app)  # must not raise
            self.assertIn("Ship saved", "\n".join(app.out))


if __name__ == "__main__":
    unittest.main()
