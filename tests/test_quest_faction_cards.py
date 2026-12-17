"""Quests and factions show as cards in the display's party sidebar.

The sidebar listed each quest and faction as one nowrap row cut off with an
ellipsis, in the order pushed, so a long quest name lost its end and resolved
quests sat between the live ones. The cards wrap the whole text, put threats
and active quests first, fold resolved and failed ones under a "Resolved (n)"
toggle, and show an optional note under the name.

These tests run the real display app on a spare local port and drive headless
Chrome over its DevTools pipe (stdlib only): stats go in through POST /stats
and reach the page over /stream, the way the DM's pushes do, and the checks
read the rendered DOM. They skip when Chrome is missing, and on Windows,
where the DevTools pipe needs file descriptors 3 and 4.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import runpy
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
            f"_fq_cards_app_{id(rt_dir)}", DISPLAY / "dnd-display-app.py")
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


HERO = {"name": "Aldric", "hp": {"current": 9, "max": 12}}

#: Each card as the page shows it: name, badge, note, and whether it sits in
#: the folded group.
_CARDS = """(() => [...document.querySelectorAll('#sb-quests .fq-card, #sb-factions .fq-card')]
  .map(c => ({
    panel: c.closest('#sb-quests') ? 'quests' : 'factions',
    name: (c.querySelector('.fq-name') || {}).textContent,
    badge: (c.querySelector('.fq-badge') || {}).textContent,
    note: (c.querySelector('.fq-note') || {}).textContent || '',
    folded: !!c.closest('details'),
  })))()"""


@unittest.skipUnless(CHROME, "Chrome not found (or Windows: no DevTools pipe)")
class QuestFactionCardsTest(unittest.TestCase):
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

    def cards(self, panel: str) -> list:
        return [c for c in self.chrome.js(_CARDS) if c["panel"] == panel]

    def test_quests_show_as_cards_threats_and_active_first_finished_folded(self) -> None:
        self.push({"players": [HERO], "quests": [
            {"name": "The Drowned Bell", "status": "resolved"},
            {"name": "Find the miller's daughter", "status": "active"},
            {"name": "A debt in Harrowgate", "status": "rumour"},
            {"name": "The Ashen Hound", "status": "threat"},
            {"name": "Escort the salt cart", "status": "failed"},
            {"name": "Map the old quarry", "status": "Active"},
        ]})
        self.open_display()
        cards = self.cards("quests")
        self.assertEqual(
            [(c["name"], c["badge"], c["folded"]) for c in cards],
            [("The Ashen Hound", "threat", False),
             ("Find the miller's daughter", "active", False),
             ("Map the old quarry", "Active", False),
             ("A debt in Harrowgate", "rumour", False),
             ("The Drowned Bell", "resolved", True),
             ("Escort the salt cart", "failed", True)])

    def test_words_after_a_quest_status_become_its_note(self) -> None:
        self.push({"players": [HERO], "quests": [
            {"name": "A debt in Harrowgate", "status": "rumour"},
            {"name": "Map the old quarry", "status": "Active, urgent"},
            {"name": "Find the miller's daughter", "status": "Active (meet the ferryman after dark)",
             "note": "Bring a lantern"},
            {"name": "The Drowned Bell", "status": "Resolved: bell returned"},
        ]})
        self.open_display()
        self.assertEqual(
            [(c["name"], c["badge"], c["note"], c["folded"]) for c in self.cards("quests")],
            [("Map the old quarry", "Active", "urgent", False),
             ("Find the miller's daughter", "Active", "meet the ferryman after dark · Bring a lantern", False),
             ("A debt in Harrowgate", "rumour", "", False),
             ("The Drowned Bell", "Resolved", "bell returned", True)])

    def test_the_resolved_fold_starts_shut_opens_on_click_and_stays_open(self) -> None:
        quests = [{"name": "Find the miller's daughter", "status": "active"},
                  {"name": "The Drowned Bell", "status": "resolved"}]
        self.push({"players": [HERO], "quests": quests})
        self.open_display()
        seen = """(() => { const d = document.querySelector('#sb-quests details');
          return d && {open: d.open, summary: d.querySelector('summary').textContent,
                       shown: d.querySelector('.fq-card').checkVisibility()}; })()"""
        self.assertEqual(self.chrome.js(seen),
                         {"open": False, "summary": "Resolved (1)", "shown": False})

        self.chrome.js("document.querySelector('#sb-quests details summary').click()")
        self.chrome.wait_for("document.querySelector('#sb-quests details').open")

        # The next push rebuilds the list; the fold must not snap shut.
        self.push({"quests": quests + [{"name": "The Ashen Hound", "status": "threat"}]})
        self.chrome.wait_for("document.querySelectorAll('#sb-quests .fq-card').length === 3")
        self.assertEqual(self.chrome.js(seen),
                         {"open": True, "summary": "Resolved (1)", "shown": True})

    def test_an_opened_fold_stays_open_after_a_push_with_no_finished_quest(self) -> None:
        active = [{"name": "Find the miller's daughter", "status": "active"}]
        self.push({"players": [HERO], "quests": active + [{"name": "The Drowned Bell", "status": "resolved"}]})
        self.open_display()
        self.chrome.js("document.querySelector('#sb-quests details summary').click()")
        self.chrome.wait_for("document.querySelector('#sb-quests details').open")
        # The DM drops the finished quest, then a later one is resolved.
        self.push({"quests": active})
        self.chrome.wait_for("!document.querySelector('#sb-quests details')")
        self.push({"quests": active + [{"name": "The Ashen Hound", "status": "resolved"}]})
        self.chrome.wait_for("!!document.querySelector('#sb-quests details')")
        self.assertTrue(self.chrome.js("document.querySelector('#sb-quests details').open"))

    def test_a_push_that_lands_right_after_a_click_keeps_the_fold_as_clicked(self) -> None:
        quests = [{"name": "Find the miller's daughter", "status": "active"},
                  {"name": "The Drowned Bell", "status": "resolved"}]
        self.push({"players": [HERO], "quests": quests})
        self.open_display()
        self.chrome.js("document.querySelector('#sb-quests details summary').click()")
        self.chrome.wait_for("document.querySelector('#sb-quests details').open")
        # The player shuts the fold and a push arrives in the same moment: the
        # page applies the full stats (as its /stream handler does) before the
        # click's toggle event has run.
        self.chrome.js(f"""document.querySelector('#sb-quests details summary').click();
            updateStats({json.dumps({"players": [HERO], "quests": quests})}); true""")
        self.chrome.js("new Promise(r => setTimeout(() => r(true), 100))")
        self.assertFalse(self.chrome.js("document.querySelector('#sb-quests details').open"))
        self.push({"quests": quests + [{"name": "The Ashen Hound", "status": "threat"}]})
        self.chrome.wait_for("document.querySelectorAll('#sb-quests .fq-card').length === 3")
        self.assertFalse(self.chrome.js("document.querySelector('#sb-quests details').open"))

    def test_a_quest_note_shows_under_the_name_and_a_quest_without_one_shows_just_the_name(self) -> None:
        self.push({"players": [HERO], "quests": [
            {"name": "Find the miller's daughter", "status": "active",
             "note": "Ask the ferryman who crossed after dark"},
            {"name": "The Ashen Hound", "status": "active"},
        ]})
        self.open_display()
        self.assertEqual(
            [(c["name"], c["note"]) for c in self.cards("quests")],
            [("Find the miller's daughter", "Ask the ferryman who crossed after dark"),
             ("The Ashen Hound", "")])
        self.assertEqual(self.chrome.js("document.querySelectorAll('#sb-quests .fq-note').length"), 1)

    def test_factions_show_as_cards_with_their_standing(self) -> None:
        self.push({"players": [HERO], "factions": [
            {"name": "The Lantern Guild", "standing": "Allied"},
            {"name": "Grey Choir", "standing": "Allied (owes the party a favour)"},
            {"name": "River Wardens", "standing": "Hostile — after the dock fire"},
            {"name": "Salt Merchants", "standing": "Neutral", "note": "want the road reopened"},
        ]})
        self.open_display()
        self.assertEqual(
            [(c["name"], c["badge"], c["note"]) for c in self.cards("factions")],
            [("The Lantern Guild", "Allied", ""),
             ("Grey Choir", "Allied", "owes the party a favour"),
             ("River Wardens", "Hostile", "after the dock fire"),
             ("Salt Merchants", "Neutral", "want the road reopened")])
        # A standing with a note keeps the colour of its stance.
        colours = self.chrome.js("""[...document.querySelectorAll('#sb-factions .fq-badge')]
            .map(b => getComputedStyle(b).color)""")
        self.assertEqual(colours[0], colours[1])
        self.assertNotEqual(colours[0], colours[2])

    def test_a_standing_split_by_a_typed_hyphen_or_a_mid_text_bracket_keeps_its_stance(self) -> None:
        self.push({"players": [HERO], "factions": [
            {"name": "River Wardens", "standing": "Suspicious - since the dock fire"},
            {"name": "Grey Choir", "standing": "Hostile (after the fire) — escalating"},
            {"name": "Old Order", "standing": "Semi-hostile"},
            {"name": "Salt Merchants", "standing": "Suspicious"},
            {"name": "Lantern Guild", "standing": "Allied (owes the party\na favour)"},
            {"name": "Ferrymen", "standing": "Friendly (paid in silver)but wary"},
        ]})
        self.open_display()
        self.assertEqual(
            [(c["name"], c["badge"], c["note"]) for c in self.cards("factions")],
            [("River Wardens", "Suspicious", "since the dock fire"),
             ("Grey Choir", "Hostile", "after the fire — escalating"),
             ("Old Order", "Semi-hostile", ""),
             ("Salt Merchants", "Suspicious", ""),
             ("Lantern Guild", "Allied", "owes the party a favour"),
             ("Ferrymen", "Friendly", "paid in silver but wary")])
        colours = self.chrome.js("""[...document.querySelectorAll('#sb-factions .fq-badge')]
            .map(b => getComputedStyle(b).color)""")
        self.assertEqual(colours[0], colours[3])

    _PANELS = """(() => ['sb-quests', 'sb-factions'].map(id => {
      const p = document.getElementById(id);
      return [p.style.display, p.querySelectorAll('.fq-card').length]; }))()"""

    def test_no_list_or_an_empty_list_shows_no_panel(self) -> None:
        self.push({"players": [HERO]})
        self.open_display()
        self.assertEqual(self.chrome.js(self._PANELS), [["none", 0], ["none", 0]])
        self.push({"quests": [{"name": "The Ashen Hound", "status": "threat"}],
                   "factions": [{"name": "River Wardens", "standing": "Hostile"}]})
        self.chrome.wait_for("document.querySelectorAll('#sidebar .fq-card').length === 2")
        self.assertEqual(self.chrome.js(self._PANELS), [["", 1], ["", 1]])
        self.push({"quests": [], "factions": []})
        self.chrome.wait_for("!document.querySelector('#sidebar .fq-card')")
        self.assertEqual(self.chrome.js(self._PANELS), [["none", 0], ["none", 0]])

    def test_a_malformed_quest_does_not_stop_the_rest_of_the_update(self) -> None:
        # /stats stores quests as sent, so a stray null or a tuple-style
        # entry reaches the page.
        self.push({"players": [HERO],
                   "quests": [None, ["The Drowned Bell", "active"], "The Drowned Bell",
                              {"status": "active"},
                              {"name": "The Ashen Hound", "status": "threat"}],
                   "turn_order": {"order": ["Aldric", "Ghoul"], "current": "Aldric", "round": 1}})
        self.open_display()
        self.assertEqual([(c["name"], c["badge"]) for c in self.cards("quests")],
                         [("The Ashen Hound", "threat"), ("—", "active")])
        # Turn order renders after quests in the same update.
        self.assertEqual(self.chrome.js(
            "[...document.querySelectorAll('#sb-turn-list .sb-turn-item')].map(e => e.textContent)"),
            ["Aldric", "Ghoul"])

    def test_markup_in_the_text_shows_as_text(self) -> None:
        evil = '<img src=x onerror="window.__ran=1"><b>Bell</b> & "Hound"'
        self.push({"players": [HERO],
                   "quests": [{"name": evil, "status": evil, "note": evil},
                              {"name": evil, "status": "resolved"}],
                   "factions": [{"name": evil, "standing": "Allied (" + evil + ")", "note": evil}]})
        self.open_display()
        cards = self.cards("quests") + self.cards("factions")
        self.assertEqual([c["name"] for c in cards], [evil, evil, evil])
        self.assertEqual(cards[0]["badge"], evil)
        self.assertEqual(cards[0]["note"], evil)
        self.assertEqual(cards[2]["note"], evil + " · " + evil)
        self.assertEqual(self.chrome.js(
            "document.querySelectorAll('#sidebar .fq-card img, #sidebar .fq-card b').length"), 0)
        self.assertIsNone(self.chrome.js("window.__ran"))

    def test_a_long_name_wraps_instead_of_being_cut_off(self) -> None:
        long_name = "Return the drowned bell to the chapel under the old salt road before the thaw"
        self.push({"players": [HERO],
                   "quests": [{"name": long_name, "status": "active"}],
                   "factions": [{"name": "The Most Venerable Company of Lantern-Bearers",
                                 "standing": "Friendly"}]})
        self.open_display()
        # Each name's text, line by line (a Range measures inline and block
        # names alike), against its card's edges.
        fits = self.chrome.js("""[...document.querySelectorAll('#sidebar .fq-card')].map(c => {
            const n = c.querySelector('.fq-name'), r = document.createRange();
            r.selectNodeContents(n);
            const rects = [...r.getClientRects()], box = c.getBoundingClientRect();
            return {
              panel: c.closest('#sb-quests') ? 'quests' : 'factions',
              clipped: c.scrollWidth > c.clientWidth + 1
                       || (getComputedStyle(n).display !== 'inline' && n.scrollWidth > n.clientWidth + 1),
              outside: rects.some(x => x.right > box.right + 0.5),
              lines: new Set(rects.map(x => Math.round(x.top))).size}; })""")
        self.assertEqual(sorted(f["panel"] for f in fits), ["factions", "quests"])
        for f in fits:
            self.assertFalse(f["clipped"] or f["outside"], fits)
            self.assertGreater(f["lines"], 1, f"the long {f['panel']} name stayed on one line")


class QuestFactionPushDocsTest(unittest.TestCase):
    """The DM builds the quest and faction JSON from these lines, so the note
    the cards show must be in them, or it is never pushed."""

    def test_the_push_docs_describe_the_optional_note(self) -> None:
        text = (REPO / "skills" / "dnd" / "SKILL-commands.md").read_text(encoding="utf-8")
        quests = text[text.index("Quest JSON structure"):text.index("The quest panel only appears")]
        self.assertIn('"note":', quests)
        self.assertIn('An optional `"note"` is the next step', quests)
        self.assertIn('folds resolved and failed ones under "Resolved (n)"', quests)
        self.assertIn("words after the status show the same way", quests)
        factions = text[text.index("Faction JSON structure"):text.index("Quest JSON structure")]
        self.assertIn('An optional `"note"`', factions)
        self.assertIn('"Suspicious (since the dock fire)"', factions)
        self.assertIn('"Suspicious - since the dock fire"', factions)

    def test_the_script_help_and_the_scripts_reference_show_the_note(self) -> None:
        # push_stats.py runs in-process and any network call fails the test:
        # its display URL is fixed, and a running display must never get a push.
        out = io.StringIO()
        # Python 3.14+ colours argparse help when FORCE_COLOR is set; NO_COLOR wins.
        with tempfile.TemporaryDirectory() as rt, _runtime(Path(rt)), \
                mock.patch.dict(os.environ, {"NO_COLOR": "1"}), \
                mock.patch.object(sys, "argv", ["push_stats.py", "--help"]), \
                mock.patch("urllib.request.urlopen", side_effect=AssertionError("network")), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            runpy.run_path(str(DISPLAY / "push_stats.py"), run_name="__main__")
        help_text = " ".join(out.getvalue().split())
        help_text = help_text[help_text.index("options:"):]   # past the usage line
        for flag in ("--factions", "--quests"):
            entry = help_text[help_text.index(flag + " JSON"):]
            entry = entry[:entry.index(" --", len(flag))]
            self.assertIn('"note":', entry, flag)
        usage = (DISPLAY / "push_stats.py").read_text(encoding="utf-8").split('"""')[1]
        self.assertIn('"note":', usage[usage.index("# Faction standings"):])
        self.assertIn("--quests '[", usage)
        scripts = (REPO / "skills" / "dnd" / "SKILL-scripts.md").read_text(encoding="utf-8")
        block = scripts[scripts.index("# Faction standings"):scripts.index("# Combat turn order")]
        self.assertIn('"note":', block)
        self.assertIn("--quests '[", block)


if __name__ == "__main__":
    unittest.main()
