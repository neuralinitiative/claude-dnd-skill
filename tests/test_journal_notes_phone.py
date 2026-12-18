"""A phone opened as a character shows that character's notes on a Notes tab.

The notes file is `journal/<character>-notes.md` in the campaign folder
(served by GET /journal/notes/<name>, see test_journal_notes.py). The tab
renders it with the same markdown renderer as the Sheet tab, follows edits
while it is open, and keeps the reader's place. The shared desktop/TV screen
never shows notes: at an in-person table it is public, so personal notes stay
on personal devices.

These tests run the real display app on a spare local port and drive headless
Chrome through tests/chrome_harness.py, at phone size, and read the rendered
DOM. They skip when Chrome is missing, and for now on Windows.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from chrome_harness import (CHROME, WEB_FONTS, AppServer, Chrome, load_display_app,  # noqa: E402
                            untried_on_windows)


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


@unittest.skipUnless(CHROME, "Chrome not found (set CHROME_BIN)")
@untried_on_windows
class PhoneNotesTabTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.chrome = Chrome()
        cls.page = cls.chrome.page
        cls.page.block_urls(WEB_FONTS)     # keep the page offline
        cls.page.before_each_load(_BEFORE_PAGE)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.chrome.close()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        # The page posts settings on load: keep every write in the temp dir.
        self._env = mock.patch.dict(os.environ, {"DND_CAMPAIGN_ROOT": str(root),
                                                 "DND_RUNTIME_DIR": str(root / ".runtime")})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.app = load_display_app(root / ".runtime")
        Path(self.app.CAMP_FILE).write_text("demo", encoding="utf-8")
        self.journal = root / "campaigns" / "demo" / "journal"
        self.journal.mkdir(parents=True)
        self.server = AppServer(self.app.app)

    def tearDown(self) -> None:
        self.page.navigate("about:blank")     # drops the page's /stream connection
        self.server.close()
        self._tmp.cleanup()

    def write(self, name: str, text: str) -> None:
        (self.journal / name).write_text(text, encoding="utf-8")

    def open_phone(self, char: str, skin: str = "vellum") -> None:
        self.page.viewport(390, 844, mobile=True)
        self.page.navigate(f"{self.server.base}/?char={char.replace(' ', '%20')}&test_skin={skin}")
        self.page.wait_for("document.readyState === 'complete'"
                           " && document.body.classList.contains('input-only')")

    def tap(self, tab: str) -> None:
        self.page.js(f"document.querySelector('.dp-tab[data-tab=\"{tab}\"]').click()")

    def seen(self) -> dict:
        return self.page.js(_SEEN)

    def test_the_notes_tab_shows_this_characters_own_notes(self) -> None:
        self.write("ann-lee-notes.md", ANN)
        self.write("bo-notes.md", "# Bo's notes\n- Bo's secret plan\n")
        self.open_phone("Ann Lee")
        self.assertEqual(self.seen()["tabs"], ["Move", "Roll", "Sheet", "Notes"])

        self.tap("notes")
        self.page.wait_for("document.getElementById('np-body').innerText.includes('ferryman')")
        seen = self.seen()
        self.assertEqual(seen["heading"], "Ann's notes")
        self.assertIn("The miller owes us 2 sp.", seen["text"])
        self.assertNotIn("smuggler", seen["text"])
        self.assertNotIn("Bo", seen["text"])
        self.assertEqual((seen["notes"], seen["sheet"], seen["move"]), (True, False, False))
        self.assertEqual(self.page.js("document.querySelector('#np-body strong').textContent"), "2 sp")

        self.tap("move")
        seen = self.seen()
        self.assertEqual((seen["notes"], seen["move"]), (False, True))

    def test_without_a_notes_file_the_tab_says_how_to_start(self) -> None:
        self.open_phone("Ann Lee")
        self.tap("notes")
        self.page.wait_for("document.getElementById('np-status').textContent.includes('No notes yet')")
        self.assertEqual(self.seen()["text"].strip(), "")

    def test_open_notes_follow_edits_and_keep_the_readers_place(self) -> None:
        lines = "".join(f"- Line {i}: the long road north.\n" for i in range(80))
        self.write("ann-lee-notes.md", "# Ann's notes\n" + lines)
        self.open_phone("Ann Lee")
        self.tap("notes")
        self.page.wait_for("document.getElementById('np-body').innerText.includes('Line 79')")
        place = self.page.js("(() => { const p = document.getElementById('notes-pane');"
                               " p.scrollTop = 600; return p.scrollTop; })()")
        self.assertGreater(place, 0)

        # A poll that brings nothing new leaves the page alone: no re-render,
        # no "Loading…" flashing in the status line.
        self.page.js("""window.__changed = [];
          new MutationObserver(m => window.__changed.push(...m.map(r => r.target.id || r.target.nodeName)))
            .observe(document.getElementById('notes-pane'), {childList: true, subtree: true, characterData: true});""")
        fetches = self.page.js("window.__journalFetches")
        self.page.js("window.__tick()")
        self.page.wait_for(f"window.__journalFetches > {fetches}")
        time.sleep(0.3)
        self.assertEqual(self.page.js("window.__changed"), [])
        self.assertEqual(self.page.js("document.getElementById('notes-pane').scrollTop"), place)

        # The DM adds a line: the next poll shows it, and the reader stays put.
        self.write("ann-lee-notes.md", "# Ann's notes\n" + lines + "- The ferryman takes copper.\n")
        self.page.js("window.__tick()")
        self.page.wait_for("document.getElementById('np-body').innerText.includes('ferryman')")
        self.assertEqual(self.page.js("document.getElementById('notes-pane').scrollTop"), place)

        # Another tab: no more polling.
        self.tap("move")
        fetches = self.page.js("window.__journalFetches")
        self.page.js("window.__tick()")
        time.sleep(0.3)
        self.assertEqual(self.page.js("window.__journalFetches"), fetches)

        # Back on Notes: read again at once, no poll needed.
        self.write("ann-lee-notes.md", "# Ann's notes\n- Rewritten.\n")
        self.tap("notes")
        self.page.wait_for("document.getElementById('np-body').innerText.includes('Rewritten')")

    def test_a_late_answer_never_replaces_a_newer_one(self) -> None:
        self.write("ann-lee-notes.md", "# Old notes\n")
        self.open_phone("Ann Lee")
        self.page.js("window.__held = []")
        self.tap("notes")
        self.page.wait_for("window.__journalAnswers === 1")     # answered with the old text
        self.write("ann-lee-notes.md", "# New notes\n")
        self.page.js("window.__tick()")
        self.page.wait_for("window.__journalAnswers === 2")
        self.page.js("window.__held[1]()")                       # the newer answer lands first
        self.page.wait_for("document.getElementById('np-body').innerText.includes('New notes')")
        self.page.js("window.__held[0]()")                       # then the older one
        time.sleep(0.3)
        self.assertEqual(self.seen()["heading"], "New notes")

    def test_the_four_tabs_fit_a_phone_in_each_skin(self) -> None:
        # Measured with the skins' real fonts: the editorial tabs use the Syne
        # web font, much wider than its fallback. Without a network the
        # editorial cases skip.
        self.page.block_urls([])
        self.addCleanup(self.page.block_urls, WEB_FONTS)
        for skin in ("vellum", "editorial"):
            for width in (390, 360):
                with self.subTest(skin=skin, width=width):
                    self.page.viewport(width, 800, mobile=True)
                    self.page.navigate(f"{self.server.base}/?char=Ann%20Lee&test_skin={skin}")
                    self.page.wait_for("document.readyState === 'complete'"
                                       " && document.body.classList.contains('input-only')")
                    fonts = self.page.js("document.fonts.ready.then(() => document.fonts.check('800 16px Syne'))")
                    if skin == "editorial" and not fonts:
                        self.skipTest("the Syne web font could not be loaded")
                    seen = self.page.js("""(() => {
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
        self.page.viewport(1440, 900, mobile=False)
        self.page.navigate(f"{self.server.base}/")
        self.page.wait_for("document.readyState === 'complete'")
        self.page.js("window.__tick()")
        time.sleep(0.3)
        seen = self.seen()
        self.assertEqual((seen["tabs"], seen["notes"]), ([], False))
        self.assertEqual(self.page.js("window.__journalFetches"), 0)
        self.assertNotIn("miller", self.page.js("document.body.innerText"))


# Another open PR (#123, tests/test_journal_views_page.py) imports CHROME,
# _Chrome and _load_app from this file, with the API they had before
# chrome_harness. They stay as thin adapters over it so the two PRs can merge
# in either order. Delete them, and KeptNamesTest, once nothing imports them.
_load_app = load_display_app


class _Chrome:
    """A Chrome with this file's page setup, under the old method names."""

    def __init__(self) -> None:
        if sys.platform == "win32":               # the old CHROME was None there
            raise unittest.SkipTest("not run on Windows yet")
        self._chrome = Chrome()
        self._page = self._chrome.page
        self._page.block_urls(WEB_FONTS)
        self._page.before_each_load(_BEFORE_PAGE)

    def _call(self, method: str, params: dict | None = None, timeout: float = 20) -> dict:
        return self._chrome.send(method, params, session=self._page.session, timeout=timeout)

    def viewport(self, width: int, height: int, mobile: bool) -> None:
        self._page.viewport(width, height, mobile)

    def navigate(self, url: str) -> None:
        self._page.navigate(url)

    def js(self, expression: str):
        return self._page.js(expression)

    def wait_for(self, expression: str, timeout: float = 10):
        return self._page.wait_for(expression, timeout)

    def close(self) -> None:
        self._chrome.close()


class KeptNamesTest(unittest.TestCase):
    """CHROME, _Chrome and _load_app work as they did before chrome_harness."""

    def test_on_windows_the_old_chrome_skips_as_it_did(self) -> None:
        with mock.patch.object(sys, "platform", "win32"):
            with self.assertRaises(unittest.SkipTest):
                _Chrome()

    @unittest.skipUnless(CHROME, "Chrome not found (set CHROME_BIN)")
    @untried_on_windows
    def test_the_old_names_drive_a_phone_with_this_files_page_setup(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"DND_CAMPAIGN_ROOT": str(root),
                                           "DND_RUNTIME_DIR": str(root / ".runtime")})
        env.start()
        self.addCleanup(env.stop)
        app = _load_app(root / ".runtime")
        Path(app.CAMP_FILE).write_text("demo", encoding="utf-8")
        (root / "campaigns" / "demo" / "journal").mkdir(parents=True)
        server = AppServer(app.app)
        self.addCleanup(server.close)
        chrome = _Chrome()
        self.addCleanup(chrome.close)

        chrome.viewport(390, 844, mobile=True)
        chrome.navigate(f"{server.base}/?char=Ann%20Lee&test_skin=editorial")
        chrome.wait_for("document.readyState === 'complete'"
                        " && document.body.classList.contains('input-only')")
        # _BEFORE_PAGE ran before the page: its hooks are there and it picked the skin.
        self.assertEqual(chrome.js("typeof window.__tick"), "function")
        self.assertEqual(chrome.js("localStorage.getItem('dnd-skin')"), "editorial")
        # _call takes the params as a dict and talks to the page.
        reply = chrome._call("Runtime.evaluate", {"expression": "6 * 7", "returnByValue": True})
        self.assertEqual(reply["result"]["value"], 42)
        chrome.navigate("about:blank")


if __name__ == "__main__":
    unittest.main()
