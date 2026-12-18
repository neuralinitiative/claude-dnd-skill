"""Coin and class-feature uses show on the party sidebar's cards.

WHY
===
A card had no place for coin or for counters such as Wild Shape, Ki or
superiority dice, so the DM kept them in inventory strings or feature text,
where nothing could reconcile them with the sheet. The card now takes a `coin`
string and a `resources` list ({name, used, max}), the same fields
`sync_display.py --from-sheet` builds from the sheet's `**Coin:**` line and
`## Resources` table. Coin shows with AC, speed and hit dice; each resource
shows with Second Wind as uses left of the maximum, dimmed when none are left.

These tests run the real display app on a spare local port and drive headless
Chrome over its DevTools pipe (stdlib only): cards go in through POST /stats
and reach the page over /stream, the way the DM's pushes do, and the checks
read the rendered card. They skip when Chrome is missing, and on Windows,
where the DevTools pipe needs file descriptors 3 and 4.
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
DISPLAY = REPO / "skills" / "dnd" / "display"


def _find_chrome() -> str | None:
    if sys.platform == "win32":
        return None
    for var in ("CHROME_BIN", "CHROME_PATH"):
        path = os.environ.get(var, "")
        if path and os.path.isfile(path):
            return path
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
        path = shutil.which(name)
        if path:
            return path
    mac = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    return mac if os.path.isfile(mac) else None


CHROME = _find_chrome()


class _Chrome:
    """Headless Chrome on its DevTools pipe: JSON messages ending in NUL,
    read by Chrome from fd 3 and written to fd 4."""

    def __init__(self) -> None:
        import fcntl

        # A Chrome helper still exiting can leave a file in the profile: that
        # must not fail the run (3.10+).
        self._profile = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        to_chrome_r, self._to_chrome = os.pipe()
        self._from_chrome, from_chrome_w = os.pipe()

        # Lift both pipe ends clear of 3 and 4, so neither dup2 below clobbers
        # the other. A small Python step puts them on 3 and 4 and execs Chrome:
        # preexec_fn could do it, but it is unsafe while other threads run, and
        # the suite leaves server threads behind.
        to_chrome_hi = fcntl.fcntl(to_chrome_r, fcntl.F_DUPFD_CLOEXEC, 10)
        from_chrome_hi = fcntl.fcntl(from_chrome_w, fcntl.F_DUPFD_CLOEXEC, 10)
        os.close(to_chrome_r)
        os.close(from_chrome_w)
        onto_3_and_4 = ("import os, sys; r, w = int(sys.argv[1]), int(sys.argv[2]);"
                        " os.dup2(r, 3); os.dup2(w, 4); os.close(r); os.close(w);"
                        " os.execv(sys.argv[3], sys.argv[3:])")
        self._proc = subprocess.Popen(
            [sys.executable, "-I", "-c", onto_3_and_4, str(to_chrome_hi), str(from_chrome_hi),
             CHROME, "--headless=new", "--remote-debugging-pipe",
             f"--user-data-dir={self._profile.name}", "--no-first-run",
             "--no-default-browser-check", "--disable-gpu", "--disable-extensions",
             "--no-sandbox", "--window-size=1440,900",
             # The cookie store's key would come from the macOS keychain or a
             # Linux keyring: a prompt nobody answers stalls every request.
             "--use-mock-keychain", "--password-store=basic", "about:blank"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            pass_fds=(to_chrome_hi, from_chrome_hi))
        os.close(to_chrome_hi)
        os.close(from_chrome_hi)
        self._buf = b""
        self._id = 0
        self._session = None
        try:
            target = self._call("Target.createTarget", {"url": "about:blank"})["targetId"]
            self._session = self._call("Target.attachToTarget",
                                       {"targetId": target, "flatten": True})["sessionId"]
            self._call("Network.enable")
            # Keep the page offline: the web fonts are the only outside requests.
            self._call("Network.setBlockedURLs",
                       {"urls": ["*fonts.googleapis.com*", "*fonts.gstatic.com*"]})
        except AssertionError as e:
            self.close()
            raise unittest.SkipTest(f"Chrome found but could not be driven: {e}")

    def _call(self, method: str, params: dict | None = None, timeout: float = 20) -> dict:
        self._id += 1
        msg = {"id": self._id, "method": method, "params": params or {}}
        if self._session:
            msg["sessionId"] = self._session
        data = json.dumps(msg).encode("utf-8") + b"\0"
        while data:
            data = data[os.write(self._to_chrome, data):]
        deadline = time.monotonic() + timeout
        while True:
            while b"\0" not in self._buf:
                left = deadline - time.monotonic()
                if left <= 0 or not select.select([self._from_chrome], [], [], left)[0]:
                    raise AssertionError(f"Chrome did not answer {method}")
                chunk = os.read(self._from_chrome, 1 << 16)
                if not chunk:
                    raise AssertionError("Chrome exited")
                self._buf += chunk
            raw, self._buf = self._buf.split(b"\0", 1)
            reply = json.loads(raw)
            if reply.get("id") == self._id:
                if "error" in reply:
                    raise AssertionError(f"{method}: {reply['error']}")
                return reply.get("result", {})

    def navigate(self, url: str) -> None:
        self._call("Page.navigate", {"url": url})

    def js(self, expression: str):
        r = self._call("Runtime.evaluate", {"expression": expression,
                                            "returnByValue": True, "awaitPromise": True})
        if "exceptionDetails" in r:
            raise AssertionError(r["exceptionDetails"].get("exception", r["exceptionDetails"]))
        return r["result"].get("value")

    def wait_for(self, expression: str, timeout: float = 10):
        deadline = time.monotonic() + timeout
        while True:
            try:
                value = self.js(expression)
            except AssertionError:
                value = None
            if value:
                return value
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out waiting for: {expression}")
            time.sleep(0.05)

    def close(self) -> None:
        # Ask Chrome to quit and wait until it has. Killing the main process at
        # once left its helpers writing into the profile while it was deleted
        # ("Directory not empty"). Browser.close goes to the browser, not the
        # page's session; closing the pipe after it tells Chrome to quit too.
        # Kill only if it doesn't go.
        self._session = None
        try:
            self._call("Browser.close", timeout=5)
        except Exception:
            pass                          # it may close the pipe before it answers
        for fd in (self._to_chrome, self._from_chrome):
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            self._proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait(timeout=10)
        self._profile.cleanup()


@contextlib.contextmanager
def _runtime(rt_dir: Path):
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


def _load_app(rt_dir: Path):
    if str(DISPLAY) not in sys.path:
        sys.path.insert(0, str(DISPLAY))
    with _runtime(rt_dir):
        spec = importlib.util.spec_from_file_location(
            f"_coin_resources_app_{id(rt_dir)}", DISPLAY / "dnd-display-app.py")
        mod = importlib.util.module_from_spec(spec)
        # Flask finds templates/ next to the module through sys.modules.
        sys.modules[spec.name] = mod
        try:
            spec.loader.exec_module(mod)
        except ImportError as exc:                        # Flask or another dependency absent
            raise unittest.SkipTest(f"display app not importable: {exc}")
        finally:
            sys.modules.pop(spec.name, None)
    if not Path(mod.LOG_FILE).resolve().is_relative_to(rt_dir.resolve()):
        raise AssertionError(f"the app would write its log outside the test folder: {mod.LOG_FILE}")
    return mod


#: The card as the page shows it: its quick stats and feature lines.
_CARD = """((name) => {
  const card = document.querySelector(`.sb-player[data-player-name="${CSS.escape(name)}"]`);
  if (!card) return null;
  const qs = card.querySelector('.sb-quick-stats');
  return {
    quick: qs ? qs.innerText.split('\\n') : [],
    features: [...card.querySelectorAll('.sb-features > span')].map(s => ({
      text: s.textContent, colour: getComputedStyle(s).color})),
  };
})"""


@unittest.skipUnless(CHROME, "Chrome not found (or Windows: no DevTools pipe)")
class CoinAndResourcesOnTheCardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.chrome = _Chrome()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.chrome.close()

    def setUp(self) -> None:
        try:
            from werkzeug.serving import make_server
        except ImportError as exc:                        # Flask (and so werkzeug) absent
            raise unittest.SkipTest(f"display app not importable: {exc}")

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        # The page posts settings on load: keep every write in the temp dir.
        self._env = mock.patch.dict(os.environ, {"DND_CAMPAIGN_ROOT": str(root),
                                                 "DND_RUNTIME_DIR": str(root / ".runtime")})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.app = _load_app(root / ".runtime")
        self.client = self.app.app.test_client()
        self.server = make_server("127.0.0.1", 0, self.app.app, threaded=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.chrome.navigate("about:blank")     # drops the page's /stream connection
        self.server.shutdown()
        self.server.server_close()

    def push(self, body: dict) -> None:
        r = self.client.post("/stats", json=body)
        self.assertIn(r.status_code, (200, 204), r.data)

    def open_display(self) -> None:
        self.chrome.navigate(f"http://127.0.0.1:{self.server.server_port}/")
        self.chrome.wait_for("document.getElementById('sidebar')"
                             " && document.getElementById('sidebar').classList.contains('has-data')")

    def card(self, name: str) -> dict:
        return self.chrome.js(f"{_CARD}({json.dumps(name)})")

    def test_coin_shows_with_the_quick_stats(self) -> None:
        self.push({"players": [{"name": "Mira", "ac": 14, "speed": 30, "coin": "14 gp 5 sp"}]})
        self.open_display()
        self.assertEqual(self.card("Mira")["quick"], ["AC 14", "Spd 30", "Coin 14 gp 5 sp"])

    def test_coin_and_resource_names_show_as_text_never_as_markup(self) -> None:
        self.push({"players": [{"name": "Mira", "coin": "<img src=x onerror=alert(1)> 3 gp",
                                "resources": [{"name": "<b>Ki</b>", "used": 0, "max": 2}]}]})
        self.open_display()
        card = self.card("Mira")
        self.assertEqual(card["quick"], ["Coin <img src=x onerror=alert(1)> 3 gp"])
        self.assertEqual([f["text"] for f in card["features"]], ["<b>Ki</b> 2/2"])
        self.assertEqual(self.chrome.js("document.querySelectorAll('#sidebar img[src=x], #sidebar b').length"), 0)

    def test_a_card_without_coin_or_resources_shows_neither(self) -> None:
        self.push({"players": [{"name": "Mira", "ac": 14, "resources": []}]})
        self.open_display()
        card = self.card("Mira")
        self.assertEqual(card["quick"], ["AC 14"])
        self.assertEqual(card["features"], [])

    def test_each_resource_shows_its_uses_left_of_the_maximum_beside_second_wind(self) -> None:
        self.push({"players": [{"name": "Mira", "second_wind": True, "resources": [
            {"name": "Wild Shape", "used": 1, "max": 2},
            {"name": "Ki", "used": 5, "max": 5},
        ]}]})
        self.open_display()
        features = self.card("Mira")["features"]
        self.assertEqual([f["text"] for f in features], ["2nd Wind ✓", "Wild Shape 1/2", "Ki 0/5"])
        # Spent shows like a spent Second Wind: dimmed.
        self.assertEqual(features[1]["colour"], features[0]["colour"])
        self.push({"players": [{"name": "Mira", "second_wind": False}]})
        self.chrome.wait_for("document.querySelector('.sb-features').textContent.includes('✗')")
        features = self.card("Mira")["features"]
        self.assertEqual(features[2]["colour"], features[0]["colour"])
        self.assertNotEqual(features[1]["colour"], features[0]["colour"])


if __name__ == "__main__":
    unittest.main()
