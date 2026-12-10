"""Process due simulated events without starting an interactive terminal session."""

import os
from datetime import datetime

import cis_dynamic
import compuserve


def _arc_window_open(now=None):
    """True when daily-arc generation may run now.

    Optional CIS_ARC_WINDOW_START / CIS_ARC_WINDOW_END ("HH:MM", local
    time) bound generation to a daily window, so a shared model host
    can be left alone overnight (leagues, renders, whatever owns it
    then). Unset or malformed values mean no restriction -- the LLM
    layers stay fully optional and default behaviour is unchanged.
    Scheduled events themselves are never gated, only generation.
    """
    start = os.environ.get("CIS_ARC_WINDOW_START", "")
    end = os.environ.get("CIS_ARC_WINDOW_END", "")
    if not start or not end:
        return True
    try:
        start_t = datetime.strptime(start, "%H:%M").time()
        end_t = datetime.strptime(end, "%H:%M").time()
    except ValueError:
        return True
    current = (now or datetime.now()).time()
    if start_t <= end_t:
        return start_t <= current < end_t
    return current >= start_t or current < end_t


if __name__ == "__main__":
    cis_dynamic.apply_clock_state(compuserve)
    changed = cis_dynamic.process_events(compuserve)
    print("Processed due CompuServe events." if changed else "No CompuServe events were due.")
    # The day's forum activity is generated here, in the background,
    # never in a member's login: generation calls a local model and may
    # need several retries across the day when the model host is busy.
    if _arc_window_open():
        if cis_dynamic.ensure_forum_activity(compuserve):
            print("Posted the day's forum activity.")
