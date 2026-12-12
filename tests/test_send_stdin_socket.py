"""send.py must not hang on a stdin that never closes (#88).

Claude Code's Bash tool gives scripts a socket for stdin that is neither a
terminal nor ever closed. These tests run the real send.py with such a stdin
(one end of a socketpair, held open) and with a pipe, and time them.
"""

from __future__ import annotations

import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SEND = REPO / "skills" / "dnd" / "display" / "send.py"
LIMIT = 6.0  # seconds; a hang is the failure, the display being offline is not


def _run_with_socket_stdin(args: list[str], body: bytes = b"") -> tuple[subprocess.CompletedProcess, float]:
    ours, theirs = socket.socketpair()
    try:
        if body:
            ours.sendall(body)
        start = time.monotonic()
        try:
            proc = subprocess.run(
                [sys.executable, str(SEND), *args], stdin=theirs,
                capture_output=True, timeout=LIMIT, encoding="utf-8", errors="replace",
            )
        except subprocess.TimeoutExpired:
            raise AssertionError(f"send.py {' '.join(args)} hung on a socket stdin")
        return proc, time.monotonic() - start
    finally:
        ours.close()  # only after the run: the stdin stays open the whole time
        theirs.close()


@unittest.skipIf(sys.platform == "win32", "a socket cannot be a child's stdin handle on Windows")
class SocketStdinTest(unittest.TestCase):
    def test_bare_award_returns(self):
        for args in (["--xp-award", "Kat:50"], ["--inspiration-spend", "Kat"],
                     ["--milestone-award", "Kat"]):
            proc, took = _run_with_socket_stdin(args)
            self.assertLess(took, LIMIT, args)

    def test_content_flag_without_body_aborts_instead_of_hanging(self):
        proc, _ = _run_with_socket_stdin(["--npc", "Garrick"])
        self.assertEqual(proc.returncode, 2)
        self.assertIn("requires a text body", proc.stderr)

    def test_content_flag_reads_a_body_written_to_the_socket(self):
        proc, _ = _run_with_socket_stdin(["--npc", "Garrick"], b"Close the door.\n")
        self.assertNotIn("requires a text body", proc.stderr)


class PipeStdinTest(unittest.TestCase):
    def test_heredoc_body_still_flows(self):
        proc = subprocess.run(
            [sys.executable, str(SEND), "--npc", "Garrick"], input="Close the door.\n",
            capture_output=True, timeout=LIMIT, encoding="utf-8", errors="replace",
        )
        self.assertNotIn("requires a text body", proc.stderr)

    def test_empty_pipe_with_content_flag_aborts(self):
        proc = subprocess.run(
            [sys.executable, str(SEND), "--npc", "Garrick"], input="",
            capture_output=True, timeout=LIMIT, encoding="utf-8", errors="replace",
        )
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
