"""A phone opened as a character shows that character's notes on a Notes tab.

The notes file is `journal/<character>-notes.md` in the campaign folder
(served by GET /journal/notes/<name>, see test_journal_notes.py). The tab
renders it with the same markdown renderer as the Sheet tab, follows edits
while it is open, and keeps the reader's place. The shared desktop/TV screen
never shows notes: at an in-person table it is public, so personal notes stay
on personal devices.

These tests run the real display app on a spare local port and drive headless
Chrome over its DevTools pipe (stdlib only), at phone size, and read the
rendered DOM. They skip when Chrome is missing, and on Windows, where the
DevTools pipe needs file descriptors 3 and 4.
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

        def _onto_3_and_4() -> None:
            # Lift both ends clear of 3 and 4 first, so neither dup2 clobbers the other.
            a = fcntl.fcntl(to_chrome_r, fcntl.F_DUPFD, 10)
            b = fcntl.fcntl(from_chrome_w, fcntl.F_DUPFD, 10)
            os.dup2(a, 3)
            os.dup2(b, 4)

        self._proc = subprocess.Popen(
            [CHROME, "--headless=new", "--remote-debugging-pipe",
             f"--user-data-dir={self._profile.name}", "--no-first-run",
             "--no-default-browser-check", "--disable-gpu", "--disable-extensions",
             "--no-sandbox", "--window-size=1440,900",
             # The cookie store's key would come from the macOS keychain or a
             # Linux keyring: a prompt nobody answers stalls every request.
             "--use-mock-keychain", "--password-store=basic", "about:blank"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=False, preexec_fn=_onto_3_and_4)
        os.close(to_chrome_r)
        os.close(from_chrome_w)
        self._buf = b""
        self._id = 0
        self._session = None
        try:
            target = self._call("Target.createTarget", {"url": "about:blank"})["targetId"]
            self._session = self._call("Target.attachToTarget",
                                       {"targetId": target, "flatten": True})["sessionId"]
            self._call("Page.enable")
            self._call("Network.enable")
            # Keep the page offline: the web fonts are the only outside requests.
            self._call("Network.setBlockedURLs",
                       {"urls": ["*fonts.googleapis.com*", "*fonts.gstatic.com*"]})
            self._call("Page.addScriptToEvaluateOnNewDocument", {"source": _BEFORE_PAGE})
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

    def viewport(self, width: int, height: int, mobile: bool) -> None:
        self._call("Emulation.setDeviceMetricsOverride",
                   {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": mobile})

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


#: Runs before the page's own scripts on every load.
#: - Time is the boundary here: the Notes tab polls on a slow timer, so timers
#:   of 10 s or more are held for the test to fire (window.__tick()); the
#:   page's other timers run as usual.
#: - It counts the page's requests for journal files (window.__journalFetches)
#:   and the answers that came back (window.__journalAnswers). With
#:   window.__held set to [], it holds each answer until the test calls
#:   window.__held[i](), so answers can arrive in any order.
#: - ?test_skin=<id> picks the skin, as a saved choice would.
_BEFORE_PAGE = r"""
(() => {
  const realSet = window.setInterval, realClear = window.clearInterval;
  let slow = [];
  window.setInterval = function (fn, ms, ...args) {
    if (ms >= 10000) { const id = realSet(() => {}, 1e9); slow.push({ id, fn }); return id; }
    return realSet.call(this, fn, ms, ...args);
  };
  window.clearInterval = function (id) { slow = slow.filter(t => t.id !== id); return realClear.call(this, id); };
  window.__tick = () => slow.forEach(t => t.fn());
  window.__journalFetches = 0;
  window.__journalAnswers = 0;
  window.__held = null;
  const realFetch = window.fetch;
  window.fetch = function (url, ...rest) {
    const answer = realFetch.call(this, url, ...rest);
    if (!String(url).includes('/journal')) return answer;
    window.__journalFetches++;
    answer.then(() => window.__journalAnswers++);
    if (!window.__held) return answer;
    return new Promise((ok, fail) => window.__held.push(() => answer.then(ok, fail)));
  };
  const skin = new URLSearchParams(location.search).get('test_skin');
  if (skin) localStorage.setItem('dnd-skin', skin);
})();
"""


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
            f"_journal_phone_app_{id(rt_dir)}", DISPLAY / "dnd-display-app.py")
        mod = importlib.util.module_from_spec(spec)
        # Flask finds templates/ next to the module through sys.modules.
        sys.modules[spec.name] = mod
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.modules.pop(spec.name, None)
    return mod


#: What a phone shows: the tab labels, which panes are visible, the notes.
_SEEN = """(() => {
  const vis = (sel) => { const el = document.querySelector(sel); return !!el && el.checkVisibility(); };
  const body = document.getElementById('np-body');
  return {
    tabs: [...document.querySelectorAll('.dp-tab')].filter(t => t.checkVisibility()).map(t => t.textContent.trim()),
    notes: vis('#notes-pane'), sheet: vis('#character-pane'), move: vis('#player-input-text'),
    heading: (body && body.querySelector('h1') || {}).textContent || '',
    text: body ? body.innerText : '',
    status: (document.getElementById('np-status') || {}).textContent || '',
  };
})()"""

ANN = """# Ann's notes

- The miller owes us **2 sp**.
- %%The miller is the smuggler.%%Ask the ferryman about the ford.
"""


@unittest.skipUnless(CHROME, "Chrome not found (or Windows: no DevTools pipe)")
class PhoneNotesTabTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.chrome = _Chrome()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.chrome.close()

    def setUp(self) -> None:
        from werkzeug.serving import make_server

        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        # The page posts settings on load: keep every write in the temp dir.
        self._env = mock.patch.dict(os.environ, {"DND_CAMPAIGN_ROOT": str(root),
                                                 "DND_RUNTIME_DIR": str(root / ".runtime")})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.app = _load_app(root / ".runtime")
        Path(self.app.CAMP_FILE).write_text("demo", encoding="utf-8")
        self.journal = root / "campaigns" / "demo" / "journal"
        self.journal.mkdir(parents=True)
        self.server = make_server("127.0.0.1", 0, self.app.app, threaded=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.chrome.navigate("about:blank")     # drops the page's /stream connection
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def write(self, name: str, text: str) -> None:
        (self.journal / name).write_text(text, encoding="utf-8")

    def open_phone(self, char: str, skin: str = "vellum") -> None:
        self.chrome.viewport(390, 844, mobile=True)
        self.chrome.navigate(f"http://127.0.0.1:{self.server.server_port}/"
                             f"?char={char.replace(' ', '%20')}&test_skin={skin}")
        self.chrome.wait_for("document.readyState === 'complete'"
                             " && document.body.classList.contains('input-only')")

    def tap(self, tab: str) -> None:
        self.chrome.js(f"document.querySelector('.dp-tab[data-tab=\"{tab}\"]').click()")

    def seen(self) -> dict:
        return self.chrome.js(_SEEN)

    def test_the_notes_tab_shows_this_characters_own_notes(self) -> None:
        self.write("ann-lee-notes.md", ANN)
        self.write("bo-notes.md", "# Bo's notes\n- Bo's secret plan\n")
        self.open_phone("Ann Lee")
        self.assertEqual(self.seen()["tabs"], ["Move", "Roll", "Sheet", "Notes"])

        self.tap("notes")
        self.chrome.wait_for("document.getElementById('np-body').innerText.includes('ferryman')")
        seen = self.seen()
        self.assertEqual(seen["heading"], "Ann's notes")
        self.assertIn("The miller owes us 2 sp.", seen["text"])
        self.assertNotIn("smuggler", seen["text"])
        self.assertNotIn("Bo", seen["text"])
        self.assertEqual((seen["notes"], seen["sheet"], seen["move"]), (True, False, False))
        self.assertEqual(self.chrome.js("document.querySelector('#np-body strong').textContent"), "2 sp")

        self.tap("move")
        seen = self.seen()
        self.assertEqual((seen["notes"], seen["move"]), (False, True))

    def test_without_a_notes_file_the_tab_says_how_to_start(self) -> None:
        self.open_phone("Ann Lee")
        self.tap("notes")
        self.chrome.wait_for("document.getElementById('np-status').textContent.includes('No notes yet')")
        self.assertEqual(self.seen()["text"].strip(), "")

    def test_open_notes_follow_edits_and_keep_the_readers_place(self) -> None:
        lines = "".join(f"- Line {i}: the long road north.\n" for i in range(80))
        self.write("ann-lee-notes.md", "# Ann's notes\n" + lines)
        self.open_phone("Ann Lee")
        self.tap("notes")
        self.chrome.wait_for("document.getElementById('np-body').innerText.includes('Line 79')")
        place = self.chrome.js("(() => { const p = document.getElementById('notes-pane');"
                               " p.scrollTop = 600; return p.scrollTop; })()")
        self.assertGreater(place, 0)

        # A poll that brings nothing new leaves the page alone: no re-render,
        # no "Loading…" flashing in the status line.
        self.chrome.js("""window.__changed = [];
          new MutationObserver(m => window.__changed.push(...m.map(r => r.target.id || r.target.nodeName)))
            .observe(document.getElementById('notes-pane'), {childList: true, subtree: true, characterData: true});""")
        fetches = self.chrome.js("window.__journalFetches")
        self.chrome.js("window.__tick()")
        self.chrome.wait_for(f"window.__journalFetches > {fetches}")
        time.sleep(0.3)
        self.assertEqual(self.chrome.js("window.__changed"), [])
        self.assertEqual(self.chrome.js("document.getElementById('notes-pane').scrollTop"), place)

        # The DM adds a line: the next poll shows it, and the reader stays put.
        self.write("ann-lee-notes.md", "# Ann's notes\n" + lines + "- The ferryman takes copper.\n")
        self.chrome.js("window.__tick()")
        self.chrome.wait_for("document.getElementById('np-body').innerText.includes('ferryman')")
        self.assertEqual(self.chrome.js("document.getElementById('notes-pane').scrollTop"), place)

        # Another tab: no more polling.
        self.tap("move")
        fetches = self.chrome.js("window.__journalFetches")
        self.chrome.js("window.__tick()")
        time.sleep(0.3)
        self.assertEqual(self.chrome.js("window.__journalFetches"), fetches)

        # Back on Notes: read again at once, no poll needed.
        self.write("ann-lee-notes.md", "# Ann's notes\n- Rewritten.\n")
        self.tap("notes")
        self.chrome.wait_for("document.getElementById('np-body').innerText.includes('Rewritten')")

    def test_a_late_answer_never_replaces_a_newer_one(self) -> None:
        self.write("ann-lee-notes.md", "# Old notes\n")
        self.open_phone("Ann Lee")
        self.chrome.js("window.__held = []")
        self.tap("notes")
        self.chrome.wait_for("window.__journalAnswers === 1")     # answered with the old text
        self.write("ann-lee-notes.md", "# New notes\n")
        self.chrome.js("window.__tick()")
        self.chrome.wait_for("window.__journalAnswers === 2")
        self.chrome.js("window.__held[1]()")                       # the newer answer lands first
        self.chrome.wait_for("document.getElementById('np-body').innerText.includes('New notes')")
        self.chrome.js("window.__held[0]()")                       # then the older one
        time.sleep(0.3)
        self.assertEqual(self.seen()["heading"], "New notes")

    def test_the_four_tabs_fit_a_phone_in_each_skin(self) -> None:
        # Measured with the skins' real fonts: the editorial tabs use the Syne
        # web font, much wider than its fallback. Without a network the
        # editorial cases skip.
        self.chrome._call("Network.setBlockedURLs", {"urls": []})
        self.addCleanup(self.chrome._call, "Network.setBlockedURLs",
                        {"urls": ["*fonts.googleapis.com*", "*fonts.gstatic.com*"]})
        for skin in ("vellum", "editorial"):
            for width in (390, 360):
                with self.subTest(skin=skin, width=width):
                    self.chrome.viewport(width, 800, mobile=True)
                    self.chrome.navigate(f"http://127.0.0.1:{self.server.server_port}/"
                                         f"?char=Ann%20Lee&test_skin={skin}")
                    self.chrome.wait_for("document.readyState === 'complete'"
                                         " && document.body.classList.contains('input-only')")
                    fonts = self.chrome.js("document.fonts.ready.then(() => document.fonts.check('800 16px Syne'))")
                    if skin == "editorial" and not fonts:
                        self.skipTest("the Syne web font could not be loaded")
                    seen = self.chrome.js("""(() => {
                      const gear = document.getElementById('phone-settings').getBoundingClientRect();
                      const tabs = [...document.querySelectorAll('.dp-tab')];
                      return tabs.map(t => { const b = t.getBoundingClientRect();
                        return { tab: t.textContent, label_fits: t.scrollWidth <= t.clientWidth,
                                 on_screen: b.right <= innerWidth,
                                 clear_of_gear: b.right <= gear.left || b.left >= gear.right }; });
                    })()""")
                    self.assertEqual([s["tab"] for s in seen], ["Move", "Roll", "Sheet", "Notes"])
                    for s in seen:
                        self.assertEqual(s, {"tab": s["tab"], "label_fits": True,
                                             "on_screen": True, "clear_of_gear": True})

    def test_the_shared_screen_never_shows_notes(self) -> None:
        # A guard: the desktop/TV view is public at an in-person table.
        self.write("ann-lee-notes.md", ANN)
        self.chrome.viewport(1440, 900, mobile=False)
        self.chrome.navigate(f"http://127.0.0.1:{self.server.server_port}/")
        self.chrome.wait_for("document.readyState === 'complete'")
        self.chrome.js("window.__tick()")
        time.sleep(0.3)
        seen = self.seen()
        self.assertEqual((seen["tabs"], seen["notes"]), ([], False))
        self.assertEqual(self.chrome.js("window.__journalFetches"), 0)
        self.assertNotIn("miller", self.chrome.js("document.body.innerText"))


if __name__ == "__main__":
    unittest.main()
