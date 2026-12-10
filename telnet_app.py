"""Small Telnet-style TCP gateway for period terminal clients.

Hardened for internet exposure:
  * MAX_SESSIONS caps concurrent connections (each one spawns a
    compuserve.py subprocess, so uncapped connections = trivial DoS).
  * MAX_SESSIONS_PER_IP caps concurrent connections from one address,
    so a single client can't crowd out everyone else.
  * IDLE_TIMEOUT disconnects clients that send nothing for a while,
    so abandoned connections can't accumulate forever.
  * MAX_BUFFERED_INPUT drops clients that stream bytes without ever
    sending a line terminator (unbounded input buffers = memory DoS).
"""

import asyncio
import logging
import os
import socket
import sys
import time
import uuid
from contextlib import suppress
from pathlib import Path

import cis_activity
import cis_ntfy


BASE_DIR = Path(__file__).resolve().parent
MAX_LINE = 4096
# A client that never sends a line terminator (or never terminates a
# telnet subnegotiation) must not be able to grow the input buffers
# without bound. No legitimate terminal does this.
MAX_BUFFERED_INPUT = 65536
LOGGER = logging.getLogger("compuserve.telnet")

# Tunables (env-overridable).
MAX_SESSIONS = int(os.environ.get("CIS_TELNET_MAX_SESSIONS", "20"))
MAX_SESSIONS_PER_IP = int(os.environ.get("CIS_TELNET_MAX_SESSIONS_PER_IP", "3"))
IDLE_TIMEOUT = float(os.environ.get("CIS_TELNET_IDLE_TIMEOUT", "900"))  # seconds
# Opt-in per-session protocol trace for troubleshooting (CIS_TELNET_DEBUG=1).
# Logs raw client bytes, line endings, IAC, echo transitions, and markers.
# Password bytes are never logged (masked while echo is suppressed).
TELNET_DEBUG = os.environ.get("CIS_TELNET_DEBUG", "") == "1"

# Created in main() so it binds to the running loop.
SESSION_SLOTS = None

# client_ip -> active session count, for the per-IP cap.
IP_SESSIONS = {}


def strip_telnet_commands(data):
    """Remove telnet IAC negotiation sequences from a byte stream.

    Handles WILL/WONT/DO/DONT, subnegotiations (IAC SB ... IAC SE), and
    escaped IAC IAC. Returns (cleaned, leftover): any trailing incomplete
    sequence is returned as leftover so the caller can prepend it to the
    next chunk instead of mis-parsing it.
    """
    result = bytearray()
    index = 0
    end = len(data)
    while index < end:
        byte = data[index]
        if byte != 255:  # IAC
            result.append(byte)
            index += 1
            continue
        if index + 1 >= end:
            break  # incomplete sequence; wait for more data
        command = data[index + 1]
        if command == 255:  # IAC IAC: escaped literal 255
            result.append(255)
            index += 2
        elif command == 250:  # IAC SB: skip through IAC SE
            term = data.find(b"\xff\xf0", index + 2)
            if term == -1:
                break  # incomplete subnegotiation; wait for more data
            index = term + 2
        elif command in (251, 252, 253, 254):  # WILL/WONT/DO/DONT + option byte
            if index + 2 >= end:
                break  # option byte not here yet; wait for more data
            index += 3
        else:  # other two-byte commands (NOP, DM, BRK, IP, AO, AYT, EC, EL, GA, SE)
            index += 2
    return bytes(result), bytes(data[index:])


def split_telnet_line(buf):
    """Split the first telnet line off buf.

    Telnet clients end lines with CRLF, CR NUL, CR, or LF (RFC 854).
    A CR always terminates the line; a LF or NUL immediately following
    it is consumed as part of the same terminator. Callers pause briefly
    for a CRLF split across reads before calling, so a trailing CR here
    is a genuine bare CR (e.g. a C64 RETURN key) and ends the line at
    once instead of hanging until the next keypress.
    Returns (line, rest); line is None when no terminator is buffered yet.
    """
    for index, byte in enumerate(buf):
        if byte == 0x0D:  # CR
            if index + 1 < len(buf) and buf[index + 1] in (0x0A, 0x00):
                return bytes(buf[:index]), bytes(buf[index + 2:])
            return bytes(buf[:index]), bytes(buf[index + 1:])
        if byte == 0x0A:  # LF
            return bytes(buf[:index]), bytes(buf[index + 1:])
    return None, buf


def _debug_bytes(label, session_id, data, echo_state):
    """Log raw protocol bytes for troubleshooting (CIS_TELNET_DEBUG=1).

    Password bytes are never logged: once the terminal is selected and
    echo is suppressed, only the byte count is shown.
    """
    if not TELNET_DEBUG:
        return
    if echo_state.term_selected and not echo_state.enabled:
        LOGGER.info("telnet_debug session=%s %s <hidden %d bytes>",
                    session_id, label, len(data))
    else:
        LOGGER.info("telnet_debug session=%s %s hex=%s repr=%r",
                    session_id, label, data.hex(), data)


def _petscii_to_ascii(data, is_c64=False):
    """Translate C64 PETSCII input bytes to ASCII.

    In caps-lock/uppercase mode the C64 sends 0xC1-0xDA for A-Z, which
    are invalid UTF-8 and crash the sim's input() decoder. Map them to
    ASCII 0x41-0x5A. Bytes outside that range pass through unchanged;
    non-C64 terminals never send 0xC1-0xDA, so this is safe.

    When is_c64 is True (C64 preset selected), also map 0x41-0x5A
    (which the C64 sends for lowercase a-z) to ASCII 0x61-0x7A, and
    sanitize any other non-ASCII bytes to '?' so the sim's UTF-8
    decoder never chokes on PETSCII graphics/symbols.

    0x8D is PETSCII SHIFT+RETURN: with scroll/shift lock on, a C64
    sends it instead of CR, so map it to CR (2026-12-09: without this,
    every Enter arrived as a literal '?' and page pauses never
    released).
    """
    out = bytearray()
    for byte in data:
        if byte == 0x8D:
            out.append(0x0D)  # PETSCII SHIFT+RETURN (C64 scroll/shift lock) -> CR
        elif 0xC1 <= byte <= 0xDA:
            out.append(byte - 0x80)  # PETSCII 'A'-'Z' -> ASCII 'A'-'Z'
        elif is_c64 and 0x41 <= byte <= 0x5A:
            out.append(byte + 0x20)  # C64 'a'-'z' -> ASCII 'a'-'z'
        elif byte > 0x7F:
            out.append(0x3F)  # '?' — never send invalid UTF-8 to the sim
        else:
            out.append(byte)
    return bytes(out)


async def forward_telnet_input(reader, writer, process, session_id, peer,
                               echo_state=None):
    """Forward client keystrokes to the terminal subprocess, one line at a time.

    Negotiation bytes are stripped from the raw stream before line
    splitting, so they can never swallow the terminator of the user's
    first Enter keypress.

    A chunk ending in CR may be a CRLF/CR NUL split across reads
    (char-at-a-time clients); wait briefly for the rest before
    splitting, so a genuine bare CR (C64 RETURN key) still ends the
    line promptly instead of hanging until the next keypress.

    Keystrokes are echoed back (remote echo) unless echo_state says
    otherwise, so terminals without local echo can see what they type.
    While a password is typed on a negotiating client, one asterisk per
    keystroke is echoed instead; raw-socket clients get no server echo
    at all (their own local echo stays on).

    Returns the reason input forwarding stopped: "idle_timeout",
    "client_closed", "input_flood", or "session_ended".
    """
    echo_state = echo_state or _EchoState()
    raw_buf = b""
    line_buf = b""
    while process.returncode is None:
        try:
            chunk = await asyncio.wait_for(reader.read(1024), timeout=IDLE_TIMEOUT)
        except asyncio.TimeoutError:
            LOGGER.info("terminal idle timeout session=%s client=%s", session_id, peer)
            with suppress(Exception):
                writer.write(b"\r\nIdle too long. Disconnecting. Goodbye!\r\n")
                await writer.drain()
            return "idle_timeout"
        if not chunk:
            return "client_closed"  # client disconnected
        _debug_bytes("recv", session_id, chunk, echo_state)
        if echo_state.raw_mode:
            # XMODEM span: protocol bytes (ACK/NAK) are not lines.
            # Forward them verbatim, ahead of anything the line path
            # buffered before raw mode began (an early NAK can land
            # there in the instant before the output task flips us).
            if line_buf:
                process.stdin.write(line_buf)
                line_buf = b""
            process.stdin.write(chunk)
            await process.stdin.drain()
            continue
        if chunk.endswith(b"\r"):
            # Possible split CRLF/CR NUL: wait briefly for the rest.
            # A true bare CR completes on timeout.
            with suppress(asyncio.TimeoutError):
                extra = await asyncio.wait_for(reader.read(1024), timeout=0.1)
                if extra:
                    _debug_bytes("recv-extra", session_id, extra, echo_state)
                chunk += extra
        raw_buf += chunk
        if b"\xff" in chunk:
            echo_state.saw_iac = True  # client speaks TELNET
        cleaned, raw_buf = strip_telnet_commands(raw_buf)
        is_c64 = echo_state.terminal_preset == "C64"
        cleaned = _petscii_to_ascii(cleaned, is_c64=is_c64)
        if cleaned != chunk:
            _debug_bytes("cleaned", session_id, cleaned, echo_state)
        if cleaned and _gateway_echoes(echo_state):
            writer.write(_echo_bytes(cleaned))
            await writer.drain()
        elif cleaned and _password_masking(echo_state):
            writer.write(_mask_password_bytes(cleaned))
            await writer.drain()
        line_buf += cleaned
        if len(raw_buf) > MAX_BUFFERED_INPUT or len(line_buf) > MAX_BUFFERED_INPUT:
            LOGGER.warning("terminal input flood session=%s client=%s", session_id, peer)
            with suppress(Exception):
                writer.write(b"\r\nInput overflow. Disconnecting.\r\n")
                await writer.drain()
            return "input_flood"
        while True:
            line, line_buf = split_telnet_line(line_buf)
            if line is None:
                break
            # Bare Enter (empty line) still counts as a keypress.
            _debug_bytes("line->sim", session_id, line, echo_state)
            process.stdin.write(line[:MAX_LINE] + b"\n")
            await process.stdin.drain()
    return "session_ended"


async def _input_reason(reader, writer, process, session_id, peer, echo_state):
    """forward_telnet_input's reason, or "client_error" if it dies abruptly.

    An abrupt client drop (connection reset) raises out of the reader instead
    of returning cleanly; map that to a real reason so the activity log never
    shows "unknown".
    """
    try:
        return await forward_telnet_input(reader, writer, process, session_id,
                                          peer, echo_state)
    except Exception:
        LOGGER.exception("input forwarder failed session=%s", session_id)
        return "client_error"


def _peer_ip(peer):
    """Best-effort client IP from an asyncio peername."""
    if isinstance(peer, (tuple, list)) and peer:
        return str(peer[0])
    return None


async def _reject_busy(writer, peer):
    LOGGER.warning("session rejected (server busy) client=%s", peer)
    cis_activity.log_event("session_rejected_busy", client_ip=_peer_ip(peer))
    with suppress(Exception):
        writer.write(b"Sorry, the system is busy. Please try again later.\r\n")
        await writer.drain()
    writer.close()
    with suppress(Exception):
        await writer.wait_closed()


async def _reject_over_ip_limit(writer, peer, client_ip):
    LOGGER.warning("session rejected (per-IP limit) client=%s", peer)
    cis_activity.log_event("session_rejected_per_ip", client_ip=client_ip)
    with suppress(Exception):
        writer.write(b"Too many connections from your address. Please try again later.\r\n")
        await writer.drain()
    writer.close()
    with suppress(Exception):
        await writer.wait_closed()


async def serve_terminal(reader, writer):
    peer = writer.get_extra_info("peername")
    client_ip = _peer_ip(peer)
    if IP_SESSIONS.get(client_ip, 0) >= MAX_SESSIONS_PER_IP:
        await _reject_over_ip_limit(writer, peer, client_ip)
        return
    # Counted before any await, so concurrent connects can't race past the cap.
    IP_SESSIONS[client_ip] = IP_SESSIONS.get(client_ip, 0) + 1
    try:
        try:
            await asyncio.wait_for(SESSION_SLOTS.acquire(), timeout=5)
        except asyncio.TimeoutError:
            await _reject_busy(writer, peer)
            return
        try:
            await _handle_session(reader, writer, peer)
        finally:
            SESSION_SLOTS.release()
    finally:
        remaining = IP_SESSIONS.get(client_ip, 1) - 1
        if remaining <= 0:
            IP_SESSIONS.pop(client_ip, None)
        else:
            IP_SESSIONS[client_ip] = remaining


# Echo-control markers emitted by the sim. Translated here into telnet option
# negotiation so remote clients stop their local echo while a secret is
# typed (like real telnetd). NUL-delimited so they never collide with real
# output; only emitted for remote terminals.
#
# At connect the gateway probes once (see _NEGOTIATION_PROBE) so it learns
# whether the client speaks TELNET: standard clients such as Linux telnet
# answer only when asked, and an unasked client keeps its local echo on --
# a typed password then shows in cleartext on the user's own screen. The
# gateway claims echo (WILL ECHO) only for the span of a password prompt,
# between the sim's ECHO_OFF and ECHO_ON markers, and hands it back
# (WONT ECHO) right after: line-mode clients stop their local echo the
# moment they are told WILL ECHO yet still send whole lines, so claiming
# echo any earlier leaves the user typing blind until Enter (Paul,
# 2026-10-26, first at the startup configuration, then at the temporal
# destination menu).
_ECHO_OFF_MARKER = b"\x00[ECHOOFF]\x00"
_ECHO_ON_MARKER = b"\x00[ECHOON]\x00"
_TERM_SELECTED_MARKER = b"\x00[TERMSELECTED]\x00"
_TERM_SELECTED_PREFIX = b"\x00[TERMSELECTED:"
_TERM_SELECTED_SUFFIX = b"]\x00"
_XMODEM_BEGIN_MARKER = b"\x00[XMODEMBEGIN]\x00"
_XMODEM_END_MARKER = b"\x00[XMODEMEND]\x00"
_IAC_WILL_ECHO = b"\xff\xfb\x01"  # server takes over echo: client, stop echoing
_IAC_WONT_ECHO = b"\xff\xfc\x01"  # server gives echo back: client, echo again
_IAC_DO_TERMINAL_TYPE = b"\xff\xfd\x18"  # client: state your terminal type
_IAC_DO_NAWS = b"\xff\xfd\x1f"  # client: state your window size

# The connect-time negotiation probe. The two DOs exist to make the
# client answer, which is how the gateway learns it negotiates at all
# (echo_state.saw_iac). WILL ECHO is deliberately NOT part of the probe:
# a client told WILL ECHO stops its local echo at once, but line-mode
# clients (GNU telnet) then buffer whole lines before sending anything,
# so the user types the startup configuration blind -- the gateway
# cannot echo keystrokes it has not received. WILL ECHO waits for
# TERM_SELECTED, when the gateway takes echo over (see _EchoTranslator).
# The probe is written immediately after the plain-text notice, so if a
# raw-socket terminal drops over these bytes, the last legible line on
# its screen says what was being attempted. Raw terminals that stay
# connected show a few stray glyphs -- accepted (Paul, 2026-10-26).
_NEGOTIATION_NOTICE = b"Attempting TELNET negotiation...\r\n"
_NEGOTIATION_PROBE = _IAC_DO_TERMINAL_TYPE + _IAC_DO_NAWS


def _coalesce_delay_seconds() -> float:
    """Output coalescing window for sim->client traffic.

    The sim emits text in small pieces and the gateway historically
    wrote each piece to the socket separately, so a client on an
    embedded TCP stack (C64 UltimateTerm) receives a storm of tiny
    packets and resets the connection mid-stream (2026-12-09: sessions
    died 30-60 s in regardless of the sim's inter-line pacing, which
    points at packet rate, not paint speed). Coalescing gathers output
    for up to CIS_COALESCE_MS milliseconds (default 150) or
    CIS_COALESCE_BYTES bytes (default 4096) per socket write, so
    clients receive calm, blocky traffic. 0 disables coalescing.
    """
    try:
        return max(0.0, float(os.environ.get("CIS_COALESCE_MS", "150")) / 1000.0)
    except ValueError:
        return 0.15


def _coalesce_flush_bytes() -> int:
    try:
        return max(1, int(os.environ.get("CIS_COALESCE_BYTES", "4096")))
    except ValueError:
        return 4096


def _ascii_to_petscii(data):
    """Translate ASCII output bytes to C64 PETSCII.

    The C64 in Uppercase/Graphics mode misinterprets ASCII: lowercase
    appears as uppercase, uppercase as graphics. Map ASCII letters to
    their PETSCII equivalents so the C64 displays correctly.
    """
    out = bytearray()
    for byte in data:
        if 0x41 <= byte <= 0x5A:  # 'A'-'Z' -> PETSCII 0xC1-0xDA
            out.append(byte + 0x80)
        elif 0x61 <= byte <= 0x7A:  # 'a'-'z' -> PETSCII 0x41-0x5A
            out.append(byte - 0x20)
        else:
            out.append(byte)
    return bytes(out)


class _EchoState:
    """Whether the gateway echoes client keystrokes back.

    True from connect (so terminals without local echo see what they
    type); the sim's password markers flip it off and on via
    _EchoTranslator. For a negotiating client the gateway claims echo
    (WILL ECHO) only around a password prompt -- server_echo is True
    for exactly that span -- and the client's own local echo covers
    the rest of the session. One instance is shared by a session's
    input and output tasks.
    """

    def __init__(self):
        self.enabled = True
        self.term_selected = False
        self.saw_iac = False  # True if the client sent any TELNET IAC
        self.server_echo = False  # True between WILL ECHO and WONT ECHO
        self.terminal_preset = None  # e.g. "C64" after TERM_SELECTED
        self.raw_mode = False  # True inside an XMODEM transfer span


def _echo_bytes(data):
    """Translate input bytes for remote echo.

    Keystrokes are reflected back so clients without local echo (e.g.
    C64 terminals) see what they type. CR, LF, CRLF, and CR NUL each
    echo as a single CRLF so the cursor lands on a fresh line.
    """
    out = bytearray()
    i = 0
    end = len(data)
    while i < end:
        byte = data[i]
        if byte == 0x0D:  # CR: echo CRLF, swallow one following LF/NUL
            out += b"\r\n"
            if i + 1 < end and data[i + 1] in (0x0A, 0x00):
                i += 1
        elif byte == 0x0A:  # bare LF
            out += b"\r\n"
        else:
            out.append(byte)
        i += 1
    return bytes(out)


def _gateway_echoes(echo_state):
    """Whether the gateway reflects this client's keystrokes back.

    Raw-socket clients have no local echo of their own, so the gateway
    echoes for them whenever echo is enabled. A negotiating client
    keeps its own local echo for the whole session except the span of
    a password prompt, where the gateway claims echo and the masking
    branch below runs instead -- gateway echo there would double every
    line the user types.
    """
    return (echo_state.enabled
            and (not echo_state.saw_iac or echo_state.server_echo))


def _password_masking(echo_state):
    """True while a password is typed on a client that negotiated echo.

    The gateway sent IAC WILL ECHO at this password prompt, so the
    client turned its local echo off and the server owns the display
    until the prompt ends. Raw-socket clients never negotiated, so
    their own local echo stays on and the server must stay silent for
    them rather than double every character.
    """
    return (echo_state.term_selected and not echo_state.enabled
            and echo_state.saw_iac)


def _mask_password_bytes(data):
    """Echo one asterisk per password keystroke.

    The secret itself never goes back over the wire; the typist still gets
    feedback that keystrokes are registering. Line terminators echo
    nothing, so the submitted line break stays hidden too.
    """
    return b"".join(b"*" if byte not in (0x0D, 0x0A) else b""
                    for byte in data)


class _EchoTranslator:
    """Strip echo-control markers from sim output, yielding IAC negotiation.

    Markers can straddle read-chunk boundaries, so a trailing partial marker
    is held back until the next feed(). Call flush() at end of stream.

    TERM_SELECTED (terminal type chosen) only records the choice (and
    the C64 preset); it sends nothing, so the client's local echo stays
    in charge. ECHO_OFF (a password prompt opens) sends WILL ECHO --
    the gateway claims echo -- and clears echo_state.enabled; ECHO_ON
    (the prompt closes) sends WONT ECHO, handing local echo back, and
    sets enabled again. See the marker comment above for why the claim
    spans only the password.
    """

    def __init__(self, echo_state=None):
        self._pending = b""
        self._echo_state = echo_state or _EchoState()
        # Raw XMODEM span: bytes after the BEGIN marker in the chunk
        # that carried it, and a holdback while scanning raw output
        # for the END marker (it can straddle read chunks).
        self.raw_pending = b""
        self.raw_holdback = b""

    def _parse_term_selected(self, data, index):
        """Parse TERM_SELECTED marker at index. Returns (preset, length) or None.

        Handles both legacy '\\x00[TERMSELECTED]\\x00' and new
        '\\x00[TERMSELECTED:PRESET]\\x00' formats.
        """
        # Try new format with preset first
        if data.startswith(_TERM_SELECTED_PREFIX, index):
            # Find the suffix
            suffix_start = data.find(_TERM_SELECTED_SUFFIX, index + len(_TERM_SELECTED_PREFIX))
            if suffix_start == -1:
                return None  # incomplete, wait for more data
            preset = data[index + len(_TERM_SELECTED_PREFIX):suffix_start].decode('ascii', 'ignore')
            length = (suffix_start + len(_TERM_SELECTED_SUFFIX)) - index
            return (preset, length)
        # Legacy format without preset
        if data.startswith(_TERM_SELECTED_MARKER, index):
            return ("", len(_TERM_SELECTED_MARKER))
        return None

    def feed(self, chunk):
        """Return (forward_bytes, iac_bytes) for one chunk of sim output."""
        data = self._pending + chunk
        self._pending = b""
        forward = bytearray()
        iac = bytearray()
        index = 0
        end = len(data)
        while index < end:
            # XMODEM raw span begins: everything before the marker is
            # normal output; everything after it is protocol bytes and
            # must reach the client untranslated.
            if data.startswith(_XMODEM_BEGIN_MARKER, index):
                self._echo_state.raw_mode = True
                self.raw_pending = data[index + len(_XMODEM_BEGIN_MARKER):]
                index = end
                break
            # Check for TERM_SELECTED (with or without preset)
            if data.startswith(_TERM_SELECTED_PREFIX, index) or data.startswith(_TERM_SELECTED_MARKER, index):
                result = self._parse_term_selected(data, index)
                if result is None:
                    # Incomplete marker, wait for more data
                    self._pending = data[index:]
                    break
                preset, length = result
                if TELNET_DEBUG:
                    LOGGER.info("telnet_debug MARKER TERM_SELECTED preset=%s", preset)
                self._echo_state.term_selected = True
                self._echo_state.terminal_preset = preset or None
                index += length
            elif data.startswith(_ECHO_OFF_MARKER, index):
                if TELNET_DEBUG:
                    LOGGER.info("telnet_debug MARKER ECHO_OFF (password start)")
                iac += _IAC_WILL_ECHO
                self._echo_state.server_echo = True
                self._echo_state.enabled = False
                index += len(_ECHO_OFF_MARKER)
            elif data.startswith(_ECHO_ON_MARKER, index):
                if TELNET_DEBUG:
                    LOGGER.info("telnet_debug MARKER ECHO_ON (password end)")
                iac += _IAC_WONT_ECHO
                self._echo_state.server_echo = False
                self._echo_state.enabled = True
                index += len(_ECHO_ON_MARKER)
            elif data[index:index + 1] == b"\x00" and (end - index < len(_TERM_SELECTED_MARKER)
                    or _XMODEM_BEGIN_MARKER.startswith(data[index:])):
                self._pending = data[index:]  # split marker; wait for more
                break
            else:
                forward.append(data[index])
                index += 1
        return bytes(forward), bytes(iac)

    def flush(self):
        """Return any held-back bytes (only a truncated marker can remain)."""
        pending = self._pending + self.raw_pending + self.raw_holdback
        self._pending = b""
        self.raw_pending = b""
        self.raw_holdback = b""
        return pending


def _raw_holdback_len(data):
    """Length of the longest suffix of *data* that is a proper prefix of
    the XMODEM END marker. Only those bytes need holding when the marker
    is not found; any other tail can be forwarded at once. (Holding a
    fixed marker-length tail starved the end of a transfer -- the final
    block's last bytes and the sender's EOT sat in the holdback, one
    byte leaking per EOT retry, until the sender gave up.)"""
    longest = min(len(data), len(_XMODEM_END_MARKER) - 1)
    for size in range(longest, 0, -1):
        if data[-size:] == _XMODEM_END_MARKER[:size]:
            return size
    return 0


async def _handle_session(reader, writer, peer):
    session_id = uuid.uuid4().hex
    client_ip = _peer_ip(peer)
    started = time.monotonic()
    LOGGER.info("terminal connected session=%s client=%s", session_id, peer)
    cis_activity.log_event("session_connected", session_id=session_id, client_ip=client_ip)
    # Disable Nagle's algorithm: interactive keystrokes must not wait for
    # TCP buffering (causes visible typing lag on retro terminals).
    with suppress(Exception):
        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    process = None
    disconnect_reason = "unknown"
    echo_state = _EchoState()
    echo = _EchoTranslator(echo_state)

    # Greet immediately: spawning the sim subprocess (cold Python +
    # imports) can take ~10s, and a client staring at a blank screen
    # that long assumes the connection is dead and hangs up. The
    # negotiation probe goes out in the same write, right after its
    # plain-text notice (see _NEGOTIATION_PROBE): asking at connect is
    # the only way to learn whether this client speaks TELNET, because
    # standard clients answer only when asked.
    with suppress(Exception):
        writer.write(b"\r\nConnecting to CompuServe...\r\n"
                     + _NEGOTIATION_NOTICE + _NEGOTIATION_PROBE)
        await writer.drain()

    process = await asyncio.create_subprocess_exec(
        sys.executable, "-u", str(BASE_DIR / "compuserve.py"),
        cwd=BASE_DIR,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env={
            **os.environ,
            "CIS_REMOTE_TERMINAL": "1",
            "CIS_TRANSPORT": "TELNET",
            "CIS_XMODEM": "1",
            "CIS_SESSION_ID": session_id,
            "CIS_CLIENT_IP": client_ip or "",
            "CIS_ANSI": os.environ.get("CIS_TELNET_ANSI", "1"),
        },
    )

    disconnect_reason = "unknown"
    echo = _EchoTranslator(echo_state)

    # Output coalescing (see _coalesce_delay_seconds): translated sim
    # output accumulates in out_buffer and reaches the socket in blocks
    # of up to coalesce_cap bytes, or after coalesce_delay seconds of
    # sim silence, whichever comes first. Raw XMODEM spans keep the
    # original immediate-write path (already block-sized and ACK-paced);
    # the buffer is flushed before any raw write, so the byte stream's
    # content and order are unchanged. Keystroke echo lives in the
    # input forwarder and is not delayed.
    out_buffer = bytearray()
    coalesce_delay = _coalesce_delay_seconds()
    coalesce_cap = _coalesce_flush_bytes()
    if coalesce_delay <= 0:
        coalesce_cap = 1  # disabled: flush every chunk, as before

    async def flush_out():
        if out_buffer:
            writer.write(bytes(out_buffer))
            out_buffer.clear()
            await writer.drain()

    def emit(data: bytes):
        out_buffer.extend(data)

    async def output():
        while True:
            try:
                if coalesce_delay > 0:
                    chunk = await asyncio.wait_for(
                        process.stdout.read(512), timeout=coalesce_delay)
                else:
                    chunk = await process.stdout.read(512)
            except asyncio.TimeoutError:
                await flush_out()
                continue
            if not chunk:
                break
            if echo_state.raw_mode:
                # Raw XMODEM span: forward bytes verbatim (no CRLF or
                # PETSCII translation) while watching for the END
                # marker, which can straddle chunk boundaries.
                await flush_out()
                data = echo.raw_holdback + chunk
                end_at = data.find(_XMODEM_END_MARKER)
                if end_at == -1:
                    keep = _raw_holdback_len(data)
                    if keep:
                        writer.write(data[:-keep])
                        echo.raw_holdback = data[-keep:]
                    else:
                        writer.write(data)
                        echo.raw_holdback = b""
                    await writer.drain()
                    continue
                if end_at:
                    writer.write(data[:end_at])
                echo.raw_holdback = b""
                echo_state.raw_mode = False
                chunk = data[end_at + len(_XMODEM_END_MARKER):]
                if not chunk:
                    await writer.drain()
                    continue
            forward, iac = echo.feed(chunk)
            if iac:
                if echo_state.saw_iac:
                    # Only negotiate with real TELNET clients; raw-socket
                    # terminals (e.g. C64 UltimateTerm) display IAC bytes
                    # as garbage and may drop the connection.
                    if TELNET_DEBUG:
                        LOGGER.info("telnet_debug session=%s send-iac hex=%s",
                                    session_id, iac.hex())
                    emit(iac)
                elif TELNET_DEBUG:
                    LOGGER.info("telnet_debug session=%s skip-iac (raw client)",
                                session_id)
            if forward:
                # C64 in Uppercase/Graphics mode misreads ASCII; translate
                # to PETSCII so it displays correctly.
                if echo_state.terminal_preset == "C64":
                    forward = _ascii_to_petscii(forward)
                emit(forward.replace(b"\n", b"\r\n"))
            if echo.raw_pending:
                # First protocol bytes of an XMODEM span that shared a
                # chunk with its BEGIN marker: verbatim, untranslated.
                await flush_out()
                writer.write(echo.raw_pending)
                echo.raw_pending = b""
                await writer.drain()
            if len(out_buffer) >= coalesce_cap:
                await flush_out()
        if tail := echo.flush():
            if echo_state.terminal_preset == "C64":
                tail = _ascii_to_petscii(tail)
            emit(tail.replace(b"\n", b"\r\n"))
        await flush_out()

    async def input_lines():
        nonlocal disconnect_reason
        disconnect_reason = await _input_reason(reader, writer, process,
                                               session_id, peer, echo_state)

    output_task = asyncio.create_task(output())
    input_task = asyncio.create_task(input_lines())
    wait_task = asyncio.create_task(process.wait())
    tasks = {output_task, input_task, wait_task}
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    if disconnect_reason == "unknown" and (wait_task in done or process.returncode is not None):
        disconnect_reason = "session_ended"  # sim exited on its own (e.g. failed login)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    if process.returncode is None:
        process.terminate()
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(process.wait(), 2)
        if process.returncode is None:
            process.kill()
    # Report BEFORE closing the writer: an abrupt client reset can make
    # wait_closed() raise, and the session-end record must not be lost
    # with it -- a dropped connection is exactly the case it exists for.
    duration = round(time.monotonic() - started, 1)
    user_id, logout_recorded = _session_end_report(
        session_id, duration, disconnect_reason, client_ip)
    LOGGER.info(
        "terminal disconnected session=%s client=%s reason=%s user=%s "
        "logout_recorded=%s",
        session_id, peer, disconnect_reason, user_id, logout_recorded)
    cis_activity.log_event(
        "session_disconnected",
        session_id=session_id,
        client_ip=client_ip,
        detail={"duration_s": duration, "reason": disconnect_reason,
                "user_id": user_id, "logout_recorded": logout_recorded},
    )
    with suppress(Exception):
        writer.close()
        await writer.wait_closed()


def _session_end_report(session_id, duration_s, reason, client_ip):
    """Reconcile a finished session against the activity log.

    The sim records its own session-ending event ("logout",
    "session_dropped", or "session_ended", with how the session ended
    and what the user did) as it exits -- including on drops, via its
    SIGTERM handler. When no ending event exists, the sim died before
    it could record one (hard kill, crash): say so on ntfy from here,
    because otherwise that ending is silent. Returns (user_id,
    logout_recorded); user_id comes from the session's login event and
    is None for visitors who never logged in (their disconnects are
    logged, never notified). Never raises.
    """
    try:
        events = [e for e in cis_activity.read_events(limit=2000)
                  if e.get("session_id") == session_id]
        login = next((e for e in events if e.get("event") == "login"), None)
        user_id = login.get("user_id") if login else None
        logout_recorded = any(
            e.get("event") in ("logout", "session_dropped", "session_ended")
            for e in events)
        if not logout_recorded and login is not None:
            handle = (login.get("detail") or {}).get("handle") or user_id
            cis_ntfy.send(
                "CompuServe session dropped",
                f"{handle} ({user_id}) disconnected after "
                f"{cis_ntfy.format_duration(duration_s)} -- no logout "
                f"was recorded (gateway reason: {reason})",
                tags=("warning",),
                timeout=3,
            )
        return user_id, logout_recorded
    except Exception:
        return None, False


async def main():
    global SESSION_SLOTS
    SESSION_SLOTS = asyncio.Semaphore(MAX_SESSIONS)
    host = os.environ.get("CIS_TELNET_HOST", "0.0.0.0")
    port = int(os.environ.get("CIS_TELNET_PORT", "2323"))
    server = await asyncio.start_server(serve_terminal, host, port)
    print(f"Classic CompuServe terminal listening on {host}:{port} "
          f"(max_sessions={MAX_SESSIONS} idle_timeout={IDLE_TIMEOUT}s)")
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    logging.basicConfig(
        level=os.environ.get("CIS_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
