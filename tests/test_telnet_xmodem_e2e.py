"""End-to-end: a real XMODEM download through the real telnet gateway.

The sender unit tests fake the receiver; this test fakes nothing.
It copies the simulator into a scratch tree, seeds one library file
with known bytes, starts telnet_app on a loopback port, registers a
throwaway account over the socket, navigates to the library, and
downloads the file in XMODEM CRC mode. The received bytes must
match the filed original (with only ^Z block padding after them),
and the session must come back to a menu afterwards.

POSIX only: real XMODEM itself is POSIX-only (see
cis_library.xmodem_platform_supported).
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PAYLOAD = bytes((i * 7 + 3) % 256 for i in range(300))
FILE_NUMBER = 4242
PASSWORD = "E2E-PASS-1"

# Content fixtures the simulator loads unconditionally (at import or
# as required data files); everything else boots from defaults.
FIXTURES = (
    "computer_communities.json", "historical_timeline.json",
    "historical_features.json", "timecapsule_packs.json",
    "magazine_issues.json", "reference_databases.json",
    "store_catalog.json", "page_names.json", "screens.json",
    "fake_lines.json", "forums.json", "go_commands.json",
    "poster_words.json", "cb_personalities.json",
)


def _crc16(data):
    """CRC-16/XMODEM, written independently of cis_library's copy."""
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


@unittest.skipUnless(os.name == "posix", "real XMODEM requires a POSIX host")
class TelnetXmodemE2ETests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.tree = Path(self._tmp.name) / "sim"
        self.tree.mkdir()
        for module in REPO.glob("*.py"):
            shutil.copy2(module, self.tree / module.name)
        for fixture in FIXTURES:
            shutil.copy2(REPO / fixture, self.tree / fixture)
        (self.tree / "downloads").mkdir()
        (self.tree / "downloads" / "TEST.PRG").write_bytes(PAYLOAD)
        catalog = {"commodore_library": [{
            "number": FILE_NUMBER, "name": "TEST.PRG", "bytes": len(PAYLOAD),
            "date": "12/18/88", "description": "Gateway end-to-end test program.",
            "downloads": 0, "status": "approved",
            "stored_path": "downloads/TEST.PRG", "version": "1.0",
            "system": "Commodore 64", "instructions": "LOAD and RUN.",
            "history": ["1.0 (12/18/88) - Filed for the gateway test."],
            "reviews": [], "uploader": "SYSOP",
        }]}
        (self.tree / "library_files.json").write_text(json.dumps(catalog), encoding="utf-8")
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        self.port = probe.getsockname()[1]
        probe.close()
        env = {**os.environ, "CIS_TELNET_HOST": "127.0.0.1",
               "CIS_TELNET_PORT": str(self.port), "CIS_LOG_LEVEL": "WARNING"}
        self.gateway = subprocess.Popen(
            [sys.executable, "telnet_app.py"], cwd=self.tree, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=True)
        self.addCleanup(self._stop_gateway)
        self.buf = bytearray()
        self.transcript = bytearray()
        deadline = time.monotonic() + 30
        while True:
            try:
                self.sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.25)
        self.sock.settimeout(0.5)
        self.addCleanup(self.sock.close)

    def _stop_gateway(self):
        # The gateway spawns a session process per connection; kill
        # the whole group so no grandchild keeps the scratch tree
        # busy while it is being cleaned up.
        try:
            os.killpg(self.gateway.pid, 15)
        except OSError:
            pass
        try:
            self.gateway.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(self.gateway.pid, 9)
            except OSError:
                pass

    # -- socket plumbing -------------------------------------------------
    def _pump(self, seconds=0.3):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                chunk = self.sock.recv(65536)
                if not chunk:
                    raise ConnectionError("gateway closed the connection")
                self.buf.extend(chunk)
                self.transcript.extend(chunk)
            except socket.timeout:
                pass

    def _send_line(self, text):
        self.sock.sendall(text.encode("ascii") + b"\r\n")

    def _wait_for(self, needle, timeout=90):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if needle.encode() in self.buf:
                return
            if b"More !" in self.buf:
                del self.buf[: self.buf.index(b"More !") + 6]
                self._send_line("")
                continue
            self._pump(0.4)
        raise TimeoutError(f"never saw {needle!r}; tail: {bytes(self.buf[-300:])!r}")

    def _wait_quiet(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            before = len(self.buf)
            self._pump(0.4)
            if len(self.buf) == before:
                break

    # -- the scripted session --------------------------------------------
    def _register(self):
        end = time.monotonic() + 45
        user_id = None
        while time.monotonic() < end:
            self._pump(0.5)
            text = bytes(self.buf).decode("ascii", "replace")
            if "Your new User ID is" in text:
                start = text.index("Your new User ID is") + len("Your new User ID is")
                user_id = text[start:start + 24].strip().split(".")[0].strip()
            low = text.lower()
            if "password" in low and low.rstrip().endswith((":", "!")):
                self._send_line(PASSWORD)
                self.buf.clear()
            elif user_id and ("menu" in low or "!" in text[-200:]):
                break
        self.assertIsNotNone(user_id, "registration never produced a User ID")

    def _xmodem_receive_crc(self, timeout=120):
        soh, eot, ack, nak = 0x01, 0x04, 0x06, 0x15
        received = bytearray()
        expected = 1
        stream = bytearray()
        deadline = time.monotonic() + timeout
        last_request = 0.0
        started = False
        while time.monotonic() < deadline:
            try:
                chunk = self.sock.recv(65536)
                if chunk:
                    stream.extend(chunk)
                    self.buf.extend(chunk)
                    self.transcript.extend(chunk)
            except socket.timeout:
                pass
            if not started and time.monotonic() - last_request > 2.0:
                self.sock.sendall(b"C")
                last_request = time.monotonic()
            while stream:
                head = stream[0]
                if head == eot:
                    del stream[0]
                    self.sock.sendall(bytes([ack]))
                    self._ack_eot_retries(eot, ack)
                    return bytes(received)
                if head != soh:
                    del stream[0]  # stray byte (banner text, markers); resync
                    continue
                if len(stream) < 133:
                    break  # wait for the rest of the frame
                number, complement = stream[1], stream[2]
                data = bytes(stream[3:131])
                crc = (stream[131] << 8) | stream[132]
                if (number + complement) & 0xFF != 0xFF or _crc16(data) != crc:
                    del stream[0]
                    self.sock.sendall(bytes([nak]))
                    continue
                del stream[:133]
                started = True
                if number == expected:
                    received.extend(data)
                    expected = (expected + 1) % 256
                self.sock.sendall(bytes([ack]))
        raise TimeoutError("xmodem receive timed out")

    def _ack_eot_retries(self, eot, ack, seconds=20):
        """Keep acknowledging EOT retries until the sender stops.

        The sender repeats EOT when its acknowledgement may have
        been lost -- that retry is part of the protocol, and a real
        terminal program answers every EOT it sees. Drainage also
        lands the post-transfer text in the session buffer.
        """
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                return
            self.buf.extend(chunk)
            self.transcript.extend(chunk)
            for _ in range(chunk.count(bytes([eot]))):
                self.sock.sendall(bytes([ack]))
            if b"Transfer" in chunk:
                return

    def test_crc_download_through_the_gateway(self):
        try:
            self._session()
        finally:
            Path("/tmp/e2e-transcript.bin").write_bytes(bytes(self.transcript))

    def _session(self):
        self._wait_for("Press RETURN to accept")
        self._send_line("")
        self._wait_for("TEMPORAL DESTINATION")
        self._send_line("1")
        self._wait_for("Host Name:")
        self._send_line("CIS")
        self._wait_for("User ID")
        self._send_line("NEW")
        self._register()
        self.buf.clear()
        self._send_line("GO C64LIB")
        self._wait_for("File number")
        self._wait_quiet(3.0)
        if b"More !" in bytes(self.buf[-120:]):
            self._send_line("")
            self._wait_quiet(2.0)
        self.buf.clear()
        self._send_line(str(FILE_NUMBER))
        self._wait_for("Protocol:")
        self.buf.clear()
        self._send_line("X")
        self._wait_for("Start your XMODEM receive now")
        self.buf.clear()
        received = self._xmodem_receive_crc()
        self.assertEqual(received[:len(PAYLOAD)], PAYLOAD)
        padding = received[len(PAYLOAD):]
        self.assertTrue(all(byte == 0x1A for byte in padding),
                        f"bad padding: {padding!r}")
        self.assertEqual(len(received) % 128, 0)
        self._wait_for("Transfer complete", timeout=60)
        # The session is back at a menu: ask for the top menu and
        # confirm the service answers.
        self.buf.clear()
        self._send_line("M")
        self._wait_for("!", timeout=30)


if __name__ == "__main__":
    unittest.main()
