"""Library file transfer persistence helpers."""

import os
import select
import sys
import time
from contextlib import suppress

import cis_communities
import cis_hardware
from cis_web_files import offer_download
from pathlib import Path


GENERATED_DOCUMENTS = {
    "IRQNOTE.TXT": """IBM PC INTERRUPT REQUEST NOTES - DECEMBER 1988

IRQ 3  COM2 or COM4
IRQ 4  COM1 or COM3
IRQ 5  Often available on PC/XT systems
IRQ 6  Floppy disk controller
IRQ 7  Parallel printer adapter

Two devices normally should not share an interrupt. Consult the adapter manual before changing jumpers.
""",
    "MODEMREF.TXT": """HAYES-COMPATIBLE MODEM COMMAND SUMMARY

ATZ       Reset modem
ATDT      Dial using touch tones
ATDP      Dial using pulses
ATH       Hang up
ATS0=1    Answer after one ring
AT&F      Recall factory configuration when supported

Command availability varies by manufacturer. Keep the modem manual nearby.
""",
    "MEMORY.TXT": """DOS MEMORY NOTES

Conventional memory occupies the first 640K address space. Device drivers and resident programs reduce the memory available to applications. CONFIG.SYS and AUTOEXEC.BAT should load only required software. Expanded memory requires a compatible board and manager.
""",
    "RS232.TXT": """RS-232 QUICK REFERENCE

Pin 2 Transmitted Data   Pin 3 Received Data
Pin 4 Request To Send    Pin 5 Clear To Send
Pin 6 Data Set Ready     Pin 7 Signal Ground
Pin 8 Carrier Detect     Pin 20 Data Terminal Ready

Verify whether equipment is wired as DTE or DCE before selecting a cable.
""",
    "CONFIG.TXT": """CONFIG.SYS NOTES

FILES=20 increases the number of simultaneously open files.
BUFFERS=20 reserves disk buffers.
DEVICE= loads a device driver during startup.

Make one change at a time and keep a bootable system diskette nearby.
""",
    "AUTOEXEC.TXT": """AUTOEXEC.BAT NOTES

PATH selects directories searched for commands. PROMPT $P$G displays the current drive and directory. MODE configures communications and display devices. Avoid unnecessary resident programs when an application requires additional conventional memory.
""",
    "VGAINFO.TXT": """VGA DISPLAY NOTES

The Video Graphics Array introduced with IBM PS/2 systems supports 640 by 480 monochrome graphics and 320 by 200 graphics with 256 colors from a larger palette. Software and monitor compatibility should be verified before purchase.
""",
    "EMSNOTE.TXT": """EXPANDED MEMORY NOTES

LIM EMS uses a page frame in upper memory to map portions of expanded memory into the processor address space. Applications must explicitly support EMS. Board switches and the memory manager must agree on the selected addresses.
""",
    "TERM10.TXT": """TERMLINK 1.0 SHAREWARE RELEASE NOTES

Terminal capture and dialing-directory demonstration. Known issue: systems using COM2
may conflict with another adapter assigned to IRQ3. Record current settings before use.
This simulated text package contains no executable software.
""",
    "TERM11.TXT": """TERMLINK 1.1 CORRECTED SHAREWARE RELEASE NOTES

Adds explicit COM1/COM2 selection, startup conflict warnings, and expanded modem setup
notes. Thanks to IBM Hardware Forum testers. This simulated text package contains no
executable software.
""",
}


def download_bytes(app, file):
    """Prepare the exact payload before enforcing capacity and transfer time."""
    stored_path = file.get("stored_path")
    community_content = cis_communities.download_content(file)
    if stored_path:
        source = (app.BASE_DIR / stored_path).resolve()
        if not source.is_relative_to(app.BASE_DIR.resolve()):
            raise ValueError('Stored library file is outside the data directory.')
        if source.exists():
            return source.read_bytes()
    if community_content is not None:
        return community_content.encode('ascii')
    if file["name"] in GENERATED_DOCUMENTS:
        return GENERATED_DOCUMENTS[file["name"]].encode('ascii', errors='replace')
    if 'text_content' in file:
        return file['text_content'].encode('utf-8')
    # No stored file, community content, generated document or text:
    # the entry points at nothing real. Report it unavailable instead
    # of fabricating a same-sized payload of header text and ^Z
    # padding, which is what this fallback used to return (Paul's
    # library ruling, 2026-12-06: phantom files must not be served).
    raise ValueError(f'Library file {file["name"]} is unavailable on this system.')


def emit_payload(app, payload):
    """Write a downloaded file's bytes to standard output, verbatim.

    A remote user captures the file in their terminal program, the way
    a period download actually arrived; nothing is stored on the host
    for a console or TELNET session (Paul, 2026-10-26). Bypasses
    ansi_scroll on purpose: no scroll delay and no page pause may
    interleave with the file's contents.
    """
    with suppress(Exception):
        sys.stdout.flush()
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(payload)
        buffer.flush()
    else:
        sys.stdout.write(payload.decode("utf-8", errors="replace"))
        sys.stdout.flush()


# --- Real XMODEM transfer (telnet sessions only) ------------------------------
#
# The library menu has always offered "X (XMODEM)", but historically the
# payload was simply dumped to the terminal for capture -- no handshake,
# no block framing -- so a real terminal program's XMODEM receive could
# not take it. xmodem_send() speaks the genuine protocol (128-byte
# blocks, checksum or CRC-16 as the receiver requests) over the raw
# session streams. The telnet gateway frames the raw span with the
# XMODEM_BEGIN / XMODEM_END markers below: between them it forwards
# bytes verbatim in both directions (no CRLF or PETSCII translation,
# no line buffering). The gateway advertises support by setting
# CIS_XMODEM=1 in the session environment; without it (web terminal,
# local console, older gateway) the menu keeps the simulated transfer.

XMODEM_BEGIN_MARKER = b"\x00[XMODEMBEGIN]\x00"
XMODEM_END_MARKER = b"\x00[XMODEMEND]\x00"

_SOH = 0x01
_EOT = 0x04
_ACK = 0x06
_NAK = 0x15
_CAN = 0x18
_CRC_REQUEST = 0x43  # 'C'


def xmodem_platform_supported():
    """Only POSIX hosts can carry the real protocol: the sender
    waits on the session pipes with select(), and on Windows
    select() accepts sockets only. A Windows-hosted gateway's
    sessions use the simulated transfer instead."""
    return os.name == "posix"


def xmodem_available():
    """True when this session can carry a real XMODEM transfer."""
    return (os.environ.get("CIS_TRANSPORT") == "TELNET"
            and os.environ.get("CIS_XMODEM") == "1"
            and os.environ.get("CIS_WEB_TERMINAL") != "1"
            and xmodem_platform_supported())


def _xmodem_crc16(data):
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000                 else (crc << 1) & 0xFFFF
    return crc


def xmodem_send(payload):
    """Send payload with the XMODEM protocol over the session streams.

    Returns "complete" only when the receiver acknowledged the final
    EOT, "not_started" when the receiver never began (no handshake
    answer, or a cancel before the first block), and "aborted" when a
    transfer that had begun stopped partway. The distinction matters
    to the member: "not_started" means nothing was sent at all.
    The caller must already have printed its "start your receive"
    prompt through the normal text path. Emits XMODEM_END_MARKER on
    every exit path so the gateway always leaves raw mode.
    """
    if XMODEM_END_MARKER in payload:
        return "not_started"
    out = sys.stdout.buffer
    raw_in = sys.stdin.buffer
    fd = raw_in.fileno()
    buffered = bytearray()

    def read_byte(timeout):
        deadline = time.monotonic() + timeout
        while True:
            if buffered:
                return buffered.pop(0)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                return None
            chunk = raw_in.read1(256)
            if not chunk:
                return None
            buffered.extend(chunk)

    with suppress(Exception):
        sys.stdout.flush()
    out.write(XMODEM_BEGIN_MARKER)
    out.flush()
    try:
        # Handshake: the receiver asks for checksum mode with NAK or
        # CRC mode with 'C'. Give the member time to start the receive
        # on their terminal after reading the prompt.
        mode = None
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            byte = read_byte(max(1.0, deadline - time.monotonic()))
            if byte == _NAK:
                mode = "checksum"
                break
            if byte == _CRC_REQUEST:
                mode = "crc"
                break
            if byte == _CAN:
                return "not_started"
        if mode is None:
            return "not_started"

        padded = payload + b"\x1a" * ((-len(payload)) % 128)
        blocks = [padded[i:i + 128] for i in range(0, len(padded), 128)]
        for index, block in enumerate(blocks):
            number = (index + 1) % 256
            if mode == "crc":
                crc = _xmodem_crc16(block)
                frame = bytes([_SOH, number, 255 - number]) + block \
                    + bytes([crc >> 8, crc & 0xFF])
            else:
                frame = bytes([_SOH, number, 255 - number]) + block \
                    + bytes([sum(block) & 0xFF])
            for _attempt in range(10):
                out.write(frame)
                out.flush()
                response = None
                wait_until = time.monotonic() + 10
                while time.monotonic() < wait_until:
                    byte = read_byte(max(0.5, wait_until - time.monotonic()))
                    if byte in (_ACK, _NAK, _CAN):
                        response = byte
                        break
                if response == _ACK:
                    break
                if response == _CAN:
                    return "aborted"
            else:
                return "aborted"

        for _attempt in range(10):
            out.write(bytes([_EOT]))
            out.flush()
            response = None
            wait_until = time.monotonic() + 10
            while time.monotonic() < wait_until:
                byte = read_byte(max(0.5, wait_until - time.monotonic()))
                if byte in (_ACK, _NAK, _CAN):
                    response = byte
                    break
            if response == _ACK:
                return "complete"
            if response == _CAN:
                return "aborted"
        return "aborted"
    finally:
        with suppress(Exception):
            out.write(XMODEM_END_MARKER)
            out.flush()


def _web_export_staging(app, file, payload):
    """Stage a host copy for the web launcher's download queue, or None.

    Only a web session needs a file on the host at all -- offer_download
    publishes from this staging copy, under the same environment gate
    it checks itself. Console and TELNET sessions get the payload on
    standard output instead (emit_payload).
    """
    if os.environ.get('CIS_WEB_TERMINAL') != '1' or not os.environ.get('CIS_WEB_EXPORT_DIR'):
        return None
    download_dir = app.BASE_DIR / 'downloads'
    download_dir.mkdir(exist_ok=True)
    destination = download_dir / Path(file['name']).name
    destination.write_bytes(payload)
    return destination


def deliver_document(app, name, payload):
    """Deliver a document the sim generated for the member.

    Statements, research packets, itineraries, command cards,
    magazine issues and the like stream to standard output for the
    member's terminal program to capture, exactly like a library
    download (Paul, 2026-10-26); the host's downloads folder only
    stages a web session's browser copy. Returns the payload.
    """
    staged = _web_export_staging(app, {"name": name}, payload)
    if staged is not None:
        offer_download(staged)
    emit_payload(app, payload)
    return payload


def materialize_download(app, file, protocol, payload=None):
    """Deliver a library file: bookkeeping, then the payload itself.

    Returns the payload bytes; the caller streams them to standard
    output with emit_payload so the user's terminal program can
    capture the file. A caller that already transmitted the exact
    bytes itself (the XMODEM path) passes them as payload, so the
    ledger books what was actually sent rather than a second read
    of the file. The simulated machine's storage ledger, the
    download counters, and the activity record are kept exactly as
    before -- only the host-side file copy is gone (a web session
    still stages one for its browser download queue).
    """
    if payload is None:
        payload = download_bytes(app, file)
    staged = []

    def stage():
        destination = _web_export_staging(app, file, payload)
        if destination is not None:
            staged.append(destination)

    plan = cis_hardware.record_download(app, file, len(payload), protocol,
                                        writer=stage)
    if plan.get('error'):
        raise ValueError(plan['error'])
    file['bytes'] = len(payload)
    file["downloads"] += 1
    if file.get('public_id'):
        def update(data):
            for record in data.get('communications', {}).get('public_files', []):
                if record['public_id'] == file['public_id']:
                    record['downloads'] += 1
        app.update_json_atomic('dynamic_state.json', {}, update)
    else:
        app.save_json_atomic("library_files.json", app.library_files)
    if getattr(app, "current_user_id", None):
        app.cis_dynamic.record_activity(app, app.current_user_id, "LIBRARY", f'Downloaded {file["name"]} using {protocol}.', {"number": file["number"], "protocol": protocol})
    if staged:
        offer_download(staged[0])
    return payload
