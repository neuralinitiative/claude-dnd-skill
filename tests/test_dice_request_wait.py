"""send.py --dice-request --wait hands back the rolls it waited for.

`--wait` blocks until every named character has rolled. It used to report only
that the rolls had arrived ("all rolls received" on stderr), so the DM had to
find the values on the display, although SKILL.md promised the result. A wait
that timed out also left its request open, so a later roll still answered it.

Each test serves the real display app on an ephemeral 127.0.0.1 port, runs
send.py's CLI in this process against it, and rolls through the app's own
/player-input/dice route, as a phone does. While a test runs, any connection to
port 5001 is refused before it leaves the process, so nothing here can reach a
running display.
"""

from __future__ import annotations

import importlib.util
import io
import json
import logging
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from werkzeug.serving import make_server

REPO = Path(__file__).resolve().parent.parent
DISPLAY = REPO / "skills" / "dnd" / "display"
DEFAULT_PORT = 5001


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_real_connect = socket.socket.connect


class FakeClock:
    """send.py's clock, for the tests that reach the --wait timeout. Each sleep
    moves it on at once; `at_limit(request_id)` runs inside the sleep that
    carries it past `limit`, that is, after send.py's last poll."""

    def __init__(self, limit: float = float("inf"), at_limit=None) -> None:
        self.now, self.limit, self.at_limit = 0.0, limit, at_limit
        self.stdout: "io.StringIO | None" = None

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        before, self.now = self.now, self.now + seconds
        if self.at_limit and before < self.limit <= self.now:
            self.at_limit(self.stdout.getvalue().split()[0])


class DiceRequestWaitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _load(DISPLAY / "dnd-display-app.py", "_dice_wait_app_under_test")
        cls.send = _load(DISPLAY / "send.py", "_dice_wait_send_under_test")
        logging.getLogger("werkzeug").setLevel(logging.ERROR)

    def setUp(self) -> None:
        def guarded_connect(sock, address):
            if isinstance(address, tuple) and len(address) >= 2 and address[1] == DEFAULT_PORT:
                raise ConnectionRefusedError("test guard: port 5001 may belong to a real display")
            return _real_connect(sock, address)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patcher in (
            mock.patch.object(socket.socket, "connect", guarded_connect),
            # Rolls land in the feed log; keep it, and the campaign stamp, out
            # of the user's runtime folder. Localhost mode: no token.
            mock.patch.object(self.app, "LOG_FILE", os.path.join(tmp.name, "text_log.json")),
            mock.patch.object(self.app, "CAMP_FILE", os.path.join(tmp.name, ".campaign")),
            mock.patch.object(self.app, "_lan_token", None),
            mock.patch.object(self.send, "TOKEN_FILE", os.path.join(tmp.name, ".token")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        server = make_server("127.0.0.1", 0, self.app.app, threaded=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"
        patcher = mock.patch.object(self.send, "DICE_REQ_URL", f"{self.base}/dice-request")
        patcher.start()
        self.addCleanup(patcher.stop)

    def roll(self, character: str, request_id: str) -> dict:
        """Roll on `character`'s phone, answering `request_id`."""
        body = {"character": character, "spec": "1d20", "modifier": 5,
                "label": "Stealth", "request_id": request_id}
        req = urllib.request.Request(
            f"{self.base}/player-input/dice", data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def status(self, request_id: str) -> dict:
        with urllib.request.urlopen(f"{self.base}/dice-request/{request_id}", timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def cancel(self, request_id: str) -> None:
        req = urllib.request.Request(f"{self.base}/dice-request/{request_id}", method="DELETE")
        urllib.request.urlopen(req, timeout=5).close()

    def run_send(self, *args: str, roll_as: "tuple[str, ...]" = (), phone=None,
                 clock: "FakeClock | None" = None) -> "tuple[int, str, list]":
        """Run send.py's CLI. Once the request id is printed, each name in
        `roll_as` rolls on its phone, or `phone(request_id)` runs, from another
        thread. Returns (exit code, stdout, the rolls)."""
        out, err = io.StringIO(), io.StringIO()
        rolled: list = []

        def phones() -> None:
            deadline = time.time() + 10
            while not out.getvalue().strip() and time.time() < deadline:
                time.sleep(0.02)
            request_id = out.getvalue().split()[0]
            for name in roll_as:
                rolled.append(self.roll(name, request_id))
            if phone:
                phone(request_id)

        thread = threading.Thread(target=phones, daemon=True)
        if roll_as or phone:
            thread.start()
        code = 0
        patches = [mock.patch.object(sys, "argv", ["send.py", *args]),
                   mock.patch.object(sys, "stdin", io.StringIO("")),
                   mock.patch.object(sys, "stdout", out),
                   mock.patch.object(sys, "stderr", err)]
        if clock:
            clock.stdout = out
            patches.append(mock.patch.object(self.send, "time", clock))
        for patcher in patches:
            patcher.start()
        try:
            self.send.main()
        except SystemExit as e:
            code = e.code or 0
        finally:
            for patcher in reversed(patches):
                patcher.stop()
        if roll_as or phone:
            thread.join(10)
        return code, out.getvalue(), rolled

    def test_wait_prints_the_roll_it_waited_for(self):
        code, out, rolled = self.run_send(
            "--dice-request", "--character", "Mira", "--spec", "1d20", "--modifier", "5",
            "--label", "Stealth", "--wait", "--wait-timeout", "10", roll_as=("Mira",))

        self.assertEqual(code, 0)
        results = [json.loads(line) for line in out.splitlines()[1:]]
        self.assertEqual(len(results), 1, out)
        for key in ("character", "spec", "modifier", "advantage", "rolls", "total", "text"):
            self.assertEqual(results[0][key], rolled[0][key], key)

    def test_a_timeout_still_prints_the_rolls_that_came_in(self):
        code, out, rolled = self.run_send(
            "--dice-request", "--character", "Mira,Aldric", "--spec", "1d20", "--modifier", "5",
            "--wait", "--wait-timeout", "2", roll_as=("Mira",))

        self.assertEqual(code, 2)
        results = [json.loads(line) for line in out.splitlines()[1:]]
        self.assertEqual([(r["character"], r["rolls"], r["total"]) for r in results],
                         [(rolled[0]["character"], rolled[0]["rolls"], rolled[0]["total"])])

    def test_a_wait_that_times_out_cancels_the_request(self):
        code, out, _ = self.run_send(
            "--dice-request", "--character", "Mira", "--wait", "--wait-timeout", "1")
        request_id = out.split()[0]

        self.assertEqual(code, 2)
        self.assertEqual(self.status(request_id)["pending"], [])
        # The DM has moved on, so a roll made now no longer answers it.
        self.roll("Mira", request_id)
        self.assertEqual(self.status(request_id)["results"], [])

    def test_a_roll_after_the_last_poll_is_not_lost(self):
        # Mira rolls once send.py has polled for the last time, before it
        # gives up: her roll completed the request, so the wait succeeded.
        rolled: list = []
        clock = FakeClock(limit=5, at_limit=lambda rid: rolled.append(self.roll("Mira", rid)))
        code, out, _ = self.run_send(
            "--dice-request", "--character", "Mira", "--wait", "--wait-timeout", "5", clock=clock)

        self.assertEqual(code, 0)
        self.assertEqual([json.loads(line)["total"] for line in out.splitlines()[1:]],
                         [rolled[0]["total"]])

    def test_a_roll_after_the_last_poll_survives_the_cancel(self):
        # Same, with Aldric still to roll: the request is cancelled, and
        # Mira's roll is handed back all the same.
        rolled: list = []
        clock = FakeClock(limit=5, at_limit=lambda rid: rolled.append(self.roll("Mira", rid)))
        code, out, _ = self.run_send(
            "--dice-request", "--character", "Mira,Aldric", "--wait", "--wait-timeout", "5",
            clock=clock)

        self.assertEqual(code, 2)
        self.assertEqual([json.loads(line)["total"] for line in out.splitlines()[1:]],
                         [rolled[0]["total"]])

    def test_a_request_that_ends_without_the_roll_is_not_a_success(self):
        # Cancelled by another tool, or lost when the display restarted: the
        # display then reports the request complete, with no roll in it.
        code, out, _ = self.run_send(
            "--dice-request", "--character", "Mira", "--wait", "--wait-timeout", "10",
            phone=self.cancel)

        self.assertEqual(code, 2)
        self.assertEqual(out.splitlines()[1:], [])

    def test_the_default_wait_gives_up_before_a_two_minute_command_limit(self):
        # An agent's shell tool commonly stops a command at 120 s (Claude
        # Code's default). A wait still running then is killed before it can
        # cancel its request, so by default it must give up first.
        clock = FakeClock()
        code, out, _ = self.run_send("--dice-request", "--character", "Mira", "--wait", clock=clock)

        self.assertEqual(code, 2)
        self.assertLess(clock.now, 110)
        self.assertEqual(self.status(out.split()[0])["pending"], [])

    def test_the_display_keeps_the_rolls_of_recent_requests_only(self):
        # A finished request's rolls stay readable for a late poll, but a
        # display that runs all evening must not keep every one of them.
        request_ids = []
        for _ in range(self.app._DICE_DONE_KEEP + 1):
            req = urllib.request.Request(
                f"{self.base}/dice-request", data=json.dumps({"characters": ["Mira"]}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=5) as resp:
                request_ids.append(json.loads(resp.read().decode("utf-8"))["request_id"])
            self.roll("Mira", request_ids[-1])

        self.assertEqual(len(self.status(request_ids[-1])["results"]), 1)
        self.assertEqual(self.status(request_ids[0])["results"], [])


class SkillDocTest(unittest.TestCase):
    """SKILL.md tells the DM what `--wait` hands back and what a timeout means."""

    def test_skill_md_describes_the_wait_output_and_the_timeout(self):
        skill = (REPO / "skills" / "dnd" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("one JSON line per roll", skill)
        self.assertIn("cancels the request", skill)
        self.assertIn("exits 2 when a roll is missing", skill)


if __name__ == "__main__":
    unittest.main()
