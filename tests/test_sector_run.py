import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from sector_run import DAILY_TURNS, GOODS, SECTOR_COUNT, Game, exits, quote, specialty


class SectorRunTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.json"
        self.day = "2026-11-28"
        self.game = Game(self.path, today=lambda: self.day)
        self.session = self.game.new_player("aster", "Aster")
        self.session.get_output_lines()

    def command(self, line):
        self.session.handle_input(line)
        return "\n".join(self.session.get_output_lines())

    def player(self, player_id="aster"):
        return json.loads(self.path.read_text())["players"][player_id]

    def test_trading_math_and_profit(self):
        self.assertIn("Bought 10 ore for 90 credits", self.command("BUY ore 10"))
        self.assertEqual((self.player()["credits"], self.player()["cargo"]["ore"]), (110, 10))
        self.command("go 02")
        self.assertIn("Sold 10 ore for 180 credits", self.command("sell ore all"))
        self.assertEqual((self.player()["credits"], self.player()["cargo"]["ore"]), (290, 0))
        self.assertEqual(self.player()["turns"], DAILY_TURNS - 3)

    def test_buy_all_respects_credits_and_shared_hold(self):
        self.command("buy tech all")
        self.assertEqual(self.player()["cargo"]["tech"], 5)
        self.assertEqual(self.player()["credits"], 30)
        self.command("buy ore all")
        self.assertEqual(self.player()["cargo"]["ore"], 3)
        self.assertEqual(self.player()["credits"], 3)
        self.game.new_player("full")
        self.session = self.game.new_player("full")
        self.command("buy ore 19")
        self.assertIn("buy at most 1", self.command("buy food 2"))
        self.command("buy food all")
        self.assertEqual(sum(self.player("full")["cargo"].values()), 20)

    def test_invalid_actions_and_info_are_free(self):
        for line in ("buy ore 0", "buy ore -1", "buy ore 21", "buy tech 6",
                     "buy fuel 1", "sell ore all", "go 4", "gibberish", " ",
                     "buy ore " + "1" * 5000, "status", "help", "scores", "map", "port"):
            with self.subTest(line=line[:40]):
                before = self.player()
                self.command(line)
                self.assertEqual(self.player(), before)

    def test_turn_limit_persists_and_rolls_over_on_live_session(self):
        self.command("buy ore 1")
        for _ in range(7):
            self.command("go 2")
            self.command("go 1")
        self.assertIn("No turns left", self.command("go 2"))
        self.session = Game(self.path, today=lambda: self.day).new_player("aster")
        before = self.player()
        self.assertIn("No turns left", self.command("go 1"))
        self.assertIn("No turns left", self.command("sell ore 1"))
        self.assertIn("No turns left", self.command("buy ore 1"))
        self.assertEqual(self.player(), before)
        self.assertIn("0 turns left", self.command("status"))
        self.day = "2026-11-29"
        self.assertIn("turns refilled", self.command("sell ore 1"))
        self.assertEqual(self.player()["turns"], DAILY_TURNS - 1)
        self.assertEqual(self.player()["credits"], 209)
        self.assertEqual(self.game.leaderboard("2026-11-28")[0]["score"], 203)
        self.assertEqual(self.game.leaderboard()[0]["score"], 209)

    def test_leaderboard_order_and_day_isolation(self):
        self.game.new_player("zebra", "Zebra")
        self.game.new_player("beta", "Beta")
        self.assertEqual([row["name"] for row in self.game.leaderboard()],
                         ["Aster", "Beta", "Zebra"])
        self.command("buy tech 1")
        self.assertEqual([row["name"] for row in self.game.leaderboard()],
                         ["Beta", "Zebra", "Aster"])
        self.assertEqual(self.player("zebra")["credits"], 200)
        self.day = "2026-11-29"
        self.assertEqual(self.game.leaderboard(), [])
        self.game.new_player("beta")
        self.assertEqual(self.game.leaderboard()[0]["name"], "Beta")
        self.assertEqual(len(self.game.leaderboard("2026-11-28")), 3)

    def test_two_sessions_for_same_player_do_not_overwrite_each_other(self):
        second = Game(self.path, today=lambda: self.day).new_player("aster")
        self.command("buy ore 1")
        second.handle_input("buy ore 2")
        self.assertEqual(self.player()["cargo"]["ore"], 3)
        self.assertEqual(self.player()["turns"], DAILY_TURNS - 2)

    def test_no_port_and_quit(self):
        for sector in range(2, 6):
            self.command(f"go {sector}")
        self.assertIn("No port", self.command("port"))
        self.assertIn("No port", self.command("buy ore 1"))
        self.command("quit")
        self.assertTrue(self.session.closed)
        self.assertEqual(self.command("go 4"), "")
        self.assertEqual(self.player()["sector"], 5)

    def test_map_links_and_price_spreads(self):
        for sector in range(1, SECTOR_COUNT + 1):
            self.assertEqual(len(exits(sector)), 3)
            for destination in exits(sector):
                self.assertIn(sector, exits(destination))
            for good in GOODS:
                self.assertGreater(quote(sector, good, True), quote(sector, good, False))
            bargain = specialty(sector)
            if bargain:
                self.assertLess(quote(sector, bargain, True), GOODS[bargain])


if __name__ == "__main__":
    unittest.main()
