"""Citizens: local-model text for the sim's simulated members.

The simulated members in cis_dynamic (PacketPete, HamHank, DataDave, ...)
have always posted canned text. This module generates their words with a
local LLM instead, in each persona's voice, pinned to the sim's December
1988 world. It is a *text source only*: it never writes to any store.
Callers (cis_dynamic.begin_forum_case today) pass the generated body to
the existing scheduling machinery, and fall back to the canned text when
this module returns None (model down, timeout, anachronism, bad shape).

Design rules (learned from the village-sim experiments):
- The one-line brief IS the behavior. Briefs instruct voice and habits,
  never outcomes.
- Arcs and case replies generate final text BEFORE scheduling. Thread
  replies are the exception: they generate when the reply event fires,
  so they fail soft in the handler -- a failed generation logs a line
  and posts nothing (process_events marks events processed before
  dispatch, so there is no retry; the member can post again).
- Fail soft, always: any doubt -> None -> canned text -> today's exact
  behavior.
"""

import json
import unicodedata
import os
import re
import time
import urllib.request
from datetime import datetime

OLLAMA = os.environ.get("CIS_OLLAMA_URL", "http://localhost:11434")
# Generous by design: the ProDesk loads one model at a time, and a cold
# load queued behind other work (village seasons share this Ollama)
# eats most of a short budget. Generation happens at schedule time, so
# this also bounds how long a posting session can be made to wait.
TIMEOUT = int(os.environ.get("CIS_CITIZENS_TIMEOUT", "120"))
# Replies to members are conversation, not showcase (Paul, 2026-11-26):
# one small, fast model answers for every citizen. The citizen's voice
# lives in _system_for's prompt -- handle, brief, forum, machine -- not
# in the weights, and one resident model means no swap penalty per call.
# The daily arc keeps the per-citizen MODELS below; only answers use this.
REPLY_MODEL = os.environ.get("CIS_REPLY_MODEL", "lfm3:1.7b")

LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "citizens.log")


def _log(message):
    """Append one timestamped line to citizens.log. Never raises:
    logging must not be able to break generation."""
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(
                f"{datetime.now().isoformat(timespec='seconds')} "
                f"{message}\n")
    except Exception:
        pass

# One stable model per citizen, so a handle sounds like itself over time.
MODELS = {
    "DiskDoctor": "granite3.3:8b", "DataDave": "mistral:7b",
    "BASICBob": "qwen3.5:4b", "EGAEd": "lfm3:1.7b",
    "FloppyFran": "llama3.1:8b", "LotusLeaf": "granite3.3:8b",
    "SharewareSam": "dolphin3:8b", "VGAVal": "qwen3.5:4b",
    "WordPro": "llama3.1:8b",
    "LadyLogic": "mistral:7b", "AppleAnnie": "llama3.1:8b",
    "CodeRunner": "granite3.3:8b", "MacMaven": "qwen3.5:4b",
    "PascalPat": "lfm3:1.7b",
    "ByteBender": "dolphin3:8b", "AmigaAce": "qwen3.5:4b",
    "AtariKid": "lfm3:1.7b",
    "PacketPete": "mistral:7b", "DialTone": "granite3.3:8b",
    "HamHank": "llama3.1:8b",
    "UnixWiz": "granite3.3:8b",
}
DEFAULT_MODEL = "mistral:7b"

# Voice and habits only. (Forum, interests, computer live in
# cis_dynamic.MEMBER_PROFILES; briefs here add temperament.)
BRIEFS = {
    "DiskDoctor": "Disk-controller diagnostician. Cautious: backups first, "
                  "one variable at a time, writes settings down before "
                  "touching jumpers.",
    "DataDave": "DOS memory tinkerer. Keeps careful notes, compares "
                "against a known-good boot disk, distrusts guesses.",
    "BASICBob": "Tandy BASIC hobbyist. Cheerful and concrete; explains "
                "by small examples.",
    "EGAEd": "Graphics-adapter hobbyist. Precise about modes, switches, "
             "and monitor limits.",
    "FloppyFran": "Diskette-and-backup organizer. Methodical, labels "
                  "everything, reconciles copies against paper records.",
    "LotusLeaf": "Spreadsheet user for club and business records. "
                 "Orderly; trusts revision numbers over timestamps.",
    "SharewareSam": "Shareware collector who knows the libraries. "
                    "Suggests a tool only when it fits the problem.",
    "VGAVal": "VGA early adopter. Enthusiastic but careful about "
              "compatibility modes and older software.",
    "WordPro": "Word-processing power user. Thinks in documents and "
               "templates; tests with a short new document first.",
    "LadyLogic": "Macintosh Pascal programmer. Clear, structured "
                 "answers; separates interface questions from code.",
    "AppleAnnie": "Desktop publisher on a Macintosh SE. Practical about "
                  "fonts, layout, and printing what you see.",
    "CodeRunner": "Compiler and algorithms tinkerer. Precise, a little "
                  "dry, fond of reducing a bug to the smallest case.",
    "MacMaven": "Macintosh system-software regular. Knows System "
                "versions and INITs; removes one thing at a time.",
    "PascalPat": "Pascal programmer on an Apple IIgs. Patient teacher; "
                 "explains the why, not just the fix.",
    "ByteBender": "Adventure-game player on a Commodore 64. Gives hints "
                  "without spoilers; maps everything.",
    "AmigaAce": "Amiga graphics and sound fan. Visual thinker; weighs "
                "techniques by what they cost in memory.",
    "AtariKid": "Atari ST gamer and MIDI dabbler. Runs controlled "
                "comparisons and writes the results down.",
    "PacketPete": "Methodical packet-radio hand. Answers in order and "
                  "always separates the radio path from the serial link.",
    "DialTone": "Telephone-line and modem tinkerer. Thinks in wiring, "
                "result codes, and one-change-at-a-time tests.",
    "HamHank": "Easygoing amateur-radio regular. Practical and "
               "bench-minded; suggests a simple test before a theory.",
    "UnixWiz": "Unix and networking hand on a Sun workstation. Terse, "
               "standards-minded, budget-aware about hardware.",
}

# Anything post-1988 in a generated post rejects it (caller falls back
# to canned text). Conservative on purpose.
ANACHRONISMS = (
    "internet", "www.", "website", "web site", "http", "google",
    "smartphone", "iphone", "android", "usb", "wi-fi", "wifi",
    "bluetooth", "windows 95", "windows 98", "windows xp", "pentium",
    "social media", "blog", "streaming", "touchscreen", "text message",
    "emoji", "app store", "cloud storage", "ethernet to the home",
)

MAX_REPLY_CHARS = 1500

# Where each citizen forum's discussion lives (mirrors FORUM_CATALOG in
# compuserve.py; kept here so this module never imports the session app).
FORUM_SECTIONS = {
    "IBMHW": "ibmhw_tech", "GAMERS": "gamers_general",
    "MACDEV": "macdev_general", "HAMNET": "hamnet_general",
    "SCIENCE": "science_general",
}


_FOLD = {
    "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    "\u2013": "-", "\u2014": "-", "\u2026": "...", "\u00a0": " ",
    "\u2022": "*", "\u00b7": ".",
}


def _to_ascii(text):
    """Fold Unicode punctuation/accents to plain ASCII; drop the rest."""
    text = "".join(_FOLD.get(ch, ch) for ch in text)
    decomposed = unicodedata.normalize("NFKD", text)
    return decomposed.encode("ascii", "ignore").decode("ascii")


def _clean(text):
    """Return cleaned post text, or None if it must not be posted."""
    if not text:
        _log("clean reject: empty response")
        return None
    text = text.strip().strip('"').strip()
    if not text or len(text) > MAX_REPLY_CHARS:
        _log(f"clean reject: length {len(text)} (max {MAX_REPLY_CHARS})")
        return None
    folded = _to_ascii(text)
    if folded != text:
        _log(f"clean sanitize: folded non-ascii in {text[:60]!r}")
        text = folded.strip()
    if not text:
        _log("clean reject: empty after ascii fold")
        return None
    for marker in ("```", "**", "##"):
        if marker in text:
            _log(f"clean reject: markdown marker {marker!r} "
                 f"in {text[:60]!r}")
            return None
    lowered = text.lower()
    for word in ANACHRONISMS:
        if word in lowered:
            _log(f"clean reject: anachronism {word!r} in {text[:60]!r}")
            return None
    return text


def _chat(model, system, user):
    body = {
        "model": model, "stream": False, "think": False,
        "options": {"temperature": 0.7, "num_ctx": 4096,
                    "num_predict": 300},
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
    }
    req = urllib.request.Request(
        OLLAMA + "/api/chat", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            data = json.loads(resp.read())
    except Exception as exc:
        _log(f"chat FAIL model={model} "
             f"{time.monotonic() - started:.1f}s "
             f"{type(exc).__name__}: {exc}")
        raise
    content = data.get("message", {}).get("content", "")
    _log(f"chat ok model={model} "
         f"{time.monotonic() - started:.1f}s {len(content)} chars")
    return content


def _system_for(handle, forum, interests, computer):
    brief = BRIEFS.get(handle, "A regular CompuServe member.")
    return (
        f"You are {handle}, a CompuServe member in December 1988. "
        f"{brief} Your home forum is {forum}; your interests are "
        f"{interests}; you use a {computer}. You are writing a forum "
        "post. The year is 1988: modems run at 300 to 2400 baud, "
        "CompuServe is reached by dial-up, and nothing you know of "
        "postdates 1988. Write plain ASCII, no markdown, in short "
        "paragraphs, the way members write on CompuServe. Be helpful "
        "and specific. Do not mention being a program or a simulation; "
        "your member profile already says what you are."
    )


def case_reply(handle, forum, interests, computer, topic,
               member_subject, member_body, draft_reply):
    """Generate a citizen's reply to a real member's forum question.

    Grounded in the canned case's draft answer (its facts are the sim's
    own), re-expressed in the citizen's voice. Returns cleaned text or
    None; the caller falls back to the canned reply on None.
    """
    system = _system_for(handle, forum, interests, computer)
    user = (
        f"A member posted in your forum on the topic of {topic}:\n\n"
        f"Subject: {member_subject}\n{member_body[:1200]}\n\n"
        "A draft answer with the correct facts reads:\n\n"
        f"{draft_reply}\n\n"
        "Write your reply to the member: cover the same facts in your "
        "own words and your own order, and end with one practical "
        "follow-up question if one fits naturally. Keep it under "
        "120 words."
    )
    try:
        return _clean(_chat(REPLY_MODEL, system, user))
    except Exception:
        return None


def thread_reply(handle, profile, subject, own_post, member_posts):
    """Generate a citizen's reply to members posting in their thread.

    member_posts is a list of (author, body) pairs from real members in
    the thread, oldest first. Returns cleaned text or None.
    """
    forum, interests, computer = profile
    system = _system_for(handle, forum, interests, computer)
    convo = "\n\n".join(
        f"{author}: {body[:800]}" for author, body in member_posts[-3:])
    user = (
        f"You started a forum thread, subject: {subject}\n\n"
        f"Your post:\n{own_post[:800]}\n\n"
        f"Members have since posted in the thread:\n\n{convo}\n\n"
        "Write your reply to the most recent member post, speaking directly to them in first person (do not narrate or summarize the thread): answer what "
        "they actually said, ask a follow-up if one fits, and stay on "
        "the thread's topic. Keep it under 120 words."
    )
    try:
        return _clean(_chat(REPLY_MODEL, system, user))
    except Exception:
        return None


def _ask(handle, profile, user):
    forum, interests, computer = profile
    try:
        return _clean(_chat(MODELS.get(handle, DEFAULT_MODEL),
                            _system_for(handle, forum, interests,
                                        computer), user))
    except Exception:
        return None


def generate_arc(author, profiles, seed=0):
    """Generate one full forum arc for `author`, in the canned arcs'
    shape: a problem thread, two peer replies, the author's test
    result, and a short resolution. `profiles` is cis_dynamic's
    MEMBER_PROFILES (passed in; this module must not import it).

    Returns (section, author, subject, body, [(handle, text), ...])
    or None if any step fails -- the caller falls back to a canned arc.
    """
    profile = profiles.get(author)
    if not profile or profile[0] not in FORUM_SECTIONS:
        return None
    forum, interests, computer = profile
    opener = _ask(author, profile,
                  f"Start a new thread in your home forum about one "
                  f"specific, concrete problem, puzzle, or small "
                  f"discovery from your interests ({interests}) on "
                  f"your {computer}. Give the details a member would "
                  f"include. First line exactly: SUBJECT: <short "
                  f"subject>. Then the post itself, under 110 words.")
    if not opener or "\n" not in opener:
        _log(f"arc fail author={author} step=opener-format "
             f"got {(opener or '')[:80]!r}")
        return None
    first, body = opener.split("\n", 1)
    if not first.upper().startswith("SUBJECT:"):
        _log(f"arc fail author={author} step=opener-subject "
             f"first line {first[:80]!r}")
        return None
    subject = first.split(":", 1)[1].strip()[:120]
    body = body.strip()
    if not subject or not body:
        _log(f"arc fail author={author} step=opener-empty")
        return None
    peers = sorted(h for h, p in profiles.items()
                   if p[0] == forum and h != author)
    if len(peers) < 2:
        peers += sorted(h for h in profiles
                        if h != author and h not in peers)
    if len(peers) < 2:
        return None
    peer_a = peers[seed % len(peers)]
    peer_b = peers[(seed + 1) % len(peers)]
    thread = f"Subject: {subject}\n{body}"
    reply_a = _ask(peer_a, profiles[peer_a],
                   f"{author} posted in your forum:\n\n{thread}\n\n"
                   "Reply with one concrete suggestion, test, or "
                   "comparison the author can try. Under 80 words.")
    if not reply_a:
        _log(f"arc fail author={author} step=reply_a peer={peer_a}")
        return None
    reply_b = _ask(peer_b, profiles[peer_b],
                   f"{author} posted in your forum:\n\n{thread}\n\n"
                   f"{peer_a} replied:\n{reply_a}\n\n"
                   "Reply from a different angle: another possible "
                   "cause, or a caution about the first suggestion. "
                   "Under 80 words.")
    if not reply_b:
        _log(f"arc fail author={author} step=reply_b peer={peer_b}")
        return None
    result = _ask(author, profile,
                  f"Your thread:\n\n{thread}\n\n{peer_a} suggested:\n"
                  f"{reply_a}\n\n{peer_b} added:\n{reply_b}\n\n"
                  "You tried the suggestions. Report the test result: "
                  "what you did, what changed, and the outcome. Under "
                  "90 words.")
    if not result:
        _log(f"arc fail author={author} step=result")
        return None
    closing = _ask(peer_a, profiles[peer_a],
                   f"Thread so far:\n\n{thread}\n\nYour suggestion:\n"
                   f"{reply_a}\n\n{author} reports:\n{result}\n\n"
                   "Close the thread with a short resolution: the "
                   "cause and the lesson worth keeping. Under 70 words.")
    if not closing:
        _log(f"arc fail author={author} step=closing peer={peer_a}")
        return None
    _log(f"arc generated author={author} "
         f"section={FORUM_SECTIONS[forum]} subject={subject!r}")
    return (FORUM_SECTIONS[forum], author, subject, body,
            [(peer_a, reply_a), (peer_b, reply_b),
             (author, result), (peer_a, closing)])
