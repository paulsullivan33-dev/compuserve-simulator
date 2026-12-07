"""XMODEM sender tests: a scripted receiver on the other end of a pipe.

xmodem_send speaks to sys.stdin.buffer / sys.stdout.buffer, so the
tests substitute fakes: a pipe for the receiver's answers and a
capture buffer for the sender's frames. The receiver plays the
classic checksum-mode script -- NAK to start, ACK each block, ACK
the EOT -- or breaks it on purpose to reach the failure outcomes.
"""

import os
import sys
import threading
import time
import unittest
from unittest.mock import patch

import cis_library

_SOH = 0x01
_EOT = 0x04
_ACK = 0x06
_NAK = 0x15
_CAN = 0x18


class _FakeIn:
    def __init__(self, fd):
        self._fd = fd

    def fileno(self):
        return self._fd

    def read1(self, size):
        return os.read(self._fd, size)


class _FakeBuffer:
    def __init__(self):
        self.data = bytearray()

    def write(self, chunk):
        self.data.extend(chunk)
        return len(chunk)

    def flush(self):
        pass


class _FakeStream:
    def __init__(self, buffer):
        self.buffer = buffer

    def flush(self):
        pass


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


@unittest.skipUnless(os.name == "posix",
                     "the XMODEM sender waits on a pipe with select(), which is POSIX-only")
class XmodemSendTests(unittest.TestCase):
    def _start(self, payload):
        read_fd, write_fd = os.pipe()
        out = _FakeBuffer()
        result = {}

        def run():
            result['outcome'] = cis_library.xmodem_send(payload)

        thread = threading.Thread(target=run, daemon=True)
        patchers = [
            patch.object(sys, 'stdin', _FakeStream(_FakeIn(read_fd))),
            patch.object(sys, 'stdout', _FakeStream(out)),
        ]
        for patcher in patchers:
            patcher.start()
        thread.start()
        return write_fd, out, thread, result, patchers

    def _finish(self, write_fd, thread, patchers):
        thread.join(timeout=10)
        os.close(write_fd)
        for patcher in patchers:
            patcher.stop()
        self.assertFalse(thread.is_alive())

    def test_complete_transfer_delivers_the_payload(self):
        payload = b'HELLO C64 ' * 20  # 200 bytes: two blocks, second padded
        write_fd, out, thread, result, patchers = self._start(payload)
        begin = cis_library.XMODEM_BEGIN_MARKER
        self.assertTrue(_wait_for(lambda: begin in bytes(out.data)))
        os.write(write_fd, bytes([_NAK]))
        received = bytearray()
        cursor = len(begin)
        for number in (1, 2):
            self.assertTrue(_wait_for(lambda: len(out.data) >= cursor + 132))
            frame = bytes(out.data[cursor:cursor + 132])
            cursor += 132
            self.assertEqual(frame[0], _SOH)
            self.assertEqual(frame[1], number)
            self.assertEqual(frame[2], 255 - number)
            self.assertEqual(frame[131], sum(frame[3:131]) & 0xFF)
            received.extend(frame[3:131])
            os.write(write_fd, bytes([_ACK]))
        self.assertTrue(_wait_for(lambda: len(out.data) > cursor and out.data[cursor] == _EOT))
        os.write(write_fd, bytes([_ACK]))
        self._finish(write_fd, thread, patchers)
        self.assertEqual(result.get('outcome'), 'complete')
        self.assertEqual(bytes(received[:len(payload)]), payload)
        self.assertEqual(bytes(received[len(payload):]), b'\x1a' * (len(received) - len(payload)))

    def test_cancel_before_the_first_block_is_not_started(self):
        write_fd, out, thread, result, patchers = self._start(b'DATA' * 10)
        begin = cis_library.XMODEM_BEGIN_MARKER
        self.assertTrue(_wait_for(lambda: begin in bytes(out.data)))
        os.write(write_fd, bytes([_CAN]))
        self._finish(write_fd, thread, patchers)
        self.assertEqual(result.get('outcome'), 'not_started')
        self.assertNotIn(bytes([_SOH]), bytes(out.data))

    def test_cancel_mid_transfer_is_aborted(self):
        write_fd, out, thread, result, patchers = self._start(b'DATA' * 10)
        begin = cis_library.XMODEM_BEGIN_MARKER
        self.assertTrue(_wait_for(lambda: begin in bytes(out.data)))
        os.write(write_fd, bytes([_NAK]))
        self.assertTrue(_wait_for(lambda: len(out.data) >= len(begin) + 132))
        os.write(write_fd, bytes([_CAN]))
        self._finish(write_fd, thread, patchers)
        self.assertEqual(result.get('outcome'), 'aborted')

    def test_payload_containing_the_end_marker_is_refused_up_front(self):
        payload = b'before' + cis_library.XMODEM_END_MARKER + b'after'
        self.assertEqual(cis_library.xmodem_send(payload), 'not_started')


class XmodemAvailabilityTests(unittest.TestCase):
    def test_availability_requires_a_posix_host(self):
        env = {'CIS_TRANSPORT': 'TELNET', 'CIS_XMODEM': '1', 'CIS_WEB_TERMINAL': ''}
        with patch.dict(os.environ, env):
            with patch.object(cis_library, 'xmodem_platform_supported', return_value=True):
                self.assertTrue(cis_library.xmodem_available())
            with patch.object(cis_library, 'xmodem_platform_supported', return_value=False):
                self.assertFalse(cis_library.xmodem_available())


if __name__ == '__main__':
    unittest.main()
