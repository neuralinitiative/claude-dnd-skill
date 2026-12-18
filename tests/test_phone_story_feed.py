"""The phone's Move tab shows the story above the action box.

WHY
===
A phone opened with `?view=input` or `?char=<Name>` hid the narration feed, so
a player saw only the input box and had to look up at the shared screen (or
have none, playing remotely) to read what just happened before typing a move.
The Move tab now holds the real feed above the action box, and the phone types
it at half the desktop speed so it can be read on a small screen.

These tests drive the real display in headless Chrome. The app runs in a
subprocess on a free port with a throwaway data root, narration goes in through
`/chunk` the way `send.py` sends it, and the assertions read the rendered page:
layout boxes, computed styles and scroll positions.

Chrome is driven through tests/chrome_harness.py, so nothing needs installing.
The tests skip when no Chrome is found (set CHROME_BIN to point at one), and
for now on Windows.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from chrome_harness import CHROME, Chrome, Page, untried_on_windows  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
APP = ROOT / "skills" / "dnd" / "display" / "dnd-display-app.py"

PHONE = {"width": 390, "height": 844, "mobile": True}
DESKTOP = {"width": 1440, "height": 900, "mobile": False}


try:
    import flask  # noqa: F401  (the app needs it; CI installs it)
    HAVE_FLASK = True
except ImportError:
    HAVE_FLASK = False

#: Runs the display app on a free loopback port and prints the port. Later
#: output goes nowhere, so a chatty app can't fill the pipe and stall.
_BOOT = r"""
import importlib.util, os, sys
from werkzeug.serving import make_server
spec = importlib.util.spec_from_file_location("dnd_display_app", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
sys.modules["dnd_display_app"] = mod
spec.loader.exec_module(mod)
srv = make_server("127.0.0.1", 0, mod.app, threaded=True)
print(srv.server_port, flush=True)
os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
srv.serve_forever()
"""


class _App:
    """The display app in a subprocess, with its data root in a temp dir."""

    def __init__(self, tmp: str):
        env = dict(os.environ)
        env["DND_CAMPAIGN_ROOT"] = tmp
        env["DND_RUNTIME_DIR"] = os.path.join(tmp, ".runtime")
        env["HOME"] = env["USERPROFILE"] = tmp   # its fallbacks read ~/.claude/dnd
        self.proc = subprocess.Popen(
            [sys.executable, "-c", _BOOT, str(APP)], env=env, cwd=tmp,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8")
        line = self.proc.stdout.readline().strip()
        if not line.isdigit():
            self.close()
            raise RuntimeError("display app did not start")
        self.base = f"http://127.0.0.1:{line}"

    def post(self, path: str, body: dict) -> None:
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=10).read()

    def close(self) -> None:
        self.proc.kill()
        self.proc.wait(timeout=10)
        if self.proc.stdout:
            self.proc.stdout.close()


#: Layout boxes of the elements the tests look at, in viewport pixels.
_BOXES = r"""(() => {
  const box = el => { if (!el) return null; const b = el.getBoundingClientRect();
    return { top: b.top, bottom: b.bottom, left: b.left, right: b.right, height: b.height }; };
  const blocks = document.querySelectorAll('#text-content .dm-block');
  const last = blocks[blocks.length - 1];
  return { feed: box(document.getElementById('text-scroll')),
           input: box(document.getElementById('player-input-text')),
           last: box(last), lastText: last ? last.textContent : '' };
})()"""


@unittest.skipUnless(CHROME and HAVE_FLASK, "needs Chrome (set CHROME_BIN) and flask")
@untried_on_windows
class PhoneStoryFeedTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.app = _App(cls._tmp.name)
        try:
            cls.chrome = Chrome()
        except BaseException:
            cls.app.close()
            cls._tmp.cleanup()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.chrome.close()
        cls.app.close()
        cls._tmp.cleanup()

    def setUp(self):
        self.app.post("/clear", {})

    def visit(self, query: str, view: dict, storage: dict | None = None) -> Page:
        """Open the display in a new tab with a fixed viewport.

        The tab starts with an empty localStorage, as in a fresh browser, so
        no setting saved by an earlier test carries over (the tabs share a
        profile). `storage` is put there before the page's own scripts run,
        the way a returning browser has its saved skin and theme."""
        page = self.chrome.new_page()
        self.addCleanup(page.close)
        page.viewport(view["width"], view["height"], mobile=view["mobile"])
        page.before_each_load("localStorage.clear();" + "".join(
            f"localStorage.setItem({json.dumps(k)}, {json.dumps(v)});" for k, v in (storage or {}).items()))
        page.navigate(self.app.base + "/" + query)
        # Live narration only types once the page holds an open stream.
        page.wait_for("typeof evtSource !== 'undefined' && !!evtSource && evtSource.readyState === 1")
        return page

    def scroll_back(self, page: Page, top: int) -> None:
        """Scroll the feed back the way a reader does, once the page has
        settled at the newest line (a late scroll to the bottom would undo it)."""
        page.wait_for(_AFTER_FRAME % ("document.fonts.status === 'loaded' && " + _AT_NEWEST))
        page.js("document.getElementById('text-scroll').scrollTop = %d; true" % top)
        page.wait_for(_AFTER_FRAME % ("document.getElementById('text-scroll').scrollTop === %d" % top))

    def narrate(self, page: Page, text: str) -> None:
        """Send narration and wait until the page has typed all of it."""
        self.app.post("/chunk", {"text": text})
        page.wait_for("document.getElementById('text-content').textContent.includes(%s)"
                      % json.dumps(text.strip().split("\n")[-1]), timeout=60)

    def test_narration_shows_on_the_move_tab_above_the_input(self):
        page = self.visit("?char=Tester", PHONE)
        line = "Rain drums on the shutters while the fire burns low."
        self.narrate(page, line)
        b = page.js(_BOXES)
        self.assertIn(line, b["lastText"])
        self.assertGreater(b["feed"]["height"], 0, "the story feed is hidden on the phone")
        self.assertGreater(b["last"]["height"], 0)
        self.assertGreaterEqual(b["last"]["top"], 0, "the newest narration is off the top of the screen")
        self.assertLessEqual(b["last"]["bottom"], b["input"]["top"] + 1,
                             "the newest narration is not above the action box")
        self.assertLessEqual(b["feed"]["bottom"], b["input"]["top"] + 1,
                             "the feed runs under the action box")

    def test_opening_the_move_tab_shows_the_newest_line(self):
        # Enough history to scroll; sent before the page opens, so it replays at once.
        self.app.post("/chunk", {"text": "\n\n".join(_PARAGRAPHS)})
        page = self.visit("?char=Tester", PHONE)
        page.wait_for("document.querySelectorAll('#text-content .dm-block').length > 0")
        page.js(_TAB % "character")
        line = "A bell rings once across the water."
        self.narrate(page, line)            # arrives while the player reads the Sheet
        page.js(_TAB % "move")
        b = page.wait_for(_AFTER_FRAME % _BOXES)
        f = page.js(_FEED_SCROLL)
        self.assertGreater(f["scrollHeight"], f["clientHeight"] * 2, "the feed should have history to scroll")
        self.assertIn(line, b["lastText"])
        self.assertGreaterEqual(f["scrollTop"] + f["clientHeight"], f["scrollHeight"] - 2,
                                "the Move tab did not open at the newest line")
        self.assertLessEqual(b["last"]["bottom"], b["feed"]["bottom"] + 1)

    def test_a_reader_who_scrolled_back_keeps_their_place(self):
        self.app.post("/chunk", {"text": "\n\n".join(_PARAGRAPHS)})
        page = self.visit("?char=Tester", PHONE)
        page.wait_for("document.querySelectorAll('#text-content .dm-block').length > 0")
        self.scroll_back(page, 300)   # re-reading
        page.js(_TAB % "character")
        page.js(_TAB % "move")
        f = page.wait_for(_AFTER_FRAME % _FEED_SCROLL)
        self.assertEqual(f["scrollTop"], 300, "the feed lost the reader's place")

    def test_the_newest_line_stays_in_view_when_the_feed_gets_shorter(self):
        # The page gets shorter (a browser that resizes it for the on-screen
        # keyboard, a rotated phone) while the player reads at the bottom.
        self.app.post("/chunk", {"text": "\n\n".join(_PARAGRAPHS)})
        page = self.visit("?char=Tester", PHONE)
        page.wait_for("document.querySelectorAll('#text-content .dm-block').length > 0")
        page.wait_for(_AFTER_FRAME % _AT_NEWEST)
        before = page.js(_FEED_SCROLL)
        page.viewport(PHONE["width"], 520, mobile=True)
        page.wait_for(_AFTER_FRAME % "document.getElementById('text-scroll').clientHeight < %d" % before["clientHeight"])
        self.assertTrue(page.wait_for(_AFTER_FRAME % _AT_NEWEST, timeout=3), "the newest line slid out of view")

    def test_the_feed_follows_again_once_it_reopens_at_the_newest_line(self):
        # A reader scrolled back, then the DM cleared the screen while the
        # Roll tab was open: back on Move the feed opens at the newest line,
        # and keeps it in view when the action box grows.
        self.app.post("/chunk", {"text": "\n\n".join(_PARAGRAPHS)})
        page = self.visit("?char=Tester", PHONE)
        page.wait_for("document.querySelectorAll('#text-content .dm-block').length > 0")
        self.scroll_back(page, 0)
        page.js(_TAB % "roll")
        self.app.post("/clear", {})
        page.wait_for("!document.querySelector('#text-content .dm-block')")
        for _ in range(3):
            self.app.post("/chunk", {"text": " ".join(_PARAGRAPHS[:3]), "npc": "Ferryman"})
        page.wait_for("document.querySelectorAll('#text-content .npc-block').length === 3")
        page.js(_TAB % "move")
        page.wait_for(_AFTER_FRAME % _AT_NEWEST)
        page.js(_TYPE_MOVE % json.dumps(_LONG_MOVE))
        self.assertTrue(page.wait_for(_AFTER_FRAME % _AT_NEWEST, timeout=3), "the newest line slid under the action box")

    def test_a_tab_switch_as_a_new_block_scrolls_in_keeps_the_feed_at_the_newest_line(self):
        # A dice request opens the Roll tab on its own, often just as a new
        # block lands and the feed moves down to it.
        self.app.post("/chunk", {"text": "\n\n".join(_PARAGRAPHS)})
        page = self.visit("?char=Tester", PHONE)
        page.wait_for("document.querySelectorAll('#text-content .dm-block').length > 0")
        page.wait_for(_AFTER_FRAME % _AT_NEWEST)
        page.js(_ROLL_ON_NEXT_SCROLL)
        self.app.post("/chunk", {"text": " ".join(["Steady now, the far bank is close and the eddies "
                                                   "here will spin us if you lean."] * 6), "npc": "Ferryman"})
        page.wait_for("window.__switched === true")
        page.js(_TAB % "move")
        self.assertTrue(page.wait_for(_AFTER_FRAME % _AT_NEWEST, timeout=3), "the feed reopened above the newest line")

    def test_the_action_box_grows_with_a_long_move(self):
        page = self.visit("?char=Tester", PHONE)
        empty = page.js(_BOXES)["input"]["height"]
        page.js(_TYPE_MOVE % json.dumps(_LONG_MOVE))
        b = page.wait_for(_AFTER_FRAME % _BOXES)
        self.assertGreater(b["input"]["height"], empty + 30, "the action box did not grow with the move")
        self.assertLessEqual(b["input"]["height"], 0.3 * PHONE["height"] + 1, "the action box took the story's room")
        self.assertLessEqual(b["feed"]["bottom"], b["input"]["top"] + 1)

    def test_the_phone_types_slower_than_the_desktop(self):
        # The delay the typewriter is set to, not a stopwatch on the screen: a
        # busy CI runner drops frames and squeezes the measured gap between
        # the two, while the setting is what decides how fast the story types.
        delay = {}
        for name, query, view in (("desktop", "", DESKTOP), ("phone", "?char=Tester", PHONE)):
            self.app.post("/clear", {})
            page = self.visit(query, view)
            self.narrate(page, "The ferry rope creaks as the current takes the boat.")
            delay[name] = page.js("charDelay")
        self.assertGreaterEqual(delay["phone"], 1.5 * delay["desktop"], delay)

    def test_a_remembered_type_speed_does_not_speed_up_the_phone(self):
        # The browser remembers the Type Speed picked on the full display, but
        # the phone has no control to change it back, so it keeps its own.
        page = self.visit("?char=Tester", PHONE, {"dnd-type-speed": "Instant"})
        page.js(_TYPING_CLOCK)
        self.narrate(page, "Gulls wheel over the harbour wall.")
        self.assertGreater(page.js("window.__msPerChar()") or 0, 50, "the phone typed at the remembered speed")

    def test_a_line_that_follows_the_narration_waits_for_the_slower_typing(self):
        # An NPC line sent right behind the narration waits until the
        # narration has typed out. At the phone's pace this one takes about
        # 9 s, longer than the display waits at the desktop's pace (8 s).
        page = self.visit("?char=Tester", PHONE)
        page.js(_SNAP_WATCH)
        line = ("The ferryman counts your coins twice, bites one, and finally waves you aboard "
                "while the river slaps hard against the hull of the boat.")
        self.app.post("/chunk", {"text": line})
        self.app.post("/chunk", {"text": "Mind the rope.", "npc": "Ferryman"})
        page.wait_for("!!document.querySelector('#text-content .npc-block')", timeout=60)
        # The waiting line's valve snaps the rest of the narration onto the
        # screen (instantFlush) when it gives up, after the default wait
        # scaled by the slower typing: 16 s on the phone. A runner too busy to
        # type the line in that time snaps it legitimately, and so does a page
        # the browser reports hidden (typeNextChar renders a hidden tab's text
        # at once), which can happen on a CI runner. What is checked is how
        # long the line had waited when the VALVE snapped it: the bug this
        # guards (the wait left at the desktop's 8 s) snaps at 8 s, and a
        # slower runner can only make the wait longer.
        snaps = page.js("window.__snaps")
        floor = page.js("PENDING_BLOCK_MAX * charDelay / DEFAULT_CHAR_DELAY") - 1000
        early = [s for s in snaps if s["valve"] and s["waited"] < floor]
        self.assertEqual(early, [], f"the valve snapped the rest of the narration on before "
                                    f"the phone's {floor + 1000} ms wait: {snaps}")
        self.assertIn(line, page.js("document.getElementById('text-content').textContent"))

    def test_the_new_text_pill_sits_above_the_input_on_move_only(self):
        self.app.post("/chunk", {"text": "\n\n".join(_PARAGRAPHS)})
        page = self.visit("?char=Tester", PHONE)
        page.wait_for("document.querySelectorAll('#text-content .dm-block').length > 0")
        self.scroll_back(page, 0)     # reading back
        self.narrate(page, "Hooves on the bridge, coming fast.")
        pill = page.wait_for(_PILL)
        b = page.js(_BOXES)
        self.assertLessEqual(pill["bottom"], b["input"]["top"], "the pill covers the action box")
        self.assertGreaterEqual(pill["top"], b["feed"]["top"])
        self.assertLessEqual(pill["bottom"], b["feed"]["bottom"], "the pill hangs below the feed")
        under = page.js(_UNDER_FEED)
        self.assertAlmostEqual(under["next"] - b["feed"]["bottom"], under["gap"], delta=1,
                               msg="the pill takes room between the feed and the next section")
        self.assertLessEqual(abs((pill["left"] + pill["right"]) / 2 - 390 / 2), 2, "the pill is off centre")
        page.js(_TAB % "roll")
        self.assertEqual(page.js(_SHOWN % '["new-content-pill"]'), {"new-content-pill": False},
                         "the pill floats over the Roll tab")
        page.js(_TAB % "move")
        page.wait_for(_PILL)                    # still unread, so still offered
        page.js("document.getElementById('new-content-pill').click(); true")
        page.wait_for(_AFTER_FRAME % _AT_NEWEST, timeout=3)

    def test_the_story_is_readable_in_every_skin_and_theme(self):
        self.app.post("/chunk", {"text": "Snow settles on the shrine steps."})
        self.app.post("/chunk", {"text": "Who goes there?", "npc": "Guard"})
        self.app.post("/chunk", {"text": "I raise my lantern.", "player": "Tester"})
        # "base" is the feed's own colour, which anything without a colour of its own inherits.
        kinds = {"narration": ".dm-block p", "NPC": ".npc-block p", "player": ".player-block p", "base": ""}
        for skin in ("vellum", "editorial"):
            for theme in ("dark", "light"):
                with self.subTest(skin=skin, theme=theme):
                    page = self.visit("?char=Tester", PHONE, {"dnd-skin": skin, "dnd-theme": theme})
                    page.wait_for("!!document.querySelector('#text-content .player-block p')")
                    self.assertEqual(page.js(_SHOWN % '["text-scroll"]'), {"text-scroll": True})
                    ratios = {k: round(page.js(_CONTRAST % json.dumps(sel)), 2) for k, sel in kinds.items()}
                    self.assertGreaterEqual(min(ratios.values()), 4.5, f"contrast (x:1) {ratios}")

    def test_the_other_phone_tabs_hide_the_feed(self):
        page = self.visit("?char=Tester", PHONE)
        self.narrate(page, "Frost crackles along the rail of the bridge.")
        for tab, pane in (("roll", "dice-pad"), ("character", "character-pane")):
            with self.subTest(tab=tab):
                page.js(_TAB % tab)
                shown = page.js(_SHOWN % json.dumps(["text-scroll", pane]))
                self.assertEqual(shown, {"text-scroll": False, pane: True})

    def test_the_desktop_layout_is_unchanged(self):
        for skin in ("vellum", "editorial"):
            with self.subTest(skin=skin):
                page = self.visit("", DESKTOP, {"dnd-skin": skin})
                self.narrate(page, "Lanterns sway over the market in the evening wind.")
                d = page.js(_DESKTOP_FEED)
                self.assertEqual(d["skin"], "" if skin == "vellum" else skin)
                self.assertEqual(d["feedParent"], "BODY")
                self.assertEqual(d["pillAfterFeed"], True)
                self.assertEqual(d["position"], "fixed")
                self.assertIsNone(d["tabSection"])


#: Older story for the feed to scroll through.
_PARAGRAPHS = [
    f"Hour {i}: the road bends past a ruined mill, a fence of grey stakes, and a field "
    f"of thistles where crows argue over something they found in the furrows." for i in range(1, 13)
]
#: Taps a phone tab the way a player does.
_TAB = "document.querySelector('.dp-tab[data-tab=\"%s\"]').click(); true"
#: A move long enough to grow the action box to its limit.
_LONG_MOVE = ("I wade into the shallows, keep the lantern low, and wave the ferryman over. "
              "If he balks, I hold up the silver and point at the far bank. ") * 3
#: Types a move into the action box, as the keyboard does.
_TYPE_MOVE = r"""(t => { t.focus(); t.value = %s; t.dispatchEvent(new Event('input', { bubbles: true })); return true; })
(document.getElementById('player-input-text'))"""
#: Evaluates the expression after the next frame has been drawn.
_AFTER_FRAME = "new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r(%s))))"
#: Times the typewriter: the median gap between one more character appearing
#: in the feed and the next.
_TYPING_CLOCK = r"""(() => {
  const feed = document.getElementById('text-content');
  const marks = [];
  new MutationObserver(() => {
    const n = feed.textContent.length, last = marks[marks.length - 1];
    if (!last || n > last[1]) marks.push([performance.now(), n]);
  }).observe(feed, { childList: true, subtree: true, characterData: true });
  window.__msPerChar = () => {
    const gaps = [];
    for (let i = 2; i < marks.length; i++)   // from the 2nd char: the 1st opens the block
      gaps.push((marks[i][0] - marks[i - 1][0]) / (marks[i][1] - marks[i - 1][1]));
    gaps.sort((a, b) => a - b);
    return gaps[Math.floor(gaps.length / 2)];
  };
  return true;
})()"""
#: Records each time the typewriter is snapped to the end before a
#: non-narration block lands (an instantFlush() with characters still queued;
#: with none queued it is a no-op, which every inserted block makes): how long
#: the waiting block had been held, in ms, and whether the pending-block
#: valve (its `tick`) made the call. Empty when the narration typed out.
_SNAP_WATCH = r"""(() => {
  const feed = document.getElementById('text-content');
  const flush = window.instantFlush;
  window.__snaps = [];
  window.instantFlush = function () {
    if (charQueue.length > 0 && !feed.querySelector('.npc-block'))
      window.__snaps.push({waited: _pendingSince ? Date.now() - _pendingSince : -1,
                           valve: /\btick\b/.test(new Error().stack || ""),
                           hidden: document.hidden});
    return flush.apply(this, arguments);
  };
  return true;
})()"""
#: Taps the Roll tab on the feed's first scroll after an NPC block lands.
_ROLL_ON_NEXT_SCROLL = r"""(() => {
  const feed = document.getElementById('text-scroll'), content = document.getElementById('text-content');
  const obs = new MutationObserver(() => {
    if (!content.querySelector('.npc-block')) return;
    obs.disconnect();
    feed.addEventListener('scroll', () => {
      document.querySelector('.dp-tab[data-tab="roll"]').click();
      window.__switched = true;
    }, { once: true });
  });
  obs.observe(content, { childList: true, subtree: true });
  return true;
})()"""
#: Where the margin box of the first rendered section after the pill starts
#: (the turn status hides while there is nothing to report), and the spacing
#: between Move's sections.
_UNDER_FEED = r"""(s => { while (s && !s.getClientRects().length) s = s.nextElementSibling;
  return { next: s.getBoundingClientRect().top - parseFloat(getComputedStyle(s).marginTop),
           gap: parseFloat(getComputedStyle(document.getElementById('input-body')).rowGap) }; })
(document.getElementById('new-content-pill').nextElementSibling)"""
#: Which of the given element ids are on screen (rendered with a size).
_SHOWN = r"""(ids => Object.fromEntries(ids.map(id => {
  const el = document.getElementById(id);
  return [id, !!el && el.getClientRects().length > 0 && el.getBoundingClientRect().height > 0];
})))(%s)"""
#: The "New ↓" pill's box once it is fully shown, else null.
_PILL = r"""(() => { const p = document.getElementById('new-content-pill');
  if (!p.classList.contains('visible') || getComputedStyle(p).opacity !== '1') return null;
  const b = p.getBoundingClientRect();
  return { top: b.top, bottom: b.bottom, left: b.left, right: b.right }; })()"""
#: Contrast ratio (WCAG) between the feed text matching a selector and the
#: first ancestor background that is at least half opaque.
_CONTRAST = r"""(sel => {
  const rgba = c => (c.match(/[\d.]+/g) || []).map(Number);
  const lum = ([r, g, b]) => [r, g, b].map(v => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; })
                                       .reduce((s, v, i) => s + v * [0.2126, 0.7152, 0.0722][i], 0);
  const p = document.querySelector('#text-content ' + sel);
  let el = p, bg = null;
  while (el && !bg) { const c = rgba(getComputedStyle(el).backgroundColor);
                      if (c.length >= 3 && (c.length < 4 || c[3] >= 0.5)) bg = c; el = el.parentElement; }
  const a = lum(rgba(getComputedStyle(p).color)), b = lum(bg || [255, 255, 255]);
  return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
})(%s)"""
#: Where the desktop feed lives and how it is laid out.
_DESKTOP_FEED = r"""(() => {
  const f = document.getElementById('text-scroll');
  return { skin: document.documentElement.getAttribute('data-skin') || '',
           feedParent: f.parentElement.tagName,
           pillAfterFeed: f.nextElementSibling === document.getElementById('new-content-pill'),
           position: getComputedStyle(f).position,
           tabSection: f.getAttribute('data-tab-section') };
})()"""
_AT_NEWEST = r"""(f => f.scrollTop + f.clientHeight >= f.scrollHeight - 2)(document.getElementById('text-scroll'))"""
_FEED_SCROLL = r"""(() => { const f = document.getElementById('text-scroll');
  return { scrollTop: f.scrollTop, scrollHeight: f.scrollHeight, clientHeight: f.clientHeight }; })()"""


if __name__ == "__main__":
    unittest.main()
