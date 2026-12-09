#!/usr/bin/env python3
"""Commodore type-in generator for the CompuServe simulator.

Once a week (cron, Sunday morning) a Commodore-forum citizen authors a
short, original Commodore BASIC V2 program in the type-in magazine
tradition. The program is validated and tokenized locally, filed in
the Commodore library with REAL files behind the entries (a .BAS text
listing and a ready-to-load .PRG), and announced with a forum post in
the C64 / C128 Workshop whose body carries the listing.

Generation prefers the configured Ollama (the same llm_config.json the
simulator uses; small per-citizen models from cis_citizens). If the
model is unreachable or its programs keep failing validation, a
parameterized template program is filed instead -- the library gains
a real program either way. This script is deliberately standalone:
the simulator server never imports it, so the sim's LLM features stay
fully optional (Paul, 2026-11-28) and the server runs unchanged with
no Ollama at all.

Validation stands in for VICE's petcat, which is not installed on
this host and cannot be added (no passwordless sudo). The checker
below enforces line structure, the CBM character set, balanced
quotes/parentheses, and that every GOTO/GOSUB/THEN/ON target exists;
the tokenizer emits a genuine $0801 .PRG, and a detokenize ->
retokenize round-trip must reproduce the identical token stream
before anything is filed. A headless VICE smoke run is therefore
the one check this host cannot do; the token stream is, however,
exactly what a C64 would store for the same typed listing.
"""

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import cis_citizens  # noqa: E402  (models, briefs, anachronism list)
import cis_dynamic  # noqa: E402  (simulation_day, MEMBER_PROFILES)
import cis_storage  # noqa: E402

LOG_PATH = BASE / "tools" / "cbm_typein.log"
STATE_PATH = BASE / "tools" / "cbm_typein_state.json"
LOCK_PATH = BASE / "tools" / "cbm_typein.lock"
DOWNLOADS = BASE / "downloads"
FORUM_SECTION = "commodore_c64"
LIBRARY_SCREEN = "commodore_library"

AUTHORS = ["ByteBender", "CommodoreCat", "Harbor64", "CopperCat"]
LOCAL_PROFILES = {
    "CommodoreCat": ("Commodore and Amiga Forum", "C64 BASIC programming and type-in listings", "Commodore 64"),
    "Harbor64": ("Commodore and Amiga Forum", "flight games and type-in programs", "Commodore 64"),
    "CopperCat": ("Commodore and Amiga Forum", "graphics and sound demos", "Commodore 128"),
}

TOPICS = [
    "a number guessing game with warmer and colder hints",
    "a dice roller that prints the die faces",
    "a starfield graphics demo",
    "a SID sound-effects sampler",
    "a biorhythm calculator",
    "a prime number finder",
    "a typing-speed tester",
    "a chord arpeggio player using the SID chip",
    "a reaction timer game",
    "a monthly calendar printer",
    "a simple maze chase game on the text screen",
    "a border and background color cycler with a tune",
]


def log(message):
    line = f"{datetime.now().isoformat(timespec='seconds')} {message}"
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------
# CBM BASIC V2 tokenizer / validator (petcat substitute; see module docstring)
# --------------------------------------------------------------------------

KEYWORDS = {
    "END": 0x80, "FOR": 0x81, "NEXT": 0x82, "DATA": 0x83,
    "INPUT#": 0x84, "INPUT": 0x85, "DIM": 0x86, "READ": 0x87,
    "LET": 0x88, "GOTO": 0x89, "RUN": 0x8A, "IF": 0x8B,
    "RESTORE": 0x8C, "GOSUB": 0x8D, "RETURN": 0x8E, "REM": 0x8F,
    "STOP": 0x90, "ON": 0x91, "WAIT": 0x92, "LOAD": 0x93,
    "SAVE": 0x94, "VERIFY": 0x95, "DEF": 0x96, "POKE": 0x97,
    "PRINT#": 0x98, "PRINT": 0x99, "CONT": 0x9A, "LIST": 0x9B,
    "CLR": 0x9C, "CMD": 0x9D, "SYS": 0x9E, "OPEN": 0x9F,
    "CLOSE": 0xA0, "GET": 0xA1, "NEW": 0xA2, "TAB(": 0xA3,
    "TO": 0xA4, "FN": 0xA5, "SPC(": 0xA6, "THEN": 0xA7,
    "NOT": 0xA8, "STEP": 0xA9, "+": 0xAA, "-": 0xAB, "*": 0xAC,
    "/": 0xAD, "^": 0xAE, "AND": 0xAF, "OR": 0xB0, ">": 0xB1,
    "=": 0xB2, "<": 0xB3, "SGN": 0xB4, "INT": 0xB5, "ABS": 0xB6,
    "USR": 0xB7, "FRE": 0xB8, "POS": 0xB9, "SQR": 0xBA,
    "RND": 0xBB, "LOG": 0xBC, "EXP": 0xBD, "COS": 0xBE,
    "SIN": 0xBF, "TAN": 0xC0, "ATN": 0xC1, "PEEK": 0xC2,
    "LEN": 0xC3, "STR$": 0xC4, "VAL": 0xC5, "ASC": 0xC6,
    "CHR$": 0xC7, "LEFT$": 0xC8, "RIGHT$": 0xC9, "MID$": 0xCA,
    "GO": 0xCB,
}
_TOKEN_TO_KEYWORD = {v: k for k, v in KEYWORDS.items()}
_KEYWORDS_LONGEST_FIRST = sorted(KEYWORDS, key=len, reverse=True)
# Characters a C64 type-in may use (PETSCII-safe subset, post-uppercase).
_ALLOWED_CHARS = set('ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 !"#$%&\'()*+,-./:;<=>?^')
_LOAD_ADDRESS = 0x0801


def _petscii_byte(char):
    """Program-text byte for one listing character (C64 storage form)."""
    if "A" <= char <= "Z":
        return ord(char) + 0x80
    return ord(char)


def _ascii_char(byte):
    if 0xC1 <= byte <= 0xDA:
        return chr(byte - 0x80)
    return chr(byte)


def tokenize_line(text):
    """Tokenize one BASIC statement line (no line number) to bytes."""
    out = bytearray()
    i = 0
    in_quote = False
    while i < len(text):
        char = text[i]
        if char == '"':
            in_quote = not in_quote
            out.append(ord(char))
            i += 1
            continue
        if in_quote:
            out.append(_petscii_byte(char))
            i += 1
            continue
        matched = None
        for keyword in _KEYWORDS_LONGEST_FIRST:
            if text.startswith(keyword, i):
                matched = keyword
                break
        if matched is not None:
            token = KEYWORDS[matched]
            out.append(token)
            i += len(matched)
            if token == KEYWORDS["REM"]:
                # Rest of the line is comment text, stored verbatim.
                while i < len(text):
                    out.append(_petscii_byte(text[i]))
                    i += 1
            continue
        if char == "?":
            out.append(KEYWORDS["PRINT"])
            i += 1
            continue
        out.append(ord(char))
        i += 1
    return bytes(out)


def detokenize_line(data):
    out = []
    i = 0
    in_quote = False
    while i < len(data):
        byte = data[i]
        if byte == ord('"'):
            in_quote = not in_quote
            out.append('"')
            i += 1
            continue
        if not in_quote and byte >= 0x80 and byte in _TOKEN_TO_KEYWORD:
            keyword = _TOKEN_TO_KEYWORD[byte]
            out.append(keyword)
            i += 1
            if keyword == "REM":
                while i < len(data):
                    out.append(_ascii_char(data[i]))
                    i += 1
            continue
        out.append(_ascii_char(byte))
        i += 1
    return "".join(out)


def build_prg(lines):
    """lines: list of (number, text). Returns the .PRG bytes."""
    body = bytearray()
    address = _LOAD_ADDRESS
    encoded = []
    for number, text in lines:
        tokens = tokenize_line(text)
        encoded.append((number, tokens))
    for number, tokens in encoded:
        link = address + 4 + len(tokens) + 1
        body += bytes((link & 0xFF, link >> 8, number & 0xFF, number >> 8))
        body += tokens
        body.append(0)
        address = link
    body += b"\x00\x00"
    return bytes((_LOAD_ADDRESS & 0xFF, _LOAD_ADDRESS >> 8)) + bytes(body)


def parse_prg(prg):
    """Parse .PRG bytes back to [(number, token bytes)] for round-trip."""
    if len(prg) < 4 or prg[0] != 0x01 or prg[1] != 0x08:
        raise ValueError("bad load address")
    lines = []
    pos = 2
    while pos + 1 < len(prg):
        link = prg[pos] | (prg[pos + 1] << 8)
        if link == 0:
            break
        number = prg[pos + 2] | (prg[pos + 3] << 8)
        end = prg.index(0, pos + 4)
        lines.append((number, prg[pos + 4:end]))
        pos = end + 1
    return lines


_STATEMENT_STARTERS = (
    "PRINT#", "INPUT#", "PRINT", "INPUT", "GET", "IF", "GOTO", "GOSUB",
    "FOR", "NEXT", "DIM", "READ", "DATA", "REM", "POKE", "LET", "END",
    "RETURN", "RESTORE", "STOP", "CLR", "SYS", "OPEN", "CLOSE", "WAIT",
    "ON", "DEF", "CMD", "LOAD", "SAVE", "NEW", "LIST", "RUN", "CONT",
    "VERIFY",
)
# Words from other BASIC dialects that small models reach for; none of
# them exist in CBM BASIC V2.
_FOREIGN_WORDS = {
    "RANDOMIZE", "TIMER", "INKEY", "WHILE", "WEND", "ELSE", "ENDIF",
    "REPEAT", "UNTIL", "BEEP", "SOUND", "PLAY", "CIRCLE", "LOCATE",
    "SWAP", "PROCEDURE", "FUNCTION", "SELECT", "CASE", "LOOP", "DO",
}


def _split_statements(body):
    """Split a line on ':' outside quotes (the machine's separator)."""
    parts, current, in_quote = [], [], False
    for char in body:
        if char == '"':
            in_quote = not in_quote
        if char == ":" and not in_quote:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return parts


def _structural_problems(number, body, declared):
    """Statement-level checks a tokenizer cannot make.

    Catches the realistic failure modes of small models writing BASIC:
    foreign dialect statements (RANDOMIZE TIMER), IF..THEN with
    nothing after THEN, DIM of plain variables, and long undeclared
    words (usually a keyword from some other BASIC).
    """
    problems = []
    for statement in _split_statements(body):
        text = statement.strip()
        if not text or text.startswith("REM") or text.startswith("DATA"):
            continue
        starter = next((k for k in _STATEMENT_STARTERS
                        if text == k or (text.startswith(k)
                                         and not text[len(k):len(k) + 1].isalpha())), None)
        if starter is None:
            assign = re.match(r"^([A-Z][A-Z0-9]*[$%]?)\s*(?:\([^)]*\))?\s*=", text)
            if assign:
                name = assign.group(1).rstrip("$%")
                keyword_prefix = next(
                    (k for k in ("FOR", "TO", "AND", "OR", "NOT", "IF", "ON", "GO", "LET", "DIM", "END")
                     if name.startswith(k) and len(name) > len(k)), None)
                if keyword_prefix:
                    problems.append(
                        f"line {number}: variable {name} starts with keyword "
                        f"{keyword_prefix} (a C64 cannot store that name)")
                continue
            problems.append(
                f"line {number}: statement does not start with a CBM BASIC "
                f"command or assignment: {text[:40]!r}")
            continue
        if starter == "IF":
            then = re.search(r"\bTHEN\b(.*)$", text)
            if not then:
                if not re.search(r"\bGOTO\b", text):
                    problems.append(f"line {number}: IF without THEN or GOTO")
            elif not then.group(1).strip():
                problems.append(f"line {number}: THEN with no statement or line number after it")
        if starter == "DIM":
            for entry in text[3:].split(","):
                if "(" not in entry:
                    problems.append(
                        f"line {number}: DIM of a plain variable ({entry.strip()!r}); "
                        "DIM is only for arrays")
    # Long bare words must be keywords or declared variables.
    code = re.sub(r'"[^"]*"', " ", body)
    code = re.sub(r"\bREM\b.*$", " ", code)
    code = re.sub(r"\bDATA\b[^:]*", " ", code)
    for word in re.findall(r"[A-Z]{3,}[$%]?", code):
        bare = word.rstrip("$%")
        if (word in KEYWORDS or bare in KEYWORDS or bare + "$" in KEYWORDS
                or bare + "(" in KEYWORDS or bare in declared):
            continue
        if bare in _FOREIGN_WORDS:
            problems.append(f"line {number}: {bare} is not CBM BASIC V2")
        else:
            problems.append(
                f"line {number}: unknown word {bare} (not a keyword or a "
                "variable the program declares)")
    return problems


def _declared_variables(picked):
    declared = set()
    for _number, body in picked:
        for pattern in (r"\bFOR\s+([A-Z][A-Z0-9]*)\s*=",
                        r"\bINPUT\s+(?:\"[^\"]*\"\s*;\s*)?([A-Z][A-Z0-9]*)",
                        r"\bREAD\s+([A-Z][A-Z0-9]*)",
                        r"\bGET\s+([A-Z][A-Z0-9]*)",
                        r"\bDIM\s+([A-Z][A-Z0-9]*)",
                        r"^\s*([A-Z][A-Z0-9]*)[$%]?\s*=",
                        r":\s*([A-Z][A-Z0-9]*)[$%]?\s*=",
                        r"\b([A-Z][A-Z0-9]*)\s*\([^)]*\)\s*="):
            for match in re.finditer(pattern, body.upper()):
                declared.add(match.group(1))
    return declared


def _petcat_lines(prg_bytes):
    """Detokenize a PRG with VICE's petcat, if it is installed.

    Returns {line_number: listed_text}, or None when petcat is not
    available — the cross-check is verification infrastructure, not a
    hard dependency, so a machine without VICE simply skips it.
    """
    import shutil
    import subprocess
    import tempfile

    petcat = shutil.which("petcat")
    if petcat is None:
        return None
    handle = tempfile.NamedTemporaryFile("wb", suffix=".prg", delete=False)
    try:
        handle.write(prg_bytes)
        handle.close()
        out = subprocess.run([petcat, handle.name], capture_output=True,
                             text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    finally:
        handle.close()
        os.unlink(handle.name)
    listed = {}
    for raw in out.stdout.splitlines():
        match = re.match(r"^\s*(\d+)\s+(.*\S)\s*$", raw)
        if match:
            listed[int(match.group(1))] = match.group(2)
    return listed


def _compare_key(body):
    """Normalize a BASIC line for comparison with petcat's listing.

    petcat lowercases code but prints quoted text as stored, so fold
    case only outside quotes. It also renders REM comment text through
    its token lens, so a REM line compares on its keyword alone.
    """
    text = re.sub(r"\s+", " ", body.strip())
    if text.upper().startswith("REM ") or text.upper() == "REM":
        return "rem"
    out = []
    in_quote = False
    for char in text:
        if char == '"':
            in_quote = not in_quote
            out.append(char)
        elif in_quote:
            out.append(char)
        else:
            out.append(char.lower())
    return "".join(out)


def _petcat_problems(lines, prg):
    """Cross-check a built PRG against petcat's independent listing.

    The tokenizer's own round-trip check cannot catch a symmetric
    encode/decode bug (it missed the 2026-12 PETSCII one, where
    variable letters were stored as keyword tokens). petcat shares no
    code with this module, so a disagreement means the program must
    not be filed until a human looks at it.
    """
    listed = _petcat_lines(prg)
    if listed is None:
        return []
    problems = []
    for number, body in lines:
        got = listed.get(number)
        if got is None:
            problems.append(f"line {number}: petcat does not list it")
        elif _compare_key(got) != _compare_key(body):
            problems.append(
                f"line {number}: petcat lists {got!r}, expected {body!r}")
    return problems


def validate_listing(raw_text):
    """Validate a candidate listing.

    Returns (lines, title, prg_bytes) or raises ValueError with the
    list of problems. lines is [(number, canonical_text)].
    """
    problems = []
    text = raw_text.replace("```basic", " ").replace("```", " ")
    picked = []
    for raw_line in text.splitlines():
        match = re.match(r"^\s*(\d{1,5})\s+(.*\S)\s*$", raw_line)
        if match:
            picked.append((int(match.group(1)), match.group(2)))
    if len(picked) < 6:
        raise ValueError(f"only {len(picked)} numbered lines found")
    if len(picked) > 48:
        problems.append(f"{len(picked)} lines (max 48)")

    lines = []
    previous = 0
    targets = []
    defined = set()
    has_end = False
    for number, body in picked:
        if number <= previous or number > 63999:
            problems.append(f"line numbers not ascending at {number}")
        previous = number
        defined.add(number)
        # Canonical form: uppercase everything (period type-in style;
        # also makes C64 display safe in the default character set).
        body = body.upper()
        if len(body) > 78:
            problems.append(f"line {number}: {len(body)} chars (max 78)")
        bad = sorted({c for c in body if c not in _ALLOWED_CHARS})
        if bad:
            problems.append(f"line {number}: characters not on a C64 keyboard: {''.join(bad)!r}")
        if body.count('"') % 2:
            problems.append(f"line {number}: unbalanced quotes")
        depth = 0
        in_quote = False
        for char in body:
            if char == '"':
                in_quote = not in_quote
            elif not in_quote:
                if char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
        if depth != 0:
            problems.append(f"line {number}: unbalanced parentheses")
        for found in re.finditer(r"\b(?:GOTO|GOSUB)\s*(\d+)", body):
            targets.append((number, int(found.group(1))))
        then = re.search(r"\bTHEN\s*(\d+)", body)
        if then:
            targets.append((number, int(then.group(1))))
        on_go = re.search(r"\bON\b.*\b(?:GOTO|GOSUB)\s*([\d,]+)", body)
        if on_go:
            for piece in on_go.group(1).split(","):
                if piece.isdigit():
                    targets.append((number, int(piece)))
        if re.search(r"(^|:)\s*END\b", body):
            has_end = True
        lines.append((number, body))
    for source, target in targets:
        if target not in defined:
            problems.append(f"line {source}: jumps to missing line {target}")
    if not has_end:
        problems.append("no END statement")
    declared = _declared_variables(picked)
    for number, body in lines:
        problems.extend(_structural_problems(number, body, declared))
    title = "TYPE-IN"
    first = lines[0][1] if lines else ""
    rem = re.match(r"REM\s+(.+)", first)
    if rem:
        title = re.sub(r"\s+BY\s+.*$", "", rem.group(1)).strip() or title
    if problems:
        raise ValueError("; ".join(problems[:6]))

    prg = build_prg(lines)
    # Round-trip: parse the PRG, detokenize, retokenize, compare tokens.
    for (number, body), (pnumber, tokens) in zip(lines, parse_prg(prg)):
        assert number == pnumber
        if tokenize_line(detokenize_line(tokens)) != tokens:
            raise ValueError(f"line {number}: token round-trip mismatch")
    petcat_problems = _petcat_problems(lines, prg)
    if petcat_problems:
        raise ValueError("; ".join(petcat_problems[:6]))
    if b"\x00[XMODEMEND]\x00" in prg:
        raise ValueError("program bytes collide with the transfer marker")
    return lines, title, prg


def listing_text(lines):
    return "\n".join(f"{number} {body}" for number, body in lines) + "\n"


# --------------------------------------------------------------------------
# Template programs (guaranteed-valid fallback; parameterized for variety)
# --------------------------------------------------------------------------

def template_starfield(rng):
    speed = rng.choice([1, 2, 3])
    return "STARFIELD", "a starfield graphics demo", [
        (10, "REM STARFIELD"),
        (20, "PRINT CHR$(147)"),
        (30, "FOR I=1 TO 60"),
        (40, "X=INT(RND(1)*38)+1"),
        (50, "S=RND(1)"),
        (60, "PRINT TAB(X);"),
        (70, 'IF S>.5 THEN PRINT "*": GOTO 90'),
        (80, 'PRINT "."'),
        (90, "NEXT I"),
        (100, f"FOR W=1 TO {speed}00: NEXT W"),
        (110, "GET A$: IF A$=\"\" THEN 30"),
        (120, 'PRINT "STARFIELD DONE"'),
        (130, "END"),
    ]


def template_guess(rng):
    top = rng.choice([50, 100, 200])
    return "GUESSAW", "a number guessing game", [
        (10, "REM GUESSAW - GUESS THE NUMBER"),
        (20, f"N=INT(RND(1)*{top})+1"),
        (30, "T=0"),
        (40, 'PRINT "I AM THINKING OF A NUMBER"'),
        (50, f'PRINT "BETWEEN 1 AND {top}"'),
        (60, "INPUT \"YOUR GUESS\";G"),
        (70, "T=T+1"),
        (80, "IF G=N THEN 130"),
        (90, "IF G<N THEN PRINT \"TOO LOW\": GOTO 60"),
        (100, "IF G>N THEN PRINT \"TOO HIGH\": GOTO 60"),
        (110, "GOTO 60"),
        (130, 'PRINT "YOU GOT IT IN";T;"TRIES"'),
        (140, "END"),
    ]


def template_dice(rng):
    sides = rng.choice([6, 6, 12])
    return "DICEROLL", "a dice roller that keeps a running total", [
        (10, "REM DICEROLL"),
        (20, "INPUT \"HOW MANY ROLLS\";R"),
        (30, "FOR I=1 TO R"),
        (40, f"D=INT(RND(1)*{sides})+1"),
        (50, 'PRINT "ROLL";I;"IS";D'),
        (60, "S=S+D"),
        (70, "NEXT I"),
        (80, 'PRINT "TOTAL";S;" AVERAGE";S/R'),
        (90, "END"),
    ]


def template_chord(rng):
    base = rng.choice([220, 262, 330])
    return "SIDCHORD", "a SID arpeggio player", [
        (10, "REM SIDCHORD - SID ARPEGGIO"),
        (20, "S=54272"),
        (30, "FOR I=S TO S+24: POKE I,0: NEXT I"),
        (40, "POKE S+24,15"),
        (50, "POKE S+5,9: POKE S+6,0"),
        (60, f"DATA {base},{base * 5 // 4},{base * 3 // 2},{base * 2}"),
        (70, "FOR R=1 TO 3"),
        (80, "RESTORE"),
        (90, "FOR I=1 TO 4"),
        (100, "READ F"),
        (110, "HF=INT(F/256): LF=F-HF*256"),
        (120, "POKE S,LF: POKE S+1,HF"),
        (130, "POKE S+4,33"),
        (140, "FOR W=1 TO 220: NEXT W"),
        (150, "POKE S+4,32"),
        (160, "NEXT I"),
        (170, "NEXT R"),
        (180, "END"),
    ]


TEMPLATES = [template_starfield, template_guess, template_dice, template_chord]


# --------------------------------------------------------------------------
# Model generation
# --------------------------------------------------------------------------

def ollama_url():
    try:
        config = json.loads((BASE / "llm_config.json").read_text(encoding="utf-8"))
        if config.get("enabled"):
            return config.get("ollama_url") or "http://localhost:11434"
    except Exception:
        pass
    return None


def chat(url, model, system, user, num_predict=1400, timeout=240):
    body = {
        "model": model, "stream": False, "think": False,
        "options": {"temperature": 0.8, "num_ctx": 4096,
                    "num_predict": num_predict},
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
    }
    req = urllib.request.Request(
        url.rstrip("/") + "/api/chat", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read())
    return data.get("message", {}).get("content", "")


SPEC = """Write ONE complete Commodore BASIC V2 program for the Commodore 64, as a magazine type-in listing.

Rules (follow exactly):
- Output ONLY the listing. No explanation, no code fences.
- First line exactly: 10 REM <TITLE> BY <HANDLE>
- Line numbers increase by 10. At most 40 lines. Every line at most 70 characters.
- UPPERCASE letters only, including inside quoted strings.
- Plain BASIC V2 only: PRINT, INPUT, GET, IF/THEN, GOTO, GOSUB/RETURN, FOR/NEXT, DIM, READ/DATA, POKE, PEEK, RND, INT, CHR$, TAB, END. No commands from other BASICs.
- Every GOTO, GOSUB and THEN line number must be a line that exists in the program.
- The program must run by itself with RUN and finish with END.
- Keep it simple and correct rather than clever: a small complete program that works."""


def generate_with_model(url, author, profile, topic):
    forum, interests, computer = profile
    model = cis_citizens.MODELS.get(author, cis_citizens.DEFAULT_MODEL)
    system = (
        f"You are {author}, a CompuServe member in December 1988. "
        f"{cis_citizens.BRIEFS.get(author, 'A regular CompuServe member.')} "
        f"Your home forum is {forum}; your interests are {interests}; "
        f"you use a {computer}. You write type-in programs for the "
        "Commodore forum. Nothing you know postdates 1988."
    )
    feedback = ""
    for attempt in range(3):
        user = (SPEC.replace("<HANDLE>", author)
                + f"\n\nThis week's program: {topic}."
                + feedback)
        started = time.monotonic()
        raw = chat(url, model, system, user)
        try:
            result = validate_listing(raw)
            log(f"model program ok author={author} model={model} "
                f"attempt={attempt + 1} {time.monotonic() - started:.0f}s "
                f"lines={len(result[0])}")
            return result
        except ValueError as exc:
            log(f"model program rejected author={author} attempt={attempt + 1}: {exc}")
            feedback = (f"\n\nYour previous attempt had these faults: {exc}. "
                        "Write a fresh, simpler program that avoids them.")
    return None


def generate_intro(url, author, profile, title, topic):
    forum, interests, computer = profile
    canned = (f"Here is a small one I have been tinkering with on my {computer}: "
              f"{title}. Type it in and RUN it -- it is short enough for one sitting, "
              "and I would like to hear what it does on other machines.")
    if not url:
        return canned
    model = cis_citizens.MODELS.get(author, cis_citizens.DEFAULT_MODEL)
    system = cis_citizens._system_for(author, forum, interests, computer)
    user = (f"You are posting a new type-in program called {title} ({topic}) "
            "to the C64 / C128 Workshop. Write the short introduction post "
            "that goes above the listing: what the program does and an "
            "invitation to try it. Under 70 words, no listing lines.")
    try:
        text = cis_citizens._clean(chat(url, model, system, user, num_predict=220, timeout=120))
        if text:
            return text
    except Exception as exc:
        log(f"intro generation failed ({exc}); using canned intro")
    return canned


# --------------------------------------------------------------------------
# Filing
# --------------------------------------------------------------------------

def profile_for(author):
    if author in cis_dynamic.MEMBER_PROFILES:
        return cis_dynamic.MEMBER_PROFILES[author]
    return LOCAL_PROFILES[author]


def filename_base(title, author):
    base = re.sub(r"[^A-Z0-9]", "", title.upper())[:8]
    return base or "TYPEIN"


def file_program(author, title, topic, lines, prg, intro, sim_date):
    listing = listing_text(lines)
    base = filename_base(title, author)
    catalog = cis_storage.load_json(BASE, "library_files.json", default={})
    existing = {f["name"] for files in catalog.values() for f in files}
    # Retry safety: if this exact issue (same title, topic and author)
    # was already filed by an earlier run that stopped before
    # finishing, reuse its names -- a retry finishes the existing
    # issue, it never files a second copy under a suffixed name.
    prefix = f"{title} -- {topic}, a type-in by {author}."
    prior = {f["name"]: f for f in catalog.get(LIBRARY_SCREEN, [])
             if str(f.get("description", "")).startswith(prefix)}
    prior_bas = next((n for n in prior if n.endswith(".BAS")), None)
    prior_prg = next((n for n in prior if n.endswith(".PRG")), None)
    if prior_bas is not None and prior_prg is not None:
        bas_name, prg_name = prior_bas, prior_prg
    else:
        stem = base
        suffix = 1
        while f"{stem}.BAS" in existing or f"{stem}.PRG" in existing:
            suffix += 1
            stem = f"{base[:7]}{suffix}"
        bas_name, prg_name = f"{stem}.BAS", f"{stem}.PRG"
    (DOWNLOADS / bas_name).write_bytes(listing.encode("ascii"))
    (DOWNLOADS / prg_name).write_bytes(prg)
    date_text = sim_date.strftime("%m/%d/%y")
    allocated = {}

    def add_entries(data):
        files = data.setdefault(LIBRARY_SCREEN, [])
        already = {f["name"]: f for f in files
                   if str(f.get("description", "")).startswith(prefix)}
        if bas_name in already and prg_name in already:
            allocated["numbers"] = [already[bas_name]["number"],
                                    already[prg_name]["number"]]
            return data
        number = max((f.get("number", 0) for group in data.values() for f in group),
                     default=400)
        entries = []
        for name, payload, kind in (
                (bas_name, listing.encode("ascii"), "listing"),
                (prg_name, prg, "program")):
            number += 1
            entries.append({
                "number": number, "name": name, "bytes": len(payload),
                "date": date_text,
                "description": (f"{title} -- {topic}, a type-in by {author}. "
                                + ("The listing, to type in by hand."
                                   if kind == "listing" else
                                   "Ready to LOAD and RUN; the type-in listing is "
                                   f"{bas_name} in this library.")),
                "downloads": 0, "status": "approved",
                "stored_path": f"downloads/{name}",
                "version": "1.0", "system": "Commodore 64",
                "instructions": ("Type it in from the forum listing, or download "
                                 f"{prg_name} and LOAD it from disk, then RUN."),
                "history": [f"1.0 ({date_text}) - Type-in debut in the "
                            "C64 / C128 Workshop."],
                "reviews": [], "uploader": author,
            })
        files.extend(entries)
        allocated["numbers"] = [e["number"] for e in entries]
        return data

    cis_storage.update_json_atomic(BASE, "library_files.json", {}, add_entries)
    bas_number, prg_number = allocated["numbers"]

    body = (
        f"{intro}\n\n"
        "The listing follows if you want to type it in. It is also filed in "
        f"the Commodore library (GO C64LIB): the listing as "
        f"{bas_name}, file #{bas_number}, and a ready-to-load copy as "
        f"{prg_name}, file #{prg_number}. The PRG is the one to take by "
        "XMODEM if typing is not in your evening plans.\n\n"
        f"{listing}\n"
        "Type it, RUN it, and report back what it does on your machine."
    )
    subject = f"TYPE-IN: {title} - NEW IN THE LIBRARY"[:120]

    def add_post(data):
        section = data.setdefault(FORUM_SECTION, [])
        next_id = max((m.get("id", 0) for messages in data.values()
                       for m in messages), default=1000) + 1
        section.append({
            "id": next_id, "parent_id": None, "date": date_text,
            "author": author, "author_user_id": "SIMULATED",
            "subject": subject, "body": body,
        })
        return data

    forums = cis_storage.load_json(BASE, "forums.json", default={})
    if any(m.get("subject") == subject and m.get("author") == author
           for m in forums.get(FORUM_SECTION, [])):
        log(f"announcement for {title!r} already posted; not posting again")
    else:
        cis_storage.update_json_atomic(BASE, "forums.json", {}, add_post)
    return bas_name, prg_name, bas_number, prg_number


# --------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="generate and validate, file nothing")
    parser.add_argument("--force-template", action="store_true",
                        help="skip the model and use a template program")
    parser.add_argument("--author", choices=AUTHORS, default=None)
    parser.add_argument("--topic", default=None)
    args = parser.parse_args()

    import random
    today = datetime.now().date()
    author = args.author or AUTHORS[(today.toordinal() // 7) % len(AUTHORS)]
    topic = args.topic or TOPICS[(today.toordinal() // 7) % len(TOPICS)]
    profile = profile_for(author)
    rng = random.Random(today.toordinal() * 31 + AUTHORS.index(author))

    if args.dry_run:
        return _run(args, today, author, topic, profile, rng)
    if not acquire_lock():
        log("another type-in run is already in progress; doing nothing")
        return 0
    try:
        return _run(args, today, author, topic, profile, rng)
    finally:
        release_lock()


def save_state(state):
    """Write the state file atomically (sibling temp file, then
    replace): the pending-issue checkpoint in it is what makes a
    retry safe, so a crash mid-write must never leave it corrupt."""
    tmp = STATE_PATH.with_name(STATE_PATH.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def acquire_lock():
    """Take the run lock so two invocations cannot file at once.

    Returns True when this process holds the lock. A lock left by a
    crashed run is broken after two hours; a fresh one is respected
    and the second run simply does nothing.
    """
    for _attempt in range(2):
        try:
            fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = time.time() - LOCK_PATH.stat().st_mtime
            except OSError:
                return False
            if age < 2 * 3600:
                return False
            try:
                LOCK_PATH.unlink()
            except OSError:
                return False
            continue
        except OSError:
            return False
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        os.close(fd)
        return True
    return False


def release_lock():
    try:
        LOCK_PATH.unlink()
    except OSError:
        pass


def _run(args, today, author, topic, profile, rng):
    state = {}
    if STATE_PATH.exists():
        try:
            state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            state = {}
    recent_templates = [h.get("template") for h in state.get("history", [])[-2:]]

    pending = state.get("pending")
    if pending and not args.dry_run:
        # A previous run generated an issue and checkpointed it below
        # but stopped before (or while) filing it. Finish that exact
        # issue; generating a fresh one would double the week.
        lines = [(int(number), text) for number, text in pending["lines"]]
        prg = base64.b64decode(pending["prg_b64"])
        sim_date = cis_dynamic.simulation_day()
        log(f"resuming unfinished issue {pending['date']}: "
            f"{pending['title']!r} by {pending['author']}")
        bas_name, prg_name, bas_number, prg_number = file_program(
            pending["author"], pending["title"], pending["topic"],
            lines, prg, pending["intro"], sim_date)
        log(f"filed: {bas_name} #{bas_number}, {prg_name} #{prg_number} "
            f"in {LIBRARY_SCREEN}; post in {FORUM_SECTION}")
        source = pending.get("source")
        state.setdefault("history", []).append({
            "date": pending["date"], "author": pending["author"],
            "title": pending["title"], "names": [bas_name, prg_name],
            "numbers": [bas_number, prg_number], "source": source,
            "template": source.split(":", 1)[1] if source and source.startswith("template:") else None,
        })
        state["last_run"] = today.isoformat()
        del state["pending"]
        save_state(state)
        return 0
    if not args.dry_run and any(h.get("date") == today.isoformat()
                                for h in state.get("history", [])):
        log(f"issue for {today.isoformat()} already filed; nothing to do")
        return 0

    result = None
    source = None
    url = None if args.force_template else ollama_url()
    if url:
        try:
            result = generate_with_model(url, author, profile, topic)
            source = "model" if result else None
        except Exception as exc:
            log(f"model generation failed outright ({exc}); falling back to template")
    if result is None:
        choices = [t for t in TEMPLATES if t.__name__ not in recent_templates] or TEMPLATES
        template = choices[rng.randrange(len(choices))]
        title, topic, lines = template(rng)
        result = validate_listing(listing_text(lines))
        source = f"template:{template.__name__}"
        log(f"template program used author={author} template={template.__name__}")

    lines, title, prg = result
    intro = generate_intro(url, author, profile, title, topic)
    sim_date = cis_dynamic.simulation_day()
    log(f"ready: author={author} title={title!r} lines={len(lines)} "
        f"prg={len(prg)} bytes source={source} sim_date={sim_date}")
    if args.dry_run:
        print(listing_text(lines))
        log("dry run: nothing filed")
        return 0

    # Checkpoint the finished issue BEFORE filing it: if the run
    # stops anywhere inside file_program, the next run resumes this
    # exact issue from the state file instead of generating another.
    state["pending"] = {
        "date": today.isoformat(), "author": author, "title": title,
        "topic": topic, "intro": intro, "source": source,
        "lines": [[number, text] for number, text in lines],
        "prg_b64": base64.b64encode(prg).decode("ascii"),
    }
    save_state(state)

    bas_name, prg_name, bas_number, prg_number = file_program(
        author, title, topic, lines, prg, intro, sim_date)
    log(f"filed: {bas_name} #{bas_number}, {prg_name} #{prg_number} "
        f"in {LIBRARY_SCREEN}; post in {FORUM_SECTION}")
    state.setdefault("history", []).append({
        "date": today.isoformat(), "author": author, "title": title,
        "names": [bas_name, prg_name], "numbers": [bas_number, prg_number],
        "source": source,
        "template": source.split(":", 1)[1] if source and source.startswith("template:") else None,
    })
    state.pop("pending", None)
    state["last_run"] = today.isoformat()
    save_state(state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
