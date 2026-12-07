"""Sector Run: a line-in, lines-out BBS trading game."""

import argparse
import json
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

if os.name == "nt":
    import msvcrt  # pylint: disable=import-error  # Windows-only module; the os.name guard above keeps it off other platforms, pylint resolves it statically regardless
else:
    import fcntl


GOODS = {"ore": 12, "food": 18, "tech": 26}
SECTOR_COUNT = 30
DAILY_TURNS = 16
HOLD_SIZE = 20
STARTING_CREDITS = 200
HELP = (
    "STATUS   Ship, credits, cargo, turns and exits",
    "PORT     Local prices and what nearby ports sell cheap",
    "MAP      Sector directory (cheap goods by sector)",
    "GO 2     Jump to an adjacent sector",
    "BUY ore 10 / SELL ore all   Trade a quantity or use ALL",
    "SCORES   Today's rankings   |   HELP   |   QUIT",
    "Each jump or trade costs 1 turn. Turns refill at midnight UTC.",
)


def exits(sector):
    return sorted({(sector - 2) % SECTOR_COUNT + 1,
                   sector % SECTOR_COUNT + 1,
                   (sector + 14) % SECTOR_COUNT + 1})


def specialty(sector):
    if sector % 5 == 0:
        return None
    return tuple(GOODS)[(sector - 1) % len(GOODS)]


def quote(sector, good, buying):
    base = GOODS[good]
    variation = sector % 3
    if good == specialty(sector):
        return base - 4 + variation if buying else base - 6 + variation
    return base + 7 + variation if buying else base + 4 + variation


class Game:
    """Shared game store. Use one Session per connected player."""

    def __init__(self, state_path=None, *, today=None):
        self.path = Path(state_path or Path(__file__).with_name("sector_run.json")).resolve()
        self.today = today or (lambda: datetime.now(timezone.utc).date().isoformat())

    @contextmanager
    def _state(self):
        # Lock a stable sibling, not the JSON file replaced on save.
        with self.path.with_suffix(self.path.suffix + ".lock").open("a+b") as lock:
            lock.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                with self.path.open(encoding="utf-8") as source:
                    state = json.load(source)
            except FileNotFoundError:
                state = {"players": {}, "scores": {}}
            yield state

    def _save(self, state):
        target = NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                    delete=False)
        temp = Path(target.name)
        try:
            with target:
                json.dump(state, target, indent=2, ensure_ascii=False)
                target.write("\n")
                target.flush()
                os.fsync(target.fileno())
            temp.replace(self.path)
        finally:
            temp.unlink(missing_ok=True)

    def new_player(self, player_id, name=None):
        """Open a new or returning player by stable host account ID."""
        if not isinstance(player_id, str) or not player_id.strip():
            raise ValueError("player_id must be a nonempty string")
        label = name if name is not None else player_id
        label = "".join(char for char in label if char.isprintable()).strip()[:40]
        with self._state() as state:
            changed = player_id not in state["players"]
            if changed:
                state["players"][player_id] = {
                    "name": label or "Pilot", "sector": 1, "credits": STARTING_CREDITS,
                    "cargo": dict.fromkeys(GOODS, 0), "turns": DAILY_TURNS, "day": "",
                }
            player = state["players"][player_id]
            day = self.today()
            changed = self._start_day(state, player_id, day) or changed
            if changed:
                self._save(state)
            return Session(self, player_id, [
                "SECTOR RUN  |  Buy where it's cheap. Sell where it isn't.",
                *Session.status(player),
                "Try PORT for prices or HELP for commands.",
            ])

    @staticmethod
    def _start_day(state, player_id, day):
        player = state["players"][player_id]
        if player["day"] == day:
            return False
        player["day"] = day
        player["turns"] = DAILY_TURNS
        Game._record_score(state, player_id, day)
        return True

    @staticmethod
    def _record_score(state, player_id, day):
        player = state["players"][player_id]
        score = player["credits"] + sum(GOODS[good] * qty
                                        for good, qty in player["cargo"].items())
        state["scores"].setdefault(day, {})[player_id] = {
            "player_id": player_id, "name": player["name"], "score": score,
        }

    @staticmethod
    def _rank(rows):
        ordered = sorted(rows.values(),
                         key=lambda row: (-row["score"], row["name"].casefold(), row["player_id"]))
        return [dict(row, rank=rank) for rank, row in enumerate(ordered, 1)]

    def leaderboard(self, day=None):
        """Return ranked dictionaries for a UTC YYYY-MM-DD date (default today)."""
        with self._state() as state:
            return self._rank(state["scores"].get(day or self.today(), {}))


class Session:
    def __init__(self, game, player_id, lines):
        self.game = game
        self.player_id = player_id
        self.closed = False
        self._lines = lines

    def get_output_lines(self):
        """Drain pending output as a list of plain text lines."""
        lines, self._lines = self._lines, []
        return lines

    @staticmethod
    def status(player):
        cargo = ", ".join(f"{good} {qty}" for good, qty in player["cargo"].items() if qty)
        sector = player["sector"]
        return [
            f"Sector {sector:02d} | {player['credits']} credits | {player['turns']} turns left",
            f"Hold {sum(player['cargo'].values())}/{HOLD_SIZE}: {cargo or 'empty'}",
            "Exits: " + ", ".join(str(destination) for destination in exits(sector)),
        ]

    def handle_input(self, line):
        """Process one input line; look for output with get_output_lines()."""
        if self.closed:
            return
        parts = line.lower().split()
        if not parts:
            return
        command, *args = parts
        with self.game._state() as state:
            player = state["players"][self.player_id]
            day = self.game.today()
            new_day = self.game._start_day(state, self.player_id, day)
            lines, spent_turn = self._command(command, args, player, state, day)
            if spent_turn:
                player["turns"] -= 1
                self.game._record_score(state, self.player_id, day)
                if command == "go":
                    lines.extend(self.status(player))
                elif player["turns"]:
                    lines.append(f"{player['credits']} credits | {player['turns']} turns left")
                if not player["turns"]:
                    lines.append("No turns left. Next refill is at midnight UTC.")
            if new_day or spent_turn:
                self.game._save(state)
        if new_day:
            self._lines.append(f"New UTC day: {DAILY_TURNS} turns refilled.")
        self._lines.extend(lines)

    def _command(self, command, args, player, state, day):
        if command == "go":
            return self._move(player, args)
        if command in ("buy", "sell"):
            return self._trade(player, command == "buy", args)
        if args:
            return ["Command not understood. Try HELP."], False
        if command in ("help", "?"):
            return list(HELP), False
        if command == "status":
            return self.status(player), False
        if command == "port":
            return self._port(player["sector"]), False
        if command == "map":
            return self._map(), False
        if command == "scores":
            rows = Game._rank(state["scores"].get(day, {}))
            return ["Today's net worth (UTC):", *(
                f"{row['rank']:>2}. {row['name']} - {row['score']} credits" for row in rows[:10]
            )], False
        if command == "quit":
            self.closed = True
            return ["Ship saved. See you next time."], False
        return ["Command not understood. Try HELP."], False

    @staticmethod
    def _port(sector):
        lines = []
        if specialty(sector):
            lines.extend(["Port prices per unit:", "Good     You pay   You get"])
            for good in GOODS:
                lines.append(f"{good:<8}{quote(sector, good, True):>8}{quote(sector, good, False):>10}")
        else:
            lines.append("No port in this sector.")
        nearby = ", ".join(f"{dest}: {specialty(dest) or 'no port'}" for dest in exits(sector))
        return [*lines, f"Nearby bargains: {nearby}"]

    @staticmethod
    def _map():
        lines = ["Sector directory (bargain goods; -- means no port):"]
        for first in range(1, SECTOR_COUNT + 1, 5):
            lines.append("  ".join(f"{sector:02d} {specialty(sector) or '--':<4}"
                                   for sector in range(first, first + 5)))
        return [*lines, "Each sector connects to the next, previous and opposite sector."]

    @staticmethod
    def _move(player, args):
        destinations = exits(player["sector"])
        # Match short numeric sector strings without converting arbitrary integers.
        valid = {form: sector for sector in destinations
                 for form in (str(sector), f"{sector:02d}")}
        if len(args) != 1 or args[0] not in valid:
            return ["Use GO followed by an exit: " + ", ".join(map(str, destinations))], False
        if not player["turns"]:
            return ["No turns left. Next refill is at midnight UTC."], False
        player["sector"] = valid[args[0]]
        return [], True

    @staticmethod
    def _trade(player, buying, args):
        if len(args) != 2 or args[0] not in GOODS:
            return ["Use BUY or SELL followed by ore, food or tech and a quantity (or ALL)."], False
        if not specialty(player["sector"]):
            return ["No port in this sector."], False
        if not player["turns"]:
            return ["No turns left. Next refill is at midnight UTC."], False
        good, amount = args
        cargo = player["cargo"]
        price = quote(player["sector"], good, buying)
        if buying:
            space = HOLD_SIZE - sum(cargo.values())
            limit = min(space, player["credits"] // price)
            limit_message = f"You can buy at most {limit} {good} (hold space and credits)."
        else:
            limit = cargo[good]
            limit_message = f"You have {limit} {good} to sell."
        if amount == "all":
            qty = limit
        elif amount.isascii() and amount.isdecimal():
            digits = amount.lstrip("0")
            qty = HOLD_SIZE + 1 if len(digits) > 2 else int(digits or "0")
        else:
            return ["Quantity must be a positive whole number or ALL."], False
        if qty <= 0 or qty > limit:
            return [limit_message if qty or amount == "all" else "Quantity must be at least 1."], False
        total = price * qty
        if buying:
            player["credits"] -= total
            cargo[good] += qty
        else:
            player["credits"] += total
            cargo[good] -= qty
        verb = "Bought" if buying else "Sold"
        return [f"{verb} {qty} {good} for {total} credits."], True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("player", nargs="?", default="pilot", help="persistent player ID")
    parser.add_argument("--state", type=Path, help="override the default JSON path")
    options = parser.parse_args()
    session = Game(options.state).new_player(options.player)
    while not session.closed:
        print(*session.get_output_lines(), sep="\n")
        try:
            session.handle_input(input("> "))
        except (EOFError, KeyboardInterrupt):
            print()
            session.handle_input("quit")
    print(*session.get_output_lines(), sep="\n")


if __name__ == "__main__":
    main()
