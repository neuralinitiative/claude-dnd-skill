"""The display port is configurable through DND_DISPLAY_PORT (default 5001).

Port 5001 used to be hard-coded in the app and in every script that talks to
it, which meant:

- a second display (another campaign, or a test display next to a live one)
  could not run, and a user could not move off 5001 when it was taken;
- anything that ran the real send.py, the test suite included, posted into
  whatever display held 5001. The suite once wrote its test lines into a game
  in progress.

Each test here starts a throwaway display stub on an ephemeral 127.0.0.1 port,
points DND_DISPLAY_PORT at it and runs the script's CLI in this process. While
a test runs, any connection to port 5001 is refused before it leaves the
process, so a script that ignores the variable fails the test instead of
reaching a real display.
"""

from __future__ import annotations

import http.server
import importlib.util
import io
import os
import re
import runpy
import socket
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
DISPLAY = REPO / "skills" / "dnd" / "display"
SCRIPTS = REPO / "skills" / "dnd" / "scripts"
DEFAULT_PORT = 5001


class StubDisplay:
    """A display stand-in on an ephemeral 127.0.0.1 port that records requests."""

    def __init__(self) -> None:
        hits = self.hits = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def _record(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                hits.append((self.command, self.path, self.rfile.read(length)))
                self.send_response(204)
                self.end_headers()

            do_GET = do_POST = _record

            def log_message(self, *args) -> None:
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def paths(self) -> "list[str]":
        return [path for _, path, _ in self.hits]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


_real_connect = socket.socket.connect


class StubbedDisplayTest(unittest.TestCase):
    """Runs each test with a stub display and port 5001 closed to this process."""

    def setUp(self) -> None:
        self.stub = StubDisplay()
        self.addCleanup(self.stub.close)
        self.default_port_attempts = []

        def guarded_connect(sock, address):
            if isinstance(address, tuple) and len(address) >= 2 and address[1] == DEFAULT_PORT:
                self.default_port_attempts.append(address)
                raise ConnectionRefusedError(
                    "test guard: port 5001 may belong to a real display")
            return _real_connect(sock, address)

        patcher = mock.patch.object(socket.socket, "connect", guarded_connect)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_script(self, script: Path, *args: str, env: "dict[str, str]") -> None:
        """Run `python3 <script> <args>` in this process, with `env` added."""
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(sys, "argv", [str(script), *args]), \
                mock.patch.object(sys, "path", [str(script.parent), *sys.path]), \
                mock.patch.object(sys, "stdin", io.StringIO("")), \
                mock.patch.object(sys, "stdout", io.StringIO()), \
                mock.patch.object(sys, "stderr", io.StringIO()):
            try:
                runpy.run_path(str(script), run_name="__main__")
            except SystemExit:
                pass   # the scripts exit non-zero when the display answers oddly


class SendPortTest(StubbedDisplayTest):
    def test_send_posts_to_the_port_in_dnd_display_port(self):
        self.run_script(DISPLAY / "send.py", "--inspiration-spend", "Mira",
                        env={"DND_DISPLAY_PORT": str(self.stub.port)})
        self.assertIn("/stats", self.stub.paths())
        self.assertEqual(self.default_port_attempts, [])


class PushStatsPortTest(StubbedDisplayTest):
    def test_push_stats_posts_to_the_port_in_dnd_display_port(self):
        self.run_script(DISPLAY / "push_stats.py", "--player", "Mira", "--hp", "9", "12",
                        env={"DND_DISPLAY_PORT": str(self.stub.port)})
        self.assertIn("/stats", self.stub.paths())
        self.assertEqual(self.default_port_attempts, [])


class AutorunWaitPortTest(StubbedDisplayTest):
    def run_wait(self, port: str) -> None:
        # A queued player action is already waiting, so the wait returns at once
        # and reports the queue as consumed. Its own runtime dir keeps it away
        # from any real wait loop's session file.
        with tempfile.TemporaryDirectory() as runtime:
            for name, text in ((".input_queue", "Mira: I open the door.\n"),
                               (".token", "test-token")):
                with open(os.path.join(runtime, name), "w", encoding="utf-8") as f:
                    f.write(text)
            self.run_script(DISPLAY / "autorun_wait.py",
                            env={"DND_DISPLAY_PORT": port, "DND_RUNTIME_DIR": runtime})

    def test_consumed_queue_is_reported_to_the_port_in_dnd_display_port(self):
        self.run_wait(str(self.stub.port))
        self.assertIn("/queue/consumed", self.stub.paths())
        self.assertEqual(self.default_port_attempts, [])

    def test_a_bad_port_stops_the_wait_with_the_error(self):
        # Not swallowed by the best-effort POST at the end, where the queue
        # indicator would just never clear.
        with self.assertRaisesRegex(ValueError, "DND_DISPLAY_PORT"):
            self.run_wait("50O1")


class DicePlayerPortTest(StubbedDisplayTest):
    def test_dice_request_goes_to_the_port_in_dnd_display_port(self):
        # The stub returns no request_id, so the script stops right after the
        # request instead of waiting for a phone to roll.
        self.run_script(SCRIPTS / "dice_player.py", "d20+3", "--player", "Mira",
                        env={"DND_DISPLAY_PORT": str(self.stub.port)})
        self.assertIn("/dice-request", self.stub.paths())
        self.assertEqual(self.default_port_attempts, [])


def _load_app(env: "dict[str, str]"):
    """Import dnd-display-app.py fresh under `env`, without starting the server."""
    name = f"_display_port_app_{len(sys.modules)}"
    spec = importlib.util.spec_from_file_location(name, DISPLAY / "dnd-display-app.py")
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, env):
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return mod


class AppPortTest(unittest.TestCase):
    def test_app_serves_on_the_port_in_dnd_display_port(self):
        app = _load_app({"DND_DISPLAY_PORT": "5087"})
        self.assertEqual(app.PORT, 5087)

    def test_app_keeps_port_5001_when_the_variable_is_unset_or_empty(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("DND_DISPLAY_PORT", None)
            self.assertEqual(_load_app({}).PORT, DEFAULT_PORT)
        self.assertEqual(_load_app({"DND_DISPLAY_PORT": " "}).PORT, DEFAULT_PORT)


class NoHardCodedPortTest(unittest.TestCase):
    """The scripts above are tested one by one; this catches the rest (the PTY
    wrapper, the launcher, the TLS helper) and any script added later."""

    def test_no_script_or_launcher_hard_codes_the_display_port(self):
        value = re.compile(r"[:=]\s*5001\b")   # localhost:5001, port=5001
        found = []
        for folder in (DISPLAY, SCRIPTS):
            for path in sorted([*folder.glob("*.py"), *folder.glob("*.sh")]):
                if path == SCRIPTS / "paths.py":   # where the default is defined
                    continue
                text = path.read_text(encoding="utf-8")
                for n, line in enumerate(text.splitlines(), 1):
                    if value.search(line):
                        found.append(f"{path.relative_to(REPO)}:{n}: {line.strip()}")
        self.assertEqual(found, [], "use display_port() / DND_DISPLAY_PORT instead")


class DisplayStatusDocTest(unittest.TestCase):
    def test_display_status_pings_the_configured_port(self):
        # `/dm:dnd display status` is a command the DM runs as written.
        text = (REPO / "skills" / "dnd" / "SKILL-commands.md").read_text(encoding="utf-8")
        start = text.index("## `/dm:dnd display")
        section = text[start:text.find("\n## ", start + 1)]
        self.assertIn("localhost:${DND_DISPLAY_PORT:-5001}/ping", section)


class InvalidPortTest(unittest.TestCase):
    def test_a_value_that_is_not_a_port_is_refused_by_name(self):
        # Never a silent fallback to 5001 (a live game may hold it), and never
        # 0, on which the app would bind a random port no client can find.
        sys.path.insert(0, str(SCRIPTS))
        from paths import display_port
        # Plain ASCII digits only: the shell side (`${DND_DISPLAY_PORT:-5001}` in
        # hand-built URLs) pastes the value as it is, so int()'s extras ("5_002",
        # "+5002", full-width digits) would serve on a port those URLs miss.
        # os.environ is swapped for a plain dict rather than patched in place:
        # under an ASCII locale (the non-UTF-8 CI job) os.environ cannot hold
        # the full-width value at all, and the check under test only reads it.
        for raw in ("abc", "0", "-1", "65536", "50O1", "5_002", "+5002", "５００２"):
            env = {**os.environ, "DND_DISPLAY_PORT": raw}
            with self.subTest(raw=raw), mock.patch.object(os, "environ", env):
                with self.assertRaisesRegex(ValueError, "DND_DISPLAY_PORT"):
                    display_port()


class SuiteIsolationTest(unittest.TestCase):
    """Other tests run tracker.py and calendar.py, which post through send.py
    and push_stats.py. The whole suite points those at a port nothing listens
    on (tests/__init__.py), so no test writes into a running game, whether it
    is on 5001 or on the user's own DND_DISPLAY_PORT."""

    def test_scripts_run_by_the_suite_reach_no_display(self):
        raw = os.environ.get("DND_DISPLAY_PORT", "")
        self.assertRegex(raw, r"^[0-9]+$", "the suite must set DND_DISPLAY_PORT")
        self.assertNotEqual(int(raw), DEFAULT_PORT)
        with socket.socket() as probe:
            probe.settimeout(2)
            self.assertNotEqual(probe.connect_ex(("127.0.0.1", int(raw))), 0,
                                f"something listens on the suite's port {raw}")


def _port_or_error(read_port) -> "int | str":
    try:
        return read_port()
    except ValueError as exc:
        return str(exc)


class FallbackReaderTest(unittest.TestCase):
    """runtime_paths.py keeps the display scripts working when scripts/paths.py
    can't be imported (a missing file, or another module named `paths` first on
    sys.path). Its stand-in must read the port exactly as paths.py does."""

    def test_display_scripts_get_the_same_port_without_paths_py(self):
        with tempfile.TemporaryDirectory() as runtime, \
                mock.patch.dict(os.environ, {"DND_RUNTIME_DIR": runtime}), \
                mock.patch.dict(sys.modules, {"paths": types.ModuleType("paths")}):
            spec = importlib.util.spec_from_file_location(
                "_runtime_paths_without_paths", DISPLAY / "runtime_paths.py")
            fallback = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(fallback)
        sys.path.insert(0, str(SCRIPTS))
        from paths import display_port
        for raw in ("", "5087", " 5087 ", "abc", "0", "65536", "5_002"):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"DND_DISPLAY_PORT": raw}):
                self.assertEqual(_port_or_error(fallback.display_port),
                                 _port_or_error(display_port))


if __name__ == "__main__":
    unittest.main()
