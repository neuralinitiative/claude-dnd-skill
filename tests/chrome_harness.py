"""Headless Chrome for the display's browser tests, driven over DevTools.

Shared by every test file that checks the display in a real browser, so a fix
to starting or closing Chrome lands once:

- `Chrome` starts a headless browser with a throwaway profile, and `close()`
  quits it and deletes the profile. `Chrome.new_page()` opens a tab, a `Page`,
  which evaluates JavaScript and waits for the page to get somewhere.
- `load_display_app()` loads the display app with its runtime files in a
  folder of the test's own, and `AppServer` serves it on a free local port.

Standard library only: Chrome is driven over its DevTools WebSocket, which
works on Linux, macOS and Windows. Tests that use it skip when no Chrome or
Chromium is found (set CHROME_BIN to a browser the search below misses), or
when the one found does not start.

The file name does not start with `test_`, so pytest and unittest discovery
import it only through the test files that use it.
"""
from __future__ import annotations

import atexit
import base64
import contextlib
import importlib.util
import itertools
import json
import os
import pathlib
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

DISPLAY = pathlib.Path(__file__).resolve().parent.parent / "skills" / "dnd" / "display"

#: The display's web fonts, the only requests its pages make off the machine.
WEB_FONTS = ["*fonts.googleapis.com*", "*fonts.gstatic.com*"]

#: For browser tests that have never run on a Windows runner: three drove
#: Chrome over a pipe Windows lacks, and one did not look where Windows
#: installs Chrome. This harness works there (test_desktop_layout runs on
#: Windows); drop the skip once they pass on a Windows runner.
untried_on_windows = unittest.skipIf(sys.platform == "win32", "not run on Windows yet")


def find_chrome() -> "str | None":
    """The browser to drive: CHROME_BIN (or CHROME_PATH) if it names a file,
    else the first Chrome or Chromium on PATH or in its usual install place."""
    for var in ("CHROME_BIN", "CHROME_PATH"):
        path = os.environ.get(var, "").strip()
        if path and os.path.isfile(path):
            return path
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
    ]
    for var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(var)
        if base:
            candidates.append(os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"))
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


#: The browser found when the tests were loaded, or None.
CHROME = find_chrome()


class _WebSocket:
    """Just enough RFC 6455 for the DevTools protocol: masked text frames out,
    unmasked (possibly fragmented) frames in."""

    def __init__(self, port: int, path: str) -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=60)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        self.sock.sendall((
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise OSError("DevTools closed the connection during the handshake")
            buf += chunk
        head, self.buf = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise OSError("DevTools refused the WebSocket: " + head.decode("latin-1"))

    def _read(self, n: int) -> bytes:
        parts = [self.buf]
        have = len(self.buf)
        while have < n:
            chunk = self.sock.recv(1 << 20)
            if not chunk:
                raise OSError("DevTools connection closed")
            parts.append(chunk)
            have += len(chunk)
        data = b"".join(parts)
        self.buf = data[n:]
        return data[:n]

    def send(self, text: str) -> None:
        data = text.encode("utf-8")
        n = len(data)
        if n < 126:
            head = struct.pack(">BB", 0x81, 0x80 | n)
        elif n < 65536:
            head = struct.pack(">BBH", 0x81, 0x80 | 126, n)
        else:
            head = struct.pack(">BBQ", 0x81, 0x80 | 127, n)
        mask = os.urandom(4)
        key = int.from_bytes((mask * (n // 4 + 1))[:n], "big")
        body = (int.from_bytes(data, "big") ^ key).to_bytes(n, "big") if n else b""
        self.sock.sendall(head + mask + body)

    def recv(self) -> str:
        message = b""
        while True:
            b0, b1 = self._read(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            if b1 & 0x80:
                self._read(4)          # servers don't mask; skip a key if one is sent
            payload = self._read(n)
            opcode = b0 & 0x0F
            if opcode == 0x8:
                raise OSError("DevTools closed the WebSocket")
            if opcode in (0x9, 0xA):   # ping / pong: control frames, not data
                continue
            message += payload
            if b0 & 0x80:
                return message.decode("utf-8")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class DevToolsError(RuntimeError):
    """Chrome answered a DevTools command with an error."""


class PageError(AssertionError):
    """The page's JavaScript threw."""


class _NoBrowser(Exception):
    """There is no browser to run: it cannot be executed, or it never opens
    DevTools."""


class Chrome:
    """A headless Chrome with a throwaway profile and one tab, `page`.

    Without a browser to run (the binary cannot be executed, or it never
    opens DevTools) this raises unittest.SkipTest, so a test using it skips.
    A browser that opens DevTools but then cannot be driven fails the test
    instead: skipping would leave CI green with no browser test run.
    Close it with close(); one still open is closed when the tests exit.
    """

    def __init__(self, binary: "str | None" = None) -> None:
        binary = binary or CHROME
        # A Chrome helper still exiting can leave a file in the profile: that
        # must not fail the run.
        self._profile = tempfile.TemporaryDirectory(prefix="dnd-chrome-", ignore_cleanup_errors=True)
        self._closed = False
        self._ws: "_WebSocket | None" = None
        self._proc: "subprocess.Popen | None" = None
        self._id = 0
        # A test class whose setup fails after this never runs its
        # tearDownClass, and a Chrome on a DevTools port outlives the tests.
        # Registered after the profile, so it runs before the profile's own
        # cleanup at exit.
        atexit.register(self.close)
        try:
            self._start(binary)
        except _NoBrowser as e:
            self.close()
            raise unittest.SkipTest(f"Chrome at {binary} did not start: {e}") from e
        except BaseException:
            self.close()
            raise

    def _start(self, binary: "str | None") -> None:
        if not binary:
            raise _NoBrowser("no Chrome or Chromium found (set CHROME_BIN)")
        try:
            self._proc = self._launch(binary)
            address = self._devtools_address()
        except OSError as e:
            raise _NoBrowser(e) from e
        self._ws = _WebSocket(*address)
        # A browser that starts but cannot render dies on its first page, so
        # open one now. It stays open for a test that needs only one tab.
        self.page = self.new_page()
        self.page.js("1")

    def _launch(self, binary: str) -> subprocess.Popen:
        return subprocess.Popen(
            [binary, "--headless=new", "--remote-debugging-port=0",
             f"--user-data-dir={self._profile.name}", "--no-first-run",
             "--no-default-browser-check", "--disable-gpu", "--disable-extensions",
             "--disable-background-networking", "--disable-component-update", "--disable-sync",
             "--disable-breakpad",        # no crash handler to outlive the browser
             "--disable-dev-shm-usage", "--mute-audio", "--hide-scrollbars",
             "--window-size=1440,900",
             # Timers and rendering keep their pace in a tab the browser thinks
             # is in the background, as a page opened next to another one is.
             "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
             "--disable-backgrounding-occluded-windows",
             # Chrome's own sandbox cannot start inside another one: a CI
             # container without user namespaces, or a sandboxed shell.
             "--no-sandbox",
             # The cookie store's key would come from the macOS keychain or a
             # Linux keyring: a prompt nobody answers stalls every request.
             "--use-mock-keychain", "--password-store=basic",
             "about:blank"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def send(self, method: str, params: "dict | None" = None, session: "str | None" = None,
             timeout: float = 60) -> dict:
        """Send one DevTools command (to a page when `session` is given) and
        return its result. Events that arrive meanwhile are skipped."""
        self._id += 1
        msg_id = self._id
        msg = {"id": msg_id, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        self._ws.send(json.dumps(msg))
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"Chrome did not answer {method}")
            self._ws.sock.settimeout(left)
            reply = json.loads(self._ws.recv())
            if reply.get("id") == msg_id:
                if "error" in reply:
                    raise DevToolsError(f"{method}: {reply['error']}")
                return reply.get("result", {})

    def new_page(self) -> "Page":
        """Open a blank tab and attach to it."""
        target = self.send("Target.createTarget", {"url": "about:blank"})["targetId"]
        session = self.send("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
        page = Page(self, target, session)
        page.send("Page.enable")
        return page

    def _devtools_address(self) -> "tuple[int, str]":
        """Chrome writes the port it chose and the browser's WebSocket path
        into the profile once DevTools is listening."""
        port_file = os.path.join(self._profile.name, "DevToolsActivePort")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if os.path.exists(port_file):
                with open(port_file, encoding="utf-8") as f:
                    lines = f.read().split()
                if len(lines) >= 2:
                    return int(lines[0]), lines[1]
            if self._proc.poll() is not None:
                raise OSError(f"it exited with code {self._proc.returncode}")
            time.sleep(0.05)
        raise OSError("DevTools did not open within 30 s")

    def close(self) -> None:
        """Quit Chrome and delete its profile. Safe to call twice.

        Chrome is asked to quit and waited for. Killing it at once left its
        helpers writing into the profile while it was deleted ("Directory not
        empty"), so it is killed only if it does not go.
        """
        if self._closed:
            return
        self._closed = True
        atexit.unregister(self.close)
        try:
            if self._ws:
                try:
                    self.send("Browser.close", timeout=5)
                except Exception:
                    pass                  # it may drop the connection before it answers
                self._ws.close()
        finally:
            if self._proc:
                try:
                    self._proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait(timeout=10)
            self._profile.cleanup()
            # A helper still exiting may hold a file in it a moment longer.
            deadline = time.monotonic() + 5
            while os.path.exists(self._profile.name) and time.monotonic() < deadline:
                time.sleep(0.1)
                self._profile.cleanup()


class Page:
    """One tab of a Chrome, driven over its own DevTools session."""

    def __init__(self, chrome: Chrome, target: str, session: str) -> None:
        self.chrome = chrome
        self.target = target
        self.session = session

    def send(self, method: str, **params) -> dict:
        """Send one DevTools command to this page."""
        return self.chrome.send(method, params, session=self.session)

    def js(self, expression: str):
        """Evaluate `expression` in the page, awaiting a promise, and return
        its value. Raises PageError if it throws."""
        res = self.send("Runtime.evaluate", expression=expression,
                        awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in res:
            details = res["exceptionDetails"]
            raise PageError(details.get("exception", {}).get("description") or json.dumps(details)[:2000])
        return res["result"].get("value")

    def wait_for(self, expression: str, timeout: float = 20.0):
        """Evaluate `expression` until it is truthy and return its value.
        A page still loading may throw meanwhile; that counts as not yet."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                value = self.js(expression)
            except (PageError, DevToolsError):
                value = None
            if value:
                return value
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out waiting for: {expression}")
            time.sleep(0.05)

    def navigate(self, url: str) -> None:
        self.send("Page.navigate", url=url)

    def viewport(self, width: int, height: int, mobile: bool = False) -> None:
        self.send("Emulation.setDeviceMetricsOverride", width=width, height=height,
                  deviceScaleFactor=1, mobile=mobile)

    def before_each_load(self, source: str) -> None:
        """Run `source` in every document this page loads, before its own scripts."""
        self.send("Page.addScriptToEvaluateOnNewDocument", source=source)

    def block_urls(self, patterns: list) -> None:
        """Fail requests matching any of `patterns` (WEB_FONTS keeps a page
        offline); an empty list lifts the block."""
        self.send("Network.enable")
        self.send("Network.setBlockedURLs", urls=list(patterns))

    def close(self) -> None:
        self.chrome.send("Target.closeTarget", {"targetId": self.target})


# ── The display app, served to the browser from the test process ─────────────

@contextlib.contextmanager
def display_runtime(rt_dir):
    """Point the display's runtime dir at `rt_dir` for imports made inside.

    runtime_paths resolves the dir once, at import, so it is re-imported here
    and the previous copy is put back afterwards for the other tests.
    """
    saved = sys.modules.pop("runtime_paths", None)
    try:
        with mock.patch.dict(os.environ, {"DND_RUNTIME_DIR": str(rt_dir)}):
            yield
    finally:
        sys.modules.pop("runtime_paths", None)
        if saved is not None:
            sys.modules["runtime_paths"] = saved


_app_copies = itertools.count()


def load_display_app(rt_dir):
    """A fresh copy of dnd-display-app.py whose runtime files (its log, the
    stats, the settings a page posts on load) all live in `rt_dir`, so a test
    never reads or writes a real table's. Skips the test without Flask."""
    try:
        import flask  # noqa: F401
    except ImportError:
        raise unittest.SkipTest("needs flask")
    rt_dir = pathlib.Path(rt_dir)
    if str(DISPLAY) not in sys.path:
        sys.path.insert(0, str(DISPLAY))
    name = f"_display_app_under_test_{next(_app_copies)}"
    with display_runtime(rt_dir):
        spec = importlib.util.spec_from_file_location(name, DISPLAY / "dnd-display-app.py")
        mod = importlib.util.module_from_spec(spec)
        # Flask finds templates/ next to the module through sys.modules.
        sys.modules[name] = mod
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.modules.pop(name, None)
    if not pathlib.Path(mod.LOG_FILE).resolve().is_relative_to(rt_dir.resolve()):
        raise AssertionError(f"the app would write its log outside the test folder: {mod.LOG_FILE}")
    return mod


class AppServer:
    """A Flask app served on a free loopback port from a daemon thread."""

    def __init__(self, app) -> None:
        from werkzeug.serving import make_server
        self._server = make_server("127.0.0.1", 0, app, threaded=True)
        #: The app's address, without a trailing slash.
        self.base = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
