"""The phone's Move tab keeps its controls compact, so the story gets the screen.

WHY
===
On a 390x844 phone the Move tab gave the story feed barely half the screen.
Under it sat a boxed "Your move" hint shown whenever nothing was sent, 48px
tabs, a 48px Stage button, a 9px gap between every section, and a Full Display
button fixed to the bottom-left corner of every tab, where on the Sheet tab it
covers the sheet's text.

What this checks is geometry and visibility: what is shown, where it lands and
how tall it is. None of it can be read from the source, so the page is
rendered by the real app in headless Chrome, fed the way a table feeds it
(`/stats`, `/chunk`, a move staged from the phone), and measured.

These tests drive headless Chrome through tests/chrome_harness.py. They skip
when Chrome is missing, and for now on Windows.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from chrome_harness import (CHROME, WEB_FONTS, AppServer, Chrome, load_display_app,  # noqa: E402
                            untried_on_windows)


# ── The app, fed like a table feeds it ───────────────────────────────────────

PARTY = [
    {"name": "Aldric", "race": "Human", "class": "Fighter", "level": 5,
     "hp": {"current": 31, "max": 44}, "ac": 18},
    {"name": "Mira", "race": "Elf", "class": "Wizard", "level": 5,
     "hp": {"current": 22, "max": 27}, "ac": 13},
]

NARRATION = [
    "The ferry slides out of the reeds with no one at the pole. Its lantern swings, "
    "though there is no wind, and the water under it is black and still.",
    "Beyond the river the mill stands dark. Smoke still curls from its chimney, thin "
    "and grey, and the wheel turns slowly against the current.",
    "The door creaks open a hand's width, and stays there. Mud and river smell drift "
    "out with the warm air, and something else: woodsmoke, and bread.",
]

#: The newest paragraph ends with this; the page is ready once it is on screen.
LAST_WORDS = "woodsmoke, and bread."

#: The web font each skin's controls are set in: the tests that measure under
#: the web fonts skip when it could not be fetched.
_SKIN_FONT = {"vellum": "Cinzel", "editorial": "Syne"}

#: A phone's device id, as the phone sends it with a move.
PHONE_DEVICE = {"X-DND-Device": "phone-compact-test"}


class _App:
    """The real display app on a free port, its runtime files and campaign
    root in a temp dir, so a test run never touches a real table's."""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dnd-phone-compact-app-")
        root = Path(self._tmp.name)
        # The page posts settings on load: keep every write in the temp dir.
        self._env = mock.patch.dict(os.environ, {"DND_CAMPAIGN_ROOT": str(root),
                                                 "DND_RUNTIME_DIR": str(root / ".runtime")})
        self._env.start()
        try:
            self.m = load_display_app(root / ".runtime")
            self.client = self.m.app.test_client()
            assert self.client.post("/stats", json={"replace_players": True, "players": PARTY}).status_code == 204
            for para in NARRATION:
                assert self.client.post("/chunk", json={"text": para}).status_code == 204
            self.server = AppServer(self.m.app)
        except BaseException:
            self._env.stop()
            self._tmp.cleanup()
            raise
        self.base = self.server.base

    def reset(self) -> None:
        """Nothing staged or queued for the DM, and a fresh request budget:
        the test and the phone both post from 127.0.0.1, which the app limits
        to 20 a minute."""
        with self.m._staged_lock:
            self.m._staged.clear()
        with self.m._queue_status_lock:
            self.m._queue_status.clear()
        self.m._rate_buckets.clear()

    def close(self) -> None:
        self.server.close()
        self._env.stop()
        self._tmp.cleanup()


#: Waits until the phone is bound, the stream has delivered the party and the
#: narration, then for fonts and two frames, so measured layout has settled.
_READY_JS = r"""
new Promise(done => {
  const t0 = Date.now();
  const ok = () => document.body.classList.contains('input-only')
    && typeof evtSource !== 'undefined' && !!evtSource && evtSource.readyState === 1
    && document.querySelectorAll('#char-tabs .char-tab').length > 1
    && document.getElementById('text-content').textContent.includes(LAST_WORDS);
  (function poll() {
    if (ok() || Date.now() - t0 > 15000) {
      const s = document.createElement('style');   // measure end states, not transitions
      s.textContent = '*,*::before,*::after{transition:none!important;animation:none!important}';
      document.head.appendChild(s);
      document.fonts.ready.then(() => requestAnimationFrame(() => requestAnimationFrame(
        () => setTimeout(() => done(ok()), 100))));
    } else setTimeout(poll, 50);
  })();
})
"""

#: Two frames, so a change has been laid out and drawn.
_SETTLE_JS = "new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(r, 50))))"

#: The box of each element id that is on screen (shown, with a size), else null.
_BOXES_JS = r"""
(ids => Object.fromEntries(ids.map(id => {
  const el = document.getElementById(id);
  if (!el || !el.checkVisibility({opacityProperty: true, visibilityProperty: true})) return [id, null];
  const b = el.getBoundingClientRect();
  if (!b.width || !b.height) return [id, null];
  return [id, {l: b.left, t: b.top, r: b.right, b: b.bottom, w: b.width, h: b.height,
               cy: (b.top + b.bottom) / 2}];
})))(IDS)
"""


#: Height of each tab and of the footer's buttons, whether each label fits on
#: one line, and where the footer row ends.
_CONTROLS_JS = r"""
(() => {
  const els = [...document.querySelectorAll('.dp-tab')].map(t => ['tab ' + t.dataset.tab, t])
    .concat(['skip-turn-btn', 'stage-btn'].map(id => [id, document.getElementById(id)]));
  // Rendered lines of a label: the distinct tops of its text's line boxes.
  const lines = el => { const r = document.createRange(); r.selectNodeContents(el);
    return new Set([...r.getClientRects()].filter(x => x.width).map(x => Math.round(x.top))).size; };
  const controls = {};
  for (const [name, el] of els) {
    const b = el.getBoundingClientRect();
    controls[name] = { h: b.height,
                       oneLine: lines(el) === 1 && el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight };
  }
  const footer = document.getElementById('input-footer'), cs = getComputedStyle(footer);
  const fb = footer.getBoundingClientRect();
  const row = [...footer.children].filter(e => e.checkVisibility()).map(e => e.getBoundingClientRect());
  return { controls,
           row: { left: Math.min(...row.map(b => b.left)), right: Math.max(...row.map(b => b.right)),
                  innerLeft: fb.left + parseFloat(cs.paddingLeft), innerRight: fb.right - parseFloat(cs.paddingRight) } };
})()
"""

#: Width and height of each tab and footer button, named as in _CONTROLS_JS.
_TARGETS_JS = r"""
Object.fromEntries([...document.querySelectorAll('.dp-tab')].map(t => ['tab ' + t.dataset.tab, t])
  .concat(['skip-turn-btn', 'stage-btn'].map(id => [id, document.getElementById(id)]))
  .map(([n, el]) => { const b = el.getBoundingClientRect(); return [n, {w: b.width, h: b.height}]; }))
"""

#: Every rendered element's box, font size and display (as in
#: tests/test_desktop_layout.py).
_FINGERPRINT_JS = r"""
[...document.body.querySelectorAll('*')].map(el => {
  const b = el.getBoundingClientRect(), cs = getComputedStyle(el);
  if (!b.width || !b.height || cs.visibility === 'hidden') return null;
  return [el.tagName + '#' + el.id + '.' + el.className, Math.round(b.left), Math.round(b.top),
          Math.round(b.width), Math.round(b.height), cs.fontSize, cs.display];
}).filter(Boolean)
"""

#: The fingerprint with this change's style block switched off.
_WITHOUT_COMPACT_JS = r"""
new Promise(done => {
  const st = document.getElementById('phone-compact');
  if (st) st.disabled = true;
  requestAnimationFrame(() => requestAnimationFrame(() => {
    const out = FINGERPRINT;
    if (st) st.disabled = false;
    done(out);
  }));
})
"""

#: An element's text, background opacity, font size and border width, and the contrast
#: ratio (WCAG) of its text, blended at its opacity, against the first
#: ancestor background that is at least half opaque.
_LOOK_FN = r"""
(el => { const cs = getComputedStyle(el);
  const rgba = c => { const v = (c.match(/[\d.]+/g) || []).map(Number); return v.length ? [...v.slice(0, 3), v.length > 3 ? v[3] : 1] : [0, 0, 0, 0]; };
  const lum = ([r, g, b]) => [r, g, b].map(v => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; })
                                       .reduce((s, v, i) => s + v * [0.2126, 0.7152, 0.0722][i], 0);
  let p = el, bg = null;
  while (p && !bg) { const c = rgba(getComputedStyle(p).backgroundColor); if (c[3] >= 0.5) bg = c; p = p.parentElement; }
  bg = bg || [255, 255, 255, 1];
  const fg = rgba(cs.color), a = fg[3] * parseFloat(cs.opacity);
  const ink = [0, 1, 2].map(i => fg[i] * a + bg[i] * (1 - a));
  const L1 = lum(ink), L2 = lum(bg);
  return { text: el.textContent, bgAlpha: rgba(cs.backgroundColor)[3], fontSize: parseFloat(cs.fontSize),
           border: parseFloat(cs.borderTopWidth) + parseFloat(cs.borderBottomWidth),
           contrast: (Math.max(L1, L2) + 0.05) / (Math.min(L1, L2) + 0.05) }; })"""
_LOOK_JS = _LOOK_FN + "(document.getElementById(%s))"
#: Parts of a line (the elements a CSS selector matches) that sit on the same
#: line as the part before them with less than 4px between: [[text, text], ...].
_RUN_TOGETHER_JS = r"""
(els => { const out = [];
  for (let i = 1; i < els.length; i++) {
    const a = els[i - 1].getClientRects(), b = els[i].getClientRects();
    if (!a.length || !b.length) continue;
    const end = a[a.length - 1], start = b[0];
    if (Math.abs(end.top - start.top) < 2 && start.left - end.right < 4)
      out.push([els[i - 1].textContent, els[i].textContent]);
  }
  return out; })([...document.querySelectorAll(%s)])
"""
#: The same for every element a CSS selector matches.
_LOOKS_JS = "[...document.querySelectorAll(%s)].map(" + _LOOK_FN + ")"


def _distance(a: dict, b: dict) -> float:
    """The gap between two boxes: 0 if they touch or overlap."""
    dx = max(0.0, a["l"] - b["r"], b["l"] - a["r"])
    dy = max(0.0, a["t"] - b["b"], b["t"] - a["b"])
    return (dx * dx + dy * dy) ** 0.5


def _overlap(a: dict, b: dict) -> bool:
    return (a["l"] < b["r"] - 1 and b["l"] < a["r"] - 1
            and a["t"] < b["b"] - 1 and b["t"] < a["b"] - 1)


@unittest.skipUnless(CHROME, "Chrome not found (set CHROME_BIN)")
@untried_on_windows
class PhoneCompactTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _App()
        try:
            cls.chrome = Chrome()
        except BaseException:
            cls.app.close()
            raise
        cls.page = cls.chrome.page
        cls.page.block_urls(WEB_FONTS)     # keep the page offline, its fonts the fallbacks

    @classmethod
    def tearDownClass(cls) -> None:
        cls.page.navigate("about:blank")   # drops the page's /stream connection
        cls.chrome.close()
        cls.app.close()

    #: Whether the web fonts can be fetched from here, once asked.
    _web_fonts_reachable: "bool | None" = None

    def font_sets(self):
        """Widths and heights follow the font, so a layout must hold under
        whatever a phone draws. Yields "fallback" with the web fonts blocked,
        as on a device that cannot fetch them, then "web" with the skins'
        web fonts allowed, unless they cannot be fetched from here (that
        case is a skipped subtest). A page opened in between uses that set."""
        yield "fallback"
        self.page.block_urls([])
        self.addCleanup(self._block_web_fonts)
        if not self.web_fonts_reachable():
            with self.subTest(fonts="web"):
                self.skipTest("the web fonts cannot be fetched from here")
            return
        yield "web"

    def web_fonts_reachable(self) -> bool:
        """Ask once, within 3 s: offline, a page that links them can wait on
        the lookup far longer than the tests wait for it."""
        cls = type(self)
        if cls._web_fonts_reachable is None:
            cls._web_fonts_reachable = bool(self.page.js(
                "Promise.race([fetch('https://fonts.googleapis.com/css2?family=Syne:wght@800',"
                " {mode: 'no-cors', cache: 'no-store'}).then(() => true, () => false),"
                " new Promise(r => setTimeout(() => r(false), 3000))])"))
        return cls._web_fonts_reachable

    def _block_web_fonts(self) -> None:
        """Block the web fonts again, and drop the ones fetched from the
        cache, so the next test's fallback run gets none."""
        self.page.block_urls(WEB_FONTS)
        self.page.send("Network.clearBrowserCache")

    def use_font_set(self, fonts: str, family: str) -> None:
        """Skip unless the page drew with `fonts`, judged by the web font
        `family`: under the web set it may not have been fetched, and on a
        slow machine a page once loaded it under the fallback set, before
        the block took effect. The other set covers either case. (Not
        document.fonts.check(), which is true for a family the page never
        got an @font-face for.)"""
        loaded = self.page.js(
            "document.fonts.ready.then(() => [...document.fonts].some(f =>"
            " f.family.replace(/[\"']/g, '') === %s && f.status === 'loaded'))" % json.dumps(family))
        if fonts == "fallback" and loaded:
            self.skipTest(f"the web font {family} got through the block")
        if fonts == "web" and not loaded:
            self.skipTest(f"the web font {family} could not be loaded")

    def setUp(self) -> None:
        self.app.reset()

    def phone(self, skin: str = "vellum", theme: str = "dark", width: int = 390, height: int = 844,
              tab: str = "move") -> None:
        """Open a phone bound to Aldric at this size, skin and theme, on `tab`."""
        self.visit("?char=Aldric", width, height, skin, theme, mobile=True)
        self.tab(tab)

    def visit(self, query: str, width: int, height: int, skin: str, theme: str, mobile: bool) -> None:
        c = self.page
        c.viewport(width, height, mobile=mobile)
        c.navigate(self.app.base + "/ping")
        c.wait_for("location.pathname === '/ping' && document.readyState === 'complete'")
        c.js("localStorage.clear(); localStorage.setItem('dnd-skin', %s); localStorage.setItem('dnd-theme', %s)"
             % (json.dumps(skin), json.dumps(theme)))
        c.navigate(self.app.base + "/" + query)
        c.wait_for("location.pathname === '/' && document.readyState === 'complete'")
        ready = _READY_JS.replace("LAST_WORDS", json.dumps(LAST_WORDS))
        if not mobile:
            ready = ready.replace("document.body.classList.contains('input-only')",
                                  "!document.body.classList.contains('input-only')")
        self.assertTrue(c.js(ready), "the page never received the party and the narration")

    def tab(self, name: str) -> None:
        """Tap a phone tab, as a player does."""
        self.page.js("document.querySelector('.dp-tab[data-tab=%s]').click()" % json.dumps(name))
        self.page.js(_SETTLE_JS)

    def boxes(self, *ids: str) -> dict:
        return self.page.js(_BOXES_JS.replace("IDS", json.dumps(list(ids))))

    def pick_aldric(self) -> None:
        """Tap Aldric's character tab, which also shows Skip Turn."""
        self.page.js("document.querySelector('#char-tabs .char-tab[data-char=\"Aldric\"]').click()")
        self.page.js(_SETTLE_JS)

    def send_move(self, text: str) -> None:
        """Pick Aldric's tab, type a move and tap Stage, as the player does.
        With one of two players ready the move waits for the other, so the
        phone stays on "sent"."""
        c = self.page
        self.pick_aldric()
        c.js("(t => { t.value = %s; t.dispatchEvent(new Event('input', {bubbles: true})); })"
               "(document.getElementById('player-input-text'))" % json.dumps(text))
        c.js("document.getElementById('stage-btn').click()")
        c.wait_for("document.getElementById('phone-status').dataset.state === 'sent'")
        c.js(_SETTLE_JS)

    # ── Full Display ─────────────────────────────────────────────────────────

    def open_settings(self) -> None:
        """Tap ⚙, as a player does, so its menu opens."""
        self.page.js("document.getElementById('ph-set-toggle').click()")
        self.page.js(_SETTLE_JS)

    def test_full_display_is_in_the_settings_menu(self):
        """Full Display, rarely used, leaves the phone view (and loses a draft
        not yet staged). It was fixed to the screen's bottom-left corner on
        every tab, under Stage's row on Move and over the sheet's text on
        Sheet. It is a row of the ⚙ menu now, on every tab."""
        for skin in ("vellum", "editorial"):
            with self.subTest(skin=skin):
                self.phone(skin)
                for tab in ("move", "roll", "character", "notes"):
                    self.tab(tab)
                    self.assertIsNone(self.boxes("full-mode-btn")["full-mode-btn"],
                                      f"Full Display shows on the {tab} tab")
                    self.open_settings()
                    b = self.boxes("full-mode-btn", "ph-set-menu")
                    self.assertIsNotNone(b["full-mode-btn"], f"Full Display is not in the menu on {tab}")
                    full, menu = b["full-mode-btn"], b["ph-set-menu"]
                    self.assertTrue(menu["l"] <= full["l"] and full["r"] <= menu["r"]
                                    and menu["t"] <= full["t"] and full["b"] <= menu["b"],
                                    "Full Display is outside the menu")
                    self.open_settings()   # and closes it again

    def test_full_display_reads_like_the_menus_other_rows(self):
        """As a corner overlay Full Display was dimmed to half opacity. In the
        menu it is a row like Theme, and it reads in every skin and theme."""
        row = ("(el => { const cs = getComputedStyle(el), b = el.getBoundingClientRect();"
               " return [cs.fontFamily, cs.fontSize, cs.color, Math.round(b.height)]; })(document.getElementById(%s))")
        for skin in ("vellum", "editorial"):
            for theme in ("dark", "light"):
                with self.subTest(skin=skin, theme=theme):
                    self.phone(skin, theme)
                    self.open_settings()
                    full, theme_row = self.page.js(row % "'full-mode-btn'"), self.page.js(row % "'ph-theme-opt'")
                    self.assertEqual(full[:3], theme_row[:3], "Full Display is styled unlike the menu's rows")
                    self.assertAlmostEqual(full[3], theme_row[3], delta=2, msg="Full Display's row is a different size")
                    look = self.page.js(_LOOK_JS % "'full-mode-btn'")
                    self.assertGreaterEqual(look["contrast"], 4.5, "Full Display's label is hard to read")

    def test_every_settings_row_is_one_full_size_target(self):
        """The ⚙ menu's rows took their height from their text, so it changed
        with the font: on a Mac's fonts Full Display's row was 43px and
        Style's 50px, on Linux's Full Display's 42px and Theme's 45px. Each
        row is one touch target of one height, at least 44px, under the
        fallback fonts and the web fonts."""
        rows = ("[...document.querySelectorAll('#ph-set-menu .ph-set-opt')]"
                ".filter(r => r.getClientRects().length).map(r => [r.id, r.getBoundingClientRect().height])")
        for fonts in self.font_sets():
            for skin in ("vellum", "editorial"):
                with self.subTest(fonts=fonts, skin=skin):
                    self.phone(skin)
                    self.open_settings()
                    self.use_font_set(fonts, "Syne")   # the menu's font, in both skins
                    seen = self.page.js(rows)
                    self.assertGreaterEqual(len(seen), 3, f"the menu shows too few rows: {seen}")
                    self.assertEqual(len({round(h, 1) for _, h in seen}), 1, f"the menu's rows differ in height: {seen}")
                    self.assertGreaterEqual(min(h for _, h in seen), 44, f"a row of the menu is a small target: {seen}")

    def test_nothing_that_leaves_the_page_or_ends_the_turn_is_near_stage(self):
        """Stage is tapped for every move. A slip onto Skip Turn skips the turn,
        which can complete the round and lose the move being typed; a slip
        onto Full Display leaves the page and loses the draft. Each sits at
        least a fingertip (44px) from Stage, upright and in landscape, under
        the fallback fonts and the web fonts, which set the buttons' widths."""
        for fonts in self.font_sets():
            for skin in ("vellum", "editorial"):
                for width, height in ((360, 640), (640, 360)):
                    with self.subTest(fonts=fonts, skin=skin, size=f"{width}x{height}"):
                        self.phone(skin, width=width, height=height)
                        self.use_font_set(fonts, _SKIN_FONT[skin])
                        self.pick_aldric()
                        self.open_settings()
                        b = self.boxes("skip-turn-btn", "full-mode-btn", "stage-btn")
                        for name in ("skip-turn-btn", "full-mode-btn"):
                            self.assertIsNotNone(b[name], f"{name} is not shown")
                            self.assertGreaterEqual(_distance(b[name], b["stage-btn"]), 44,
                                                    f"{name} sits within a slip of Stage")

    def test_moves_rolls_and_skips_have_full_size_targets(self):
        """Stage (every move), the tabs (every roll) and Skip Turn are tapped
        often or at a cost: each is at least 44px square on a 360x640 phone,
        and every label stays on one line."""
        for skin in ("vellum", "editorial"):
            with self.subTest(skin=skin):
                self.phone(skin, width=360, height=640)
                self.pick_aldric()
                controls = self.page.js(_CONTROLS_JS)["controls"]
                targets = [n for n in controls if n.startswith("tab ")] + ["stage-btn", "skip-turn-btn"]
                b = self.page.js(_TARGETS_JS)
                for name in targets:
                    self.assertGreaterEqual(b[name]["h"], 44 - 0.5, f"{name} is {b[name]['h']}px tall")
                    self.assertGreaterEqual(b[name]["w"], 44 - 0.5, f"{name} is {b[name]['w']}px wide")
                for name, c in controls.items():
                    self.assertTrue(c["oneLine"], f"{name}'s label does not fit on one line")

    def test_the_tabs_keep_their_side_room(self):
        """Only the tabs' height shrinks: their side padding, which the tab
        blocks set so every label fits beside ⚙, is what it is without this
        change."""
        sides = ("[...document.querySelectorAll('.dp-tab')].map(t => { const cs = getComputedStyle(t);"
                 " return [t.dataset.tab, cs.paddingLeft, cs.paddingRight]; })")
        without = ("(st => { if (st) st.disabled = true; const out = %s; if (st) st.disabled = false; return out; })"
                   "(document.getElementById('phone-compact'))" % sides)
        for skin in ("vellum", "editorial"):
            with self.subTest(skin=skin):
                self.phone(skin, width=360)
                self.assertEqual(self.page.js(sides), self.page.js(without))

    def test_the_footer_row_fits_a_phone(self):
        """Skip Turn and Stage sit on one row on a 390px and a 360px phone,
        each label on one line, nothing off the screen or overlapping, under
        the fallback fonts and the web fonts (editorial's Syne is much wider
        than its fallback)."""
        for fonts in self.font_sets():
            for skin in ("vellum", "editorial"):
                for width in (390, 360):
                    with self.subTest(fonts=fonts, skin=skin, width=width):
                        self.phone(skin, width=width)
                        self.use_font_set(fonts, _SKIN_FONT[skin])
                        self.pick_aldric()
                        seen = self.page.js(_CONTROLS_JS)
                        row, ids = seen["row"], ("skip-turn-btn", "stage-btn")
                        for name in ids:
                            self.assertTrue(seen["controls"][name]["oneLine"], f"{name}'s label breaks or is cut")
                        self.assertGreaterEqual(row["left"], row["innerLeft"] - 0.5, "the footer row runs off the left")
                        self.assertLessEqual(row["right"], row["innerRight"] + 0.5, "the footer row runs off the right")
                        b = self.boxes(*ids)
                        for i, one in enumerate(ids):
                            for other in ids[i + 1:]:
                                self.assertFalse(_overlap(b[one], b[other]), f"{one} overlaps {other}")
                        self.assertEqual(len({round(b[i]["cy"]) for i in ids}), 1, f"the row wraps on a {width}px phone")

    def test_the_settings_button_covers_no_tab_and_no_story(self):
        """The ⚙ button is fixed at the screen's top right, over the end of
        the bar there, which keeps that end free for it. It keeps to the
        lower tab bar instead of hanging over the story, and its menu still
        opens just under it. The tabs' widths follow the font, so this holds
        under the fallback fonts and the web fonts."""
        tabs = ("Object.fromEntries([...document.querySelectorAll('.dp-tab')].map(t => { const b = t.getBoundingClientRect();"
                " return [t.dataset.tab, {l: b.left, t: b.top, r: b.right, b: b.bottom}]; }))")
        for fonts in self.font_sets():
            for skin in ("vellum", "editorial"):
                for width in (390, 360):
                    with self.subTest(fonts=fonts, skin=skin, width=width):
                        self.phone(skin, width=width)
                        self.use_font_set(fonts, _SKIN_FONT[skin])
                        b = self.boxes("ph-set-toggle", "text-scroll")
                        gear, feed = b["ph-set-toggle"], b["text-scroll"]
                        self.assertGreaterEqual(gear["t"], 0, "the ⚙ button is off the screen")
                        for name, tab in self.page.js(tabs).items():
                            self.assertFalse(_overlap(gear, tab), f"the ⚙ button covers the {name} tab")
                        self.assertLessEqual(gear["b"], feed["t"], "the ⚙ button covers the story")
                        self.open_settings()
                        menu = self.boxes("ph-set-menu")["ph-set-menu"]
                        self.assertIsNotNone(menu, "the settings menu did not open")
                        self.assertGreaterEqual(menu["t"], gear["b"])
                        self.assertLessEqual(menu["t"], gear["b"] + 8, "the settings menu opens away from its button")

    def test_the_move_sections_sit_close_and_inside_the_panel(self):
        """Move's sections were 9px apart, plus 10px margins round the action
        box and 12px under the footer, and the action box ran 12px past the
        panel's right edge. They sit 4px apart now (the action box keeps 2px
        above and below), the box spans the panel, the footer ends at the
        panel's 6px bottom padding, and the feed's own padding is trimmed."""
        for skin in ("vellum", "editorial"):
            with self.subTest(skin=skin):
                self.phone(skin)
                b = self.boxes("char-tabs", "player-input-text", "input-footer", "input-body")
                inner = self.page.js("""(el => { const b = el.getBoundingClientRect(), cs = getComputedStyle(el);
                  return { l: b.left + parseFloat(cs.paddingLeft), r: b.right - parseFloat(cs.paddingRight) }; })
                  (document.getElementById('input-body'))""")
                box, footer = b["player-input-text"], b["input-footer"]
                self.assertGreaterEqual(box["l"], inner["l"] - 0.5, "the action box runs past the panel's left")
                self.assertLessEqual(box["r"], inner["r"] + 0.5, "the action box runs past the panel's right")
                self.assertLessEqual(box["t"] - b["char-tabs"]["b"], 6.5, "a wide gap above the action box")
                self.assertLessEqual(footer["t"] - box["b"], 6.5, "a wide gap under the action box")
                self.assertLessEqual(b["input-body"]["b"] - footer["b"], 6.5, "a wide margin under the footer")
                pad = self.page.js("(cs => [parseFloat(cs.paddingTop), parseFloat(cs.paddingBottom)])"
                                       "(getComputedStyle(document.getElementById('text-scroll')))")
                self.assertLessEqual(max(pad), 8, f"the feed keeps {pad}px of padding")

    def test_the_full_display_is_unchanged(self):
        """A guard: the TV/desktop view, its input panel open with a queued
        move, renders exactly as it does with this change's styles off."""
        self.assertEqual(self.app.client.post("/player-input/stage", headers=PHONE_DEVICE, json={
            "character": "Mira", "text": "I watch the window."}).status_code, 204)
        for skin in ("vellum", "editorial"):
            with self.subTest(skin=skin):
                self.visit("", 1440, 900, skin, "dark", mobile=False)
                self.page.wait_for("document.getElementById('staged-queue').textContent.includes('Mira')")
                self.page.js(_SETTLE_JS)
                with_change = self.page.js(_FINGERPRINT_JS)
                without = self.page.js(_WITHOUT_COMPACT_JS.replace("FINGERPRINT", _FINGERPRINT_JS.strip()))
                self.assertTrue(with_change)
                self.assertEqual(with_change, without)

    # ── Turn status and queue line ───────────────────────────────────────────

    def test_no_your_move_hint_while_nothing_is_sent(self):
        """The boxed "Your move — type your action below" hint stood between
        the story and the action box whenever the player had sent nothing,
        which is most of the time."""
        for skin in ("vellum", "editorial"):
            with self.subTest(skin=skin):
                self.phone(skin)
                self.assertEqual(self.page.js("document.getElementById('phone-status').dataset.state"), "compose")
                self.assertIsNone(self.boxes("phone-status")["phone-status"], "the idle hint is shown")

    def test_a_sent_move_is_one_plain_readable_line(self):
        """Once a move is on its way the status says so, as one line of 11-12px
        text that reads in every skin and theme, rather than a 68px box. The
        line's width follows the font, so it stays one line under the
        fallback fonts and the web fonts."""
        for fonts in self.font_sets():
            for skin in ("vellum", "editorial"):
                for theme in ("dark", "light"):
                    with self.subTest(fonts=fonts, skin=skin, theme=theme):
                        self.app.reset()
                        self.phone(skin, theme)
                        self.use_font_set(fonts, _SKIN_FONT[skin])
                        self.send_move("I knock twice on the mill door.")
                        b = self.boxes("phone-status")["phone-status"]
                        self.assertIsNotNone(b, "a sent move is not reported")
                        look = self.page.js(_LOOK_JS % "'phone-status'")
                        self.assertIn("Sent", look["text"])
                        self.assertTrue(11 <= look["fontSize"] <= 12, f"the status text is {look['fontSize']}px")
                        self.assertLessEqual(b["h"], 1.6 * look["fontSize"], "the status is not one line")
                        self.assertEqual((look["bgAlpha"], look["border"]), (0, 0), "the status is still a box")
                        self.assertGreaterEqual(look["contrast"], 4.5, "the status is hard to read")

    def fire_the_round(self) -> None:
        """Mira stages a move and readies it: with Aldric's ready too, the
        round goes to the DM's queue."""
        c = self.app.client
        self.assertEqual(c.post("/player-input/stage", headers=PHONE_DEVICE, json={
            "character": "Mira", "text": "I watch the window."}).status_code, 204)
        self.assertEqual(c.post("/player-input/ready", headers=PHONE_DEVICE, json={
            "character": "Mira", "ready": True}).status_code, 204)
        self.page.wait_for("document.getElementById('waiting-indicator').textContent.includes('Queued')")
        self.page.js(_SETTLE_JS)

    def test_the_turn_status_keeps_its_text_and_timing(self):
        """A layout change only: the status says what it said, when it said
        it. A sent move reads "Sent to the DM"; once the round goes to the
        DM's queue the status is back to the player's move."""
        status = "(el => [el.dataset.state, el.textContent])(document.getElementById('phone-status'))"
        for skin in ("vellum", "editorial"):
            with self.subTest(skin=skin):
                self.app.reset()
                self.phone(skin)
                self.send_move("I knock twice on the mill door.")
                self.assertEqual(self.page.js(status), ["sent", "\u2713 Sent to the DM \u2014 sit tight"])
                self.fire_the_round()
                self.assertEqual(self.page.js(status),
                                 ["compose", "\u270e Your move \u2014 type your action below"])

    def test_the_queue_line_reads_on_the_phone(self):
        """The party's queue line was 7-8px of faint ink: "1/2 ready" with the
        names still missing, then "Queued — fires on DM Enter" with a ✓ per
        name. On the phone each part is 11-12px, reads in every skin and
        theme, and keeps a space from the part before it."""
        parts = json.dumps("#waiting-indicator .queue-label, #waiting-indicator .queue-check")
        for skin in ("vellum", "editorial"):
            for theme in ("dark", "light"):
                with self.subTest(skin=skin, theme=theme):
                    self.app.reset()
                    self.assertEqual(self.app.client.post("/player-input/stage", headers=PHONE_DEVICE, json={
                        "character": "Mira", "text": "I watch the window."}).status_code, 204)
                    self.phone(skin, theme)
                    self.send_move("I knock twice on the mill door.")
                    self.page.wait_for("document.getElementById('waiting-indicator').textContent.includes('ready')")
                    self.page.js(_SETTLE_JS)
                    waiting = self.page.js(_LOOKS_JS % parts), self.page.js(_RUN_TOGETHER_JS % parts)
                    self.fire_the_round()
                    queued = self.page.js(_LOOKS_JS % parts), self.page.js(_RUN_TOGETHER_JS % parts)
                    for state, (looks, run_together) in (("ready", waiting), ("queued", queued)):
                        self.assertGreaterEqual(len(looks), 2, f"the {state} line has no names")
                        for look in looks:
                            self.assertTrue(11 <= look["fontSize"] <= 12,
                                            f"{look['text']!r} ({state}) is {look['fontSize']}px")
                            self.assertGreaterEqual(look["contrast"], 4.5, f"{look['text']!r} ({state}) is hard to read")
                        self.assertEqual(run_together, [], f"parts of the {state} line run into each other")

    def test_the_phone_shows_the_queue_line_while_the_dm_has_the_round(self):
        """Once the round is in the DM's queue, the party's queue line is what
        tells the phone its move went in ("Queued — fires on DM Enter"), on
        the phone as on the shared screen."""
        for skin in ("vellum", "editorial"):
            with self.subTest(skin=skin):
                self.app.reset()
                self.phone(skin)
                self.send_move("I knock twice on the mill door.")
                self.fire_the_round()
                self.assertIsNotNone(self.boxes("waiting-indicator")["waiting-indicator"],
                                     "the phone hides the queue line")


if __name__ == "__main__":
    unittest.main()
