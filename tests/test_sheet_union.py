"""A phone's Sheet tab shows the pushed stats and the character file together.

WHY
===
The display had two sheets that never met. The shared screen's sheet modal
showed only the structured sheet from the stats push (HP, abilities, attacks,
spells, features, inventory), and the phone's Sheet tab showed only the
character file (`GET /character/<name>`): its backstory, notes and anything
else the DM wrote there. A player had to open both to see their character.

Now the phone shows both: the structured sheet first, then the character file
under it, the sheet redrawn as stats are pushed, in colours that read on the
phone's panel in every skin and theme. A spell, feature or item on it opens
its SRD entry, as it does in the modal. The file holds what is the player's
own, so the shared screen's modal stays the structured sheet only.

These tests run the real display app on a spare local port and drive headless
Chrome through tests/chrome_harness.py, at TV and at phone size, and read the
rendered page. They skip when Chrome is missing, and for now on Windows.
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

REPO = Path(__file__).resolve().parent.parent


#: Runs before the page's own scripts on every load. It counts the page's
#: requests for character files and the answers that came back in full
#: (window.__fileAsks, window.__fileAnswers). With window.__held set to [],
#: it holds each answer until the test calls window.__held[i](), so answers
#: can arrive in any order. With window.__unreachable set, a request for a
#: file fails as it does when the display can't be reached. It counts the
#: page's uncaught promise errors (window.__uncaught). ?test_skin=<id> and
#: ?test_theme=dark|light pick the skin and theme, as a saved choice would.
_BEFORE_PAGE = r"""
(() => {
  const asked = new URLSearchParams(location.search);
  const skin = asked.get('test_skin');
  if (skin) localStorage.setItem('dnd-skin', skin);
  const theme = asked.get('test_theme');
  if (theme) localStorage.setItem('dnd-theme', theme);
  window.__fileAsks = 0;
  window.__fileAnswers = 0;
  window.__held = null;
  window.__unreachable = false;
  window.__uncaught = 0;
  window.addEventListener('unhandledrejection', () => window.__uncaught++);
  const realFetch = window.fetch;
  window.fetch = function (url, ...rest) {
    if (String(url).includes('/character/') && window.__unreachable) {
      window.__fileAsks++;
      return Promise.reject(new TypeError('Failed to fetch'));
    }
    const answer = realFetch.call(this, url, ...rest);
    if (!String(url).includes('/character/')) return answer;
    window.__fileAsks++;
    const count = () => window.__fileAnswers++;
    answer.then(r => r.clone().text()).then(count, count);
    if (!window.__held) return answer;
    return new Promise((ok, fail) => window.__held.push(() => answer.then(ok, fail)));
  };
})();
"""


ALDRIC = {
    "name": "Aldric", "race": "Human", "class": "Fighter", "level": 5,
    "hp": {"current": 31, "max": 44}, "ac": 18, "speed": 30,
    "sheet": {
        "attacks": [{"name": "Longsword", "bonus": "+7", "damage": "1d8+4", "type": "Slashing",
                     "notes": "Versatile (1d10)"},
                    {"name": "Heavy Crossbow", "bonus": "+4", "damage": "1d10+1", "type": "Piercing",
                     "notes": "Range 100/400"}],
        "features": [{"name": "Second Wind", "text": "Bonus action: regain 1d10+5 HP."}],
        "inventory": ["Chain Mail", "Shield"],
    },
}

ALDRIC_FILE = """# Aldric

## Backstory & Notes

Raised by the river wardens; owes the ferryman a favour.
"""

MIRA = {
    "name": "Mira", "race": "Elf", "class": "Wizard", "level": 5,
    "hp": {"current": 22, "max": 27}, "ac": 13, "speed": 30,
    "sheet": {"spells": {"cantrips": ["Fire Bolt"], "prepared": ["Shield", "Misty Step"]}},
}

BRAM = {
    "name": "Bram", "race": "Halfling", "class": "Rogue", "level": 5,
    "hp": {"current": 33, "max": 33}, "ac": 15, "speed": 25,
    "sheet": {"features": [{"name": "Sneak Attack", "text": "Extra damage once per turn."}]},
}

#: Every part of the structured sheet, for the contrast test.
SHOWCASE = {
    "name": "Aldric", "race": "Human", "class": "Fighter", "level": 5, "background": "Soldier",
    "hp": {"current": 31, "max": 44, "temp": 5}, "ac": 18, "initiative": "+1", "speed": 30,
    "hit_dice": {"die": "d10", "remaining": 3, "max": 5}, "xp": {"current": 6800, "next": 14000},
    "ability_scores": {k: {"score": 12, "mod": "+1"} for k in ("str", "dex", "con", "int", "wis", "cha")},
    "spell_slots": {"1": {"max": 2, "used": 1}},
    "sheet": {
        "attacks": ALDRIC["sheet"]["attacks"],
        "spells": {"save_dc": 13, "attack_bonus": "+5", "cantrips": ["Light"],
                   "prepared": [{"name": "Shield", "level": 1}]},
        "features": ALDRIC["sheet"]["features"],
        "inventory": ALDRIC["sheet"]["inventory"],
        "relationships": [{"name": "The ferryman", "role": "creditor", "standing": "owed a favour",
                           "note": "letter unopened"}],
    },
}

#: Every kind of line the character file can hold, for the contrast test.
RICH_MARKDOWN = """
### Bonds

**Owes:** *one favour*, to the ferryman.

> Pay what you owe before the river rises.

1. Find the ferryman.
2. Open the letter.

| Bond | Since |
|---|---|
| The ferryman | spring |
"""

#: Every visible piece of text in `#cp-body` whose colour, against what is
#: drawn behind it, falls under 4.5:1 (WCAG AA for body text). The colour
#: behind is the element's own background and its ancestors', laid over one
#: another down to the first opaque one; opacity counts against the text.
_LOW_CONTRAST = r"""(() => {
  const parse = c => {
    let m = c.match(/^rgba?\(([^)]+)\)$/);
    if (m) { const v = m[1].split(/[\s,\/]+/).filter(Boolean).map(Number);
             return [v[0], v[1], v[2], v.length > 3 ? v[3] : 1]; }
    m = c.match(/^color\(srgb ([^)]+)\)$/);
    if (m) { const v = m[1].split(/[\s\/]+/).filter(Boolean).map(Number);
             return [v[0] * 255, v[1] * 255, v[2] * 255, v.length > 3 ? v[3] : 1]; }
    return null;
  };
  const over = (top, under) => [0, 1, 2].map(i => top[i] * top[3] + under[i] * (1 - top[3])).concat(1);
  const lum = c => c.slice(0, 3).map(x => { x /= 255; return x <= 0.03928 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4; })
                    .reduce((s, x, i) => s + x * [0.2126, 0.7152, 0.0722][i], 0);
  const low = [];
  for (const el of document.querySelectorAll('#cp-body *')) {
    const own = [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim());
    if (!own || !el.checkVisibility({ opacityProperty: true, visibilityProperty: true })) continue;
    let fg = parse(getComputedStyle(el).color), alpha = 1, layers = [];
    for (let n = el; n; n = n.parentElement) {
      const cs = getComputedStyle(n);
      alpha *= parseFloat(cs.opacity);
      const bg = parse(cs.backgroundColor);
      if (bg === null) { low.push(el.textContent.trim().slice(0, 24) + ': unread ' + cs.backgroundColor); break; }
      if (bg[3] > 0 && layers.every(l => l[3] < 1)) layers.push(bg);
    }
    if (fg === null) { low.push(el.textContent.trim().slice(0, 24) + ': unread ' + getComputedStyle(el).color); continue; }
    let bg = [255, 255, 255, 1];
    for (const l of layers.reverse()) bg = over(l, bg);
    fg = over([fg[0], fg[1], fg[2], fg[3] * alpha], bg);
    const [a, b] = [lum(fg), lum(bg)].sort((x, y) => y - x);
    const ratio = (a + 0.05) / (b + 0.05);
    if (ratio < 4.5) low.push(`${el.className || el.tagName} "${el.textContent.trim().slice(0, 24)}" ${ratio.toFixed(2)}:1`);
  }
  return low;
})()"""

MIRA_FILE = """# Mira

## Backstory & Notes

Left the academy in her third year; keeps a pressed violet in her spellbook.
"""


@unittest.skipUnless(CHROME, "Chrome not found (set CHROME_BIN)")
@untried_on_windows
class SheetUnionTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        cls.chrome = Chrome()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.chrome.close()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self._tmp.name)
        # /character/<name> reads the campaign root and, failing that, the
        # home roster: both point into the temp dir, as does every file the
        # page's own on-load requests write.
        self._env = mock.patch.dict(os.environ, {
            "DND_CAMPAIGN_ROOT": str(root), "DND_RUNTIME_DIR": str(root / ".runtime"),
            "HOME": str(root / "home"), "USERPROFILE": str(root / "home")})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.app = load_display_app(root / ".runtime")
        Path(self.app.CAMP_FILE).write_text("demo", encoding="utf-8")
        self.characters = root / "campaigns" / "demo" / "characters"
        self.characters.mkdir(parents=True)
        self.client = self.app.app.test_client()
        self.server = AppServer(self.app.app)
        self.url = self.server.base + "/"
        self.page = None     # each load opens a tab of its own
        self.media = []      # media features each tab emulates (prefers-color-scheme)

    def tearDown(self) -> None:
        if self.page:
            self.page.close()                 # drops the page's /stream connection
        self.server.close()
        self._tmp.cleanup()

    def load(self, url: str, width: int, height: int, mobile: bool) -> None:
        """Open `url` in a tab of its own, closing the last one. A page left
        behind stays in Chrome's back/forward cache with its /stream open, and
        a test that loads the page six times would use up the six connections
        Chrome allows one server."""
        if self.page:
            self.page.close()
        self.page = self.chrome.new_page()
        self.page.block_urls(WEB_FONTS)       # keep the page offline
        self.page.before_each_load(_BEFORE_PAGE)
        if self.media:
            self.page.send("Emulation.setEmulatedMedia", features=self.media)
        self.page.viewport(width, height, mobile)
        self.page.navigate(url)

    # ── helpers ──────────────────────────────────────────────────────────

    def push(self, *players: dict) -> None:
        r = self.client.post("/stats", json={"replace_players": True, "players": list(players)})
        self.assertIn(r.status_code, (200, 204), r.data)

    def write_file(self, stem: str, text: str) -> None:
        # Byte-exact, so the file reads the same on every OS.
        (self.characters / f"{stem}.md").write_bytes(text.encode("utf-8"))

    def open_tv_sheet(self, name: str, skin: str = "vellum") -> None:
        self.load(f"{self.url}?test_skin={skin}", 1440, 900, mobile=False)
        card = f".sb-player[data-player-name={json.dumps(name)}]"
        self.page.wait_for(f"!!document.querySelector({json.dumps(card)})")
        self.page.js(f"document.querySelector({json.dumps(card)}).click()")
        self.page.wait_for("document.getElementById('sheet-modal').classList.contains('open')")

    def settle(self) -> None:
        """Let the page finish what an answer it already has set off."""
        self.page.js("new Promise(r => setTimeout(r, 0))")

    def sheet_text(self) -> str:
        # textContent: the page sets some headings in capitals with CSS only.
        return self.page.js("document.getElementById('sheet-content').textContent")

    # ── the shared screen's sheet modal ──────────────────────────────────

    def test_the_shared_screen_never_asks_for_a_character_file(self) -> None:
        # The file holds the player's own pillar sentence and the DM's hooks:
        # the shared screen shows the pushed sheet only, as it always has.
        self.push(ALDRIC, MIRA)
        self.write_file("aldric", ALDRIC_FILE)
        self.write_file("mira", MIRA_FILE)
        self.open_tv_sheet("Aldric")
        self.page.js("openSheet('Mira'); openSheet('Aldric')")
        self.settle()
        self.assertEqual(self.page.js("window.__fileAsks"), 0)
        text = self.sheet_text()
        self.assertTrue(text.rstrip().endswith("Shield"), text)   # the inventory is still last
        self.assertNotIn("ferryman", text)

    # ── the phone's Sheet tab ────────────────────────────────────────────

    def open_phone_sheet(self, char: str, skin: str = "vellum", theme: str = "dark",
                         before_tab: str = "") -> None:
        """Open the phone as `char` and tap its Sheet tab, running the script
        `before_tab` once the stats are in."""
        self.load(f"{self.url}?char={char}&test_skin={skin}&test_theme={theme}",
                         390, 844, mobile=True)
        self.page.wait_for("document.body.classList.contains('input-only')"
                             " && !!document.querySelector('.sb-player')")   # stats are in
        if before_tab:
            self.page.js(before_tab)
        self.page.js("document.querySelector('.dp-tab[data-tab=\"character\"]').click()")

    def phone_text(self) -> str:
        return self.page.js("document.getElementById('cp-body').textContent")

    def test_the_phone_sheet_tab_shows_the_structured_sheet_then_the_file(self) -> None:
        self.push(ALDRIC)
        self.write_file("aldric", ALDRIC_FILE)
        self.open_phone_sheet("Aldric")
        self.page.wait_for("document.getElementById('cp-body').textContent"
                             ".includes('owes the ferryman a favour')")
        text = self.phone_text()
        self.assertLess(text.index("Fighter 5"), text.index("Second Wind"))
        self.assertLess(text.index("Second Wind"), text.index("Shield"))
        self.assertLess(text.index("Shield"), text.index("Backstory & Notes"))

    def test_an_open_sheet_tab_shows_each_new_push(self) -> None:
        # The DM pushes HP as it changes; the open tab follows, and keeps the
        # file it already has rather than asking for it on every push.
        self.push(ALDRIC)
        self.write_file("aldric", ALDRIC_FILE)
        self.open_phone_sheet("Aldric")
        self.page.wait_for("document.getElementById('cp-body').textContent"
                             ".includes('owes the ferryman a favour')")
        self.push(dict(ALDRIC, hp={"current": 12, "max": 44}))
        self.page.wait_for("document.getElementById('cp-body').textContent.includes('12/44')")
        text = self.phone_text()
        self.assertNotIn("31/44", text)
        self.assertIn("owes the ferryman a favour", text)
        self.assertEqual(self.page.js("window.__fileAsks"), 1)

    def test_pushes_show_while_the_file_is_still_being_read(self) -> None:
        # Reopening the tab reads the file again; a slow or hung read must not
        # freeze the HP the tab shows.
        self.push(ALDRIC)
        self.write_file("aldric", ALDRIC_FILE)
        self.open_phone_sheet("Aldric")
        self.page.wait_for("document.getElementById('cp-body').textContent"
                             ".includes('owes the ferryman a favour')")
        self.page.js("window.__held = []")
        self.page.js("document.querySelector('.dp-tab[data-tab=\"character\"]').click()")
        self.page.wait_for("window.__held.length === 1")                 # never answered
        self.push(dict(ALDRIC, hp={"current": 12, "max": 44}))
        self.page.wait_for("document.getElementById('cp-body').textContent.includes('12/44')")
        self.assertIn("owes the ferryman a favour", self.phone_text())   # the file read before

    def test_a_sheet_the_tab_cannot_draw_never_stops_the_rest_of_a_push(self) -> None:
        # Quests, the clock and turn order come in the same push as the sheet:
        # they update as before, and the tab still shows the file.
        self.push(ALDRIC)
        self.write_file("aldric", ALDRIC_FILE)
        self.open_phone_sheet("Aldric")
        self.page.wait_for("document.getElementById('cp-body').textContent"
                             ".includes('owes the ferryman a favour')")
        bad = dict(ALDRIC, sheet=dict(ALDRIC["sheet"], inventory="Chain Mail, Shield"))
        r = self.client.post("/stats", json={"replace_players": True, "players": [bad],
                                             "quests": [{"name": "Find the ferryman", "status": "active"}]})
        self.assertIn(r.status_code, (200, 204), r.data)
        self.page.wait_for("document.getElementById('sb-quests').textContent.includes('Find the ferryman')")
        self.assertIn("owes the ferryman a favour", self.phone_text())

    def test_a_sheet_the_tab_cannot_draw_leaves_the_file_when_the_tab_opens(self) -> None:
        # As before any push: the file alone, and no error on the page.
        self.push(dict(ALDRIC, sheet=dict(ALDRIC["sheet"], inventory="Chain Mail, Shield")))
        self.write_file("aldric", ALDRIC_FILE)
        self.open_phone_sheet("Aldric")
        self.page.wait_for("window.__fileAnswers > 0")
        self.settle()
        self.assertIn("owes the ferryman a favour", self.phone_text())
        self.assertEqual(self.page.js("document.getElementById('cp-status').textContent"), "")
        self.assertEqual(self.page.js("window.__uncaught"), 0)

    # With no file to fall back on, a push that leaves nothing to draw clears
    # the old sheet and tells the player why, in words for them, not the DM.

    GONE = "Aldric's sheet isn't on the display right now"

    def open_aldric_without_a_file(self) -> None:
        self.open_phone_sheet("Aldric")
        self.page.wait_for("window.__fileAnswers > 0")     # the page asked, and heard 404
        self.page.wait_for("document.getElementById('cp-body').textContent.includes('Second Wind')")

    def test_a_character_removed_from_the_party_leaves_no_old_sheet(self) -> None:
        self.push(ALDRIC, MIRA)
        self.open_aldric_without_a_file()
        r = self.client.post("/stats", json={"remove_players": ["Aldric"]})
        self.assertIn(r.status_code, (200, 204), r.data)
        self.page.wait_for("!('Aldric' in _playerData)")
        self.settle()
        self.assertEqual(self.phone_text(), "")
        self.assertEqual(self.page.js("document.getElementById('cp-status').textContent"), self.GONE)

    def test_a_sheet_the_tab_cannot_draw_without_a_file_leaves_no_old_sheet(self) -> None:
        self.push(ALDRIC)
        self.open_aldric_without_a_file()
        self.push(dict(ALDRIC, hp={"current": 12, "max": 44},
                       sheet=dict(ALDRIC["sheet"], inventory="Chain Mail, Shield")))
        self.page.wait_for("_playerData.Aldric.hp.current === 12")
        self.settle()
        self.assertEqual(self.phone_text(), "")
        self.assertEqual(self.page.js("document.getElementById('cp-status').textContent"), self.GONE)

    # A phone without ?char= takes its name from the Roll tab.

    def open_unbound_phone(self) -> None:
        self.load(f"{self.url}?view=input", 390, 844, mobile=True)
        self.page.wait_for("document.body.classList.contains('input-only')"
                             " && !!document.querySelector('.sb-player')")

    def name_and_open_sheet(self, name: str) -> None:
        """Type `name` on the Roll tab, then tap the Sheet tab."""
        self.page.js(f"""(n => {{ const el = document.getElementById('dp-name'); el.value = n;
            el.dispatchEvent(new Event('input')); }})({json.dumps(name)});
            document.querySelector('.dp-tab[data-tab="character"]').click()""")

    def test_a_late_file_never_lands_on_the_sheet_of_a_name_typed_after_it(self) -> None:
        # A reply for the old name that arrives last is dropped.
        self.push(ALDRIC, MIRA)
        self.write_file("aldric", ALDRIC_FILE)
        self.write_file("mira", MIRA_FILE)
        self.open_unbound_phone()
        self.page.js("window.__held = []")
        self.name_and_open_sheet("Aldric")
        self.name_and_open_sheet("Mira")
        self.page.wait_for("window.__held.length === 2 && window.__fileAnswers === 2")
        self.page.js("window.__held[1]()")    # Mira's file first,
        self.page.wait_for("document.getElementById('cp-body').textContent.includes('pressed violet')")
        self.page.js("window.__held[0]()")    # then Aldric's, late
        self.settle()
        text = self.phone_text()
        self.assertIn("Fire Bolt", text)
        self.assertIn("pressed violet", text)
        self.assertNotIn("ferryman", text)

    def test_a_push_while_a_new_name_loads_never_pairs_it_with_the_old_file(self) -> None:
        self.push(ALDRIC, MIRA)
        self.write_file("aldric", ALDRIC_FILE)
        self.write_file("mira", MIRA_FILE)
        self.open_unbound_phone()
        self.name_and_open_sheet("Aldric")
        self.page.wait_for("document.getElementById('cp-body').textContent"
                             ".includes('owes the ferryman a favour')")
        self.page.js("window.__held = []")
        self.name_and_open_sheet("Mira")                       # her file is slow
        self.page.wait_for("window.__held.length === 1")
        self.push(ALDRIC, dict(MIRA, hp={"current": 9, "max": 27}))
        self.page.wait_for("_playerData.Mira.hp.current === 9")
        self.settle()
        text = self.phone_text()
        self.assertFalse("Fire Bolt" in text and "ferryman" in text, text)   # Mira's sheet, Aldric's file
        self.page.js("window.__held[0]()")
        self.page.wait_for("document.getElementById('cp-body').textContent.includes('pressed violet')")
        text = self.phone_text()
        self.assertIn("9/27", text)
        self.assertNotIn("ferryman", text)

    def test_a_new_name_never_shows_the_old_characters_sheet(self) -> None:
        # While her file is still being read, Mira's tab shows her pushed
        # sheet and the loading line, nothing of Aldric's.
        self.push(ALDRIC, MIRA)
        self.write_file("aldric", ALDRIC_FILE)
        self.write_file("mira", MIRA_FILE)
        self.open_unbound_phone()
        self.name_and_open_sheet("Aldric")
        self.page.wait_for("document.getElementById('cp-body').textContent"
                             ".includes('owes the ferryman a favour')")
        self.page.js("window.__held = []")
        self.name_and_open_sheet("Mira")
        self.page.wait_for("window.__held.length === 1")                 # her file is slow
        text = self.phone_text()
        self.assertIn("Fire Bolt", text)
        self.assertNotIn("Second Wind", text)
        self.assertNotIn("ferryman", text)
        self.assertEqual(self.page.js("document.getElementById('cp-status').textContent"), "Loading Mira…")

    def test_a_cleared_name_leaves_no_file_for_the_next_push(self) -> None:
        self.push(ALDRIC)
        self.write_file("aldric", ALDRIC_FILE)
        self.open_unbound_phone()
        self.name_and_open_sheet("Aldric")
        self.page.wait_for("document.getElementById('cp-body').textContent"
                             ".includes('owes the ferryman a favour')")
        self.name_and_open_sheet("")
        self.assertIn("No character bound", self.page.js("document.getElementById('cp-status').textContent"))
        self.push(dict(ALDRIC, hp={"current": 12, "max": 44}))
        self.page.wait_for("_playerData.Aldric.hp.current === 12")
        self.settle()
        self.assertEqual(self.phone_text(), "")

    def test_a_file_the_tab_cannot_reach_leaves_the_pushed_sheet(self) -> None:
        self.push(ALDRIC)
        self.write_file("aldric", ALDRIC_FILE)
        self.open_phone_sheet("Aldric", before_tab="window.__unreachable = true")
        self.page.wait_for("window.__fileAsks > 0")
        self.settle()
        self.assertIn("Second Wind", self.phone_text())
        self.assertEqual(self.page.js("document.getElementById('cp-status').textContent"), "")
        self.push(dict(ALDRIC, hp={"current": 12, "max": 44}))      # later pushes still show
        self.page.wait_for("document.getElementById('cp-body').textContent.includes('12/44')")

    def test_the_structured_sheet_fits_the_phones_width(self) -> None:
        self.push(ALDRIC)
        self.write_file("aldric", ALDRIC_FILE)
        for skin in ("vellum", "editorial"):
            with self.subTest(skin=skin):
                self.open_phone_sheet("Aldric", skin)
                self.page.wait_for("document.getElementById('cp-body').textContent"
                                     ".includes('owes the ferryman a favour')")
                past = self.page.js("""(() => {
                    const edge = document.getElementById('cp-body').getBoundingClientRect().right;
                    return [...document.querySelectorAll('#cp-body *')]
                      .filter(e => e.getBoundingClientRect().right > edge + 0.5)
                      .map(e => e.tagName + ' ' + e.textContent.trim().slice(0, 30));
                })()""")
                self.assertEqual(past, [])

    def test_every_line_of_the_phone_sheet_reads_clearly_in_every_skin_and_theme(self) -> None:
        self.push(SHOWCASE)
        self.write_file("aldric", ALDRIC_FILE + RICH_MARKDOWN)
        # "auto" follows the system's setting, here a light one.
        self.media = [{"name": "prefers-color-scheme", "value": "light"}]
        for skin in ("vellum", "editorial"):
            for theme in ("dark", "light", "auto"):
                with self.subTest(skin=skin, theme=theme):
                    self.open_phone_sheet("Aldric", skin, theme)
                    self.page.wait_for("document.getElementById('cp-body').textContent"
                                         ".includes('owes the ferryman a favour')")
                    self.assertEqual(self.page.js(_LOW_CONTRAST), [])

    def test_a_phone_link_in_any_case_finds_the_characters_stats(self) -> None:
        self.push(ALDRIC)
        self.write_file("aldric", ALDRIC_FILE)
        self.open_phone_sheet("aldric")
        self.page.wait_for("document.getElementById('cp-body').textContent"
                             ".includes('owes the ferryman a favour')")
        self.assertIn("Second Wind", self.phone_text())

    def test_without_a_file_the_phone_shows_the_structured_sheet_alone(self) -> None:
        self.push(ALDRIC)
        self.open_phone_sheet("Aldric")
        self.page.wait_for("window.__fileAnswers > 0")     # the page asked, and heard 404
        self.settle()
        text = self.phone_text()
        self.assertIn("Second Wind", text)
        self.assertTrue(text.rstrip().endswith("Shield"), text)
        self.assertNotIn("Character file", text)
        self.assertEqual(self.page.js("document.getElementById('cp-status').textContent"), "")

    def test_a_push_without_a_sheet_shows_the_player_no_dm_notice(self) -> None:
        # "Full sheet not loaded — run /dnd load" is the DM's to act on: the
        # phone shows what was pushed, then the file, and no notice.
        self.push({k: v for k, v in ALDRIC.items() if k != "sheet"})
        self.write_file("aldric", ALDRIC_FILE)
        self.open_phone_sheet("Aldric")
        self.page.wait_for("document.getElementById('cp-body').textContent"
                             ".includes('owes the ferryman a favour')")
        text = self.phone_text()
        self.assertIn("Fighter 5", text)
        self.assertNotIn("Full sheet not loaded", text)
        self.assertNotIn("/dnd", text)
        self.assertNotIn('"sheet"', text)

    def test_pushed_text_shows_as_text_never_as_markup(self) -> None:
        # Phones now draw the pushed sheet too: a value with markup in it
        # reads as typed, in every field the sheet shows, and adds no element.
        tag = '<img class="pushed" src="/nothing-here" onerror="window.__ran = 1">'
        self.push({
            "name": "Aldric", "race": "Human", "class": "Fighter", "level": 5,
            "hp": {"current": tag, "max": 44}, "ac": tag, "initiative": tag, "speed": tag,
            "hit_dice": {"die": tag, "remaining": 3, "max": 5},
            "ability_scores": {"str": {"score": tag, "mod": tag}},
            "sheet": {
                "attacks": [{"name": "Longsword", "bonus": tag, "damage": tag, "type": tag, "notes": tag}],
                "features": [{"name": tag, "text": tag}],
            },
        })
        self.open_phone_sheet("Aldric")
        self.page.wait_for("window.__fileAnswers > 0")
        self.settle()
        self.assertEqual(self.page.js("document.querySelectorAll('#cp-body img.pushed').length"), 0)
        self.assertEqual(self.phone_text().count(tag), 13)   # every field, read as typed

    def tap(self, container: str, text: str) -> dict:
        """Tap the innermost element in `container` that reads `text`; return
        what the SRD lookup modal then shows."""
        find = (f"[...document.querySelectorAll({json.dumps(container + ' *')})]"
                f".find(e => !e.children.length && e.textContent.trim() === {json.dumps(text)})")
        self.page.wait_for(f"!!{find}")
        self.page.js(f"{find}.click()")
        self.page.wait_for("document.getElementById('srd-modal').classList.contains('open')"
                             " && !document.getElementById('srd-loading')")
        return self.page.js("""({
            visible: document.getElementById('srd-panel').checkVisibility(),
            text: document.getElementById('srd-body').innerText,
        })""")

    def test_a_spell_tapped_on_the_phone_sheet_opens_its_srd_entry(self) -> None:
        self.push(MIRA)
        self.open_phone_sheet("Mira")
        shown = self.tap("#cp-body", "Fire Bolt")
        self.assertTrue(shown["visible"])
        self.assertTrue(shown["text"].startswith("Fire Bolt"), shown["text"])
        self.assertIn("Cantrip", shown["text"].splitlines()[0])

    def test_a_feature_tapped_on_the_phone_reads_at_the_characters_level(self) -> None:
        self.push(BRAM)
        self.open_phone_sheet("Bram")
        shown = self.tap("#cp-body", "Sneak Attack")
        self.assertIn("Sneak Attack Damage: 3d6", shown["text"])    # level 5
        self.assertNotIn("(lvl", shown["text"])                     # not the whole table


class SheetUnionDocsTest(unittest.TestCase):
    """The README tells the DM where the character file shows: on the
    player's own phone, under the pushed sheet, and not on the shared screen."""

    def test_the_readme_says_the_file_shows_on_the_phone_only(self) -> None:
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        section = readme[readme.index("### Clickable Character Sheet"):]
        section = section[: section.index("\n### ")]
        self.assertIn("**Sheet** tab: it shows the pushed sheet first and that character's own file, "
                      "`characters/<name>.md`, under it", section)
        self.assertIn("The modal on the shared screen shows the pushed sheet only", section)


if __name__ == "__main__":
    unittest.main()
