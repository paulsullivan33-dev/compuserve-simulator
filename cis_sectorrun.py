"""Sector Run: a BBS trading door, hosted in the games menu.

The engine is the sector_run module (Sola's build: line-in, lines-out,
no I/O of its own); this adapter binds it to a simulator session,
following the nightstation pattern. The member's User ID keys their
ship, output goes through ansi_scroll, and input comes from
cis_session.read_input, so GO navigation still works mid-game.

State lives in sector_run.json in the instance's base directory. The
engine locks and saves on every action, so the web, telnet and event
worker processes can share one game safely, and a disconnect needs no
cleanup: the ship is already saved.
"""

from pathlib import Path

from cis_session import read_input as input

import sector_run

_game = None


def _shared_game(app):
    global _game
    if _game is None:
        _game = sector_run.Game(Path(app.BASE_DIR) / "sector_run.json")
    return _game


def play(app):
    """Interactive entry point: games menu choice 10."""
    user_id = getattr(app, "current_user_id", None) or "GUEST"
    handle = getattr(app, "current_handle", None)
    session = _shared_game(app).new_player(user_id, handle)

    def show():
        lines = session.get_output_lines()
        if lines:
            app.ansi_scroll("\n".join(lines) + "\n", 0.01)

    show()
    while not session.closed:
        try:
            line = input("sector> ")
        except (EOFError, KeyboardInterrupt):
            session.handle_input("quit")
            show()
            break
        session.handle_input(line)
        show()
