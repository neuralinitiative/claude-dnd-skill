"""send.py must not hang on a stdin that never closes (#88).

Claude Code's Bash tool gives scripts a socket for stdin that is neither a
terminal nor ever closed. These tests run the real send.py with such a stdin
(one end of a socketpair, held open) and with a pipe, and time them.

The real send.py posts for real, so every run here is pointed at a stub
display through DND_DISPLAY_PORT. Without that, the runs posted their test
lines into whatever display held port 5001, a game in progress included.
"""

from __future__ import annotations

import http.server
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SEND = REPO / "skills" / "dnd" / "display" / "send.py"
LIMIT = 6.0  # seconds; a hang is the failure, the display being offline is not


class _StubDisplay:
    """Answers every request with 204 on an ephemeral 127.0.0.1 port and keeps
    the paths. The send.py runs below post for real, so they post here rather
    than to a display that may be running a game on the default port."""

    def __init__(self) -> None:
        hits = self.hits = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                hits.append(self.path)
                self.send_response(204)
                self.end_headers()

            def log_message(self, *args) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


_STUB: "_StubDisplay | None" = None


def setUpModule() -> None:
    global _STUB
    _STUB = _StubDisplay()


def tearDownModule() -> None:
    _STUB.server.shutdown()
    _STUB.server.server_close()


def _send(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    """Run the real send.py, pointed at this module's stub display."""
    env = {**os.environ, "DND_DISPLAY_PORT": str(_STUB.server.server_address[1])}
    return subprocess.run(
        [sys.executable, str(SEND), *args], env=env,
        capture_output=True, timeout=LIMIT, encoding="utf-8", errors="replace", **kwargs,
    )


def _run_with_socket_stdin(args: list[str], body: bytes = b"") -> tuple[subprocess.CompletedProcess, float]:
    ours, theirs = socket.socketpair()
    try:
        if body:
            ours.sendall(body)
        start = time.monotonic()
        try:
            proc = _send(args, stdin=theirs)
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


class DisplayIsolationTest(unittest.TestCase):
    def test_sends_land_on_this_modules_stub_not_on_a_running_display(self):
        before = len(_STUB.hits)
        _send(["--inspiration-spend", "Kat"], input="")
        self.assertIn("/stats", _STUB.hits[before:])


class PipeStdinTest(unittest.TestCase):
    def test_heredoc_body_still_flows(self):
        proc = _send(["--npc", "Garrick"], input="Close the door.\n")
        self.assertNotIn("requires a text body", proc.stderr)

    def test_empty_pipe_with_content_flag_aborts(self):
        proc = _send(["--npc", "Garrick"], input="")
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
