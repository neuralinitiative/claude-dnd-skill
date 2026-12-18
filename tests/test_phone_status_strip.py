"""The phone shows its own character's live state, checked in a real browser.

WHY
===
A phone opened with `?char=<Name>` showed the story, the action box, the dice
and the character file, but none of the state the DM pushes: to see their HP,
spell slots, conditions, the time of day or where a quest stands, a player had
to look up at the shared screen (or had none, playing remotely). The phone now
keeps a strip with the bound character's HP, slots, Inspiration, concentration,
conditions and the world clock above its tabs, and the Sheet tab opens on the
live conditions, quests and factions above the character file.

The page is rendered by the real app in headless Chrome, fed the way a table
feeds it (`/stats` pushes reach it over `/stream`), and the assertions read the
rendered page: text, layout boxes and computed styles.

Skips cleanly when no Chrome or Chromium is installed. Set CHROME_BIN to point
at a browser binary tests/chrome_harness.py does not find.
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from chrome_harness import WEB_FONTS, AppServer, Chrome, load_display_app  # noqa: E402

PHONE = (390, 844)
DESKTOP = (1440, 900)
#: Wide enough that the strip shows every item in full in any font.
WIDE = (600, 900)


# ── The app, fed like a table feeds it ───────────────────────────────────────

PARTY = [
    {"name": "Aldric", "race": "Human", "class": "Fighter", "level": 5,
     "hp": {"current": 31, "max": 44}, "ac": 18},
    {"name": "Mira", "race": "Elf", "class": "Wizard", "level": 5,
     "hp": {"current": 22, "max": 27}, "ac": 13},
]

WORLD_TIME = {"date": "7 Deepmonth 1312", "day_name": "Starday",
              "time": "evening", "season": "Deep Winter", "weather": "overcast"}

#: Everything the strip can show at once, so it fills its width and wraps.
BUSY = {"hp": {"current": 22, "max": 27, "temp": 5},
        "spell_slots": {"1": {"max": 4, "used": 1}, "2": {"max": 3, "used": 2}, "3": {"max": 2}},
        "inspiration": True, "concentration": "Haste", "conditions": ["Poisoned"]}

#: The game's conditions, to crowd the strip: how many it takes to fill a
#: line depends on the font, so a test adds them until the strip is full.
CONDITIONS = ["Blinded", "Charmed", "Deafened", "Exhaustion", "Frightened", "Grappled", "Incapacitated",
              "Invisible", "Paralyzed", "Petrified", "Poisoned", "Prone", "Restrained", "Stunned", "Unconscious"]

QUESTS = [
    {"name": "Return the bell to the chapel", "status": "Resolved"},
    {"name": "Find the missing ferryman", "status": "Active", "note": "last seen at the mill"},
]

FACTIONS = [{"name": "Lantern Guild", "standing": "Friendly"}]


class _App:
    """The real display app on a free port, with its runtime files in a temp
    dir so a test run never writes to a real table's runtime or campaign: no
    .campaign there, so no campaign's session tail is written either."""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dnd-strip-app-", ignore_cleanup_errors=True)
        try:
            self.m = load_display_app(self._tmp.name)
            self.client = self.m.app.test_client()
            self.server = AppServer(self.m.app)
        except BaseException:
            self._tmp.cleanup()
            raise
        self.base = self.server.base

    def reset(self) -> None:
        """Start from an empty table, whatever an earlier test pushed."""
        for state in ("_text_log", "_tail_buffer", "_current_stats", "_input_queue", "_staged"):
            if hasattr(getattr(self.m, state, None), "clear"):
                getattr(self.m, state).clear()

    def push(self, **stats) -> None:
        """A stat push, as push_stats.py sends it."""
        res = self.client.post("/stats", json=stats)
        assert res.status_code == 204, res.status_code

    def clear(self) -> None:
        """A wipe, as `/dnd new` sends it."""
        res = self.client.post("/clear")
        assert res.status_code == 204, res.status_code

    def close(self) -> None:
        self.server.close()
        self._tmp.cleanup()


class PhoneStatusStripTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _App()
        try:
            cls.chrome = Chrome()
        except BaseException:
            cls.app.close()
            raise
        cls.page = cls.chrome.page
        # Hermetic: no web fonts, so the result does not depend on the network.
        cls.page.block_urls(WEB_FONTS)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.chrome.close()
        cls.app.close()

    def setUp(self) -> None:
        self.app.reset()

    def visit(self, query: str, size: tuple = PHONE, skin: str = "vellum", theme: str = "dark",
             storage: "dict | None" = None) -> None:
        """Load the display at this size, skin and theme, with `storage` saved
        in the browser as a returning one has it, and wait until its stream is
        open, so the next push reaches it live."""
        p = self.page
        p.viewport(*size, mobile=size == PHONE)
        p.navigate(self.app.base + "/ping")
        self._wait("location.pathname === '/ping'")
        saved = dict(storage or {}, **{"dnd-skin": skin, "dnd-theme": theme})
        p.js("localStorage.clear();" + "".join(
            f"localStorage.setItem({json.dumps(k)}, {json.dumps(v)});" for k, v in saved.items()))
        p.navigate(self.app.base + "/" + query)
        self._wait("location.pathname === '/' && document.readyState === 'complete'"
                   " && typeof evtSource !== 'undefined' && !!evtSource && evtSource.readyState === 1")

    def _wait(self, expr: str, timeout: float = 20.0):
        return self.page.wait_for(expr, timeout)

    def strip_text(self, contains: str) -> str:
        """The strip's text, once it shows `contains`."""
        return self._wait(_TEXT_WITH % (json.dumps(contains), json.dumps("phone-strip")))

    def strip_height(self) -> float:
        box = self.page.js(_BOXES % json.dumps(["phone-strip"]))["phone-strip"]
        return box["b"] - box["t"]

    def push_crowded(self, card: dict, until: str) -> dict:
        """Push `card` with one condition more each time until `until` (a
        JavaScript test of the page) holds, and return the card that got it
        there. How many conditions that takes depends on the font, so the
        state is built here rather than assumed; it fails if all of
        CONDITIONS don't get there."""
        for k in range(len(CONDITIONS) + 1):
            # The HP marks each push, so the wait below sees this one.
            pushed = dict(card, hp=dict(card.get("hp") or {}, current=20 + k, max=99), conditions=CONDITIONS[:k])
            self.app.push(players=[pushed])
            self.strip_text(f"{20 + k}/99")
            if self.page.js(until):
                return pushed
        self.fail(f"all {len(CONDITIONS)} conditions never made this true: {until}")

    def tightest_lines(self, *items: "tuple[str, str]") -> int:
        """How many lines the strip's row takes with just these [class, text]
        items: the state at its tightest, measured in this font."""
        return self.page.js(_LINES_WITH % json.dumps([list(item) for item in items]))

    def test_the_strip_shows_the_bound_character_above_the_tabs_and_follows_each_push(self):
        self.visit("?char=Mira")
        self.app.push(players=PARTY)
        text = self.strip_text("22/27")
        self.assertIn("Mira", text)
        self.assertNotIn("Aldric", text, "the strip shows another character")
        boxes = self.page.js(_BOXES % json.dumps(["phone-strip", "dp-tabs"]))
        self.assertTrue(boxes["phone-strip"], "the strip is not on screen")
        self.assertLessEqual(boxes["phone-strip"]["b"], boxes["dp-tabs"]["t"] + 1,
                             "the strip is not above the tabs")
        self.app.push(players=[{"name": "Mira", "hp": {"current": 15}}])
        self.assertIn("15/27", self.strip_text("15/27"))

    def test_the_strip_shows_temp_hp_slots_left_inspiration_concentration_and_conditions(self):
        self.visit("?char=Mira", size=WIDE)   # room for every item in full
        self.app.push(players=[dict(PARTY[1], **{
            "hp": {"current": 22, "max": 27, "temp": 5},
            "spell_slots": {"2": {"max": 3, "used": 3}, "1": {"max": 4, "used": 1}, "3": {"max": 2}},
            "inspiration": True, "concentration": "Haste"})])
        text = self.strip_text("Haste")
        for part in ("+5", "L1 3/4", "L2 0/3", "L3 2/2", "Insp"):
            self.assertIn(part, text)
        self.assertLess(text.index("L1 3/4"), text.index("L2 0/3"), "slot levels out of order")
        # Separately, so it doesn't depend on how much fits the line.
        self.app.push(players=[{"name": "Mira", "inspiration": False, "conditions": ["Poisoned"],
                                "concentration": None}])
        text = self.strip_text("Poisoned")
        for gone in ("Insp", "Haste"):
            self.assertNotIn(gone, text)
        self.app.push(players=[{"name": "Mira", "conditions": []}])
        self._wait(_TEXT_WITHOUT % (json.dumps("Poisoned"), json.dumps("phone-strip")))

    def test_slots_left_read_every_shape_a_push_may_send(self):
        # {used, max} is the documented shape; the server also keeps
        # {remaining, max} (a full replace may send it) and a bare {max}.
        self.visit("?char=Mira", size=WIDE)   # room for the slots in full
        self.app.push(players=[dict(PARTY[1], spell_slots={
            "1": {"max": 4, "remaining": 1}, "2": {"max": 3, "used": 1}, "3": {"max": 2}})])
        text = self.strip_text("L3")
        for part in ("L1 1/4", "L2 2/3", "L3 2/2"):
            self.assertIn(part, text)

    def test_the_strip_shows_the_world_clock_even_before_the_character_is_pushed(self):
        self.visit("?char=Mira")
        self.app.push(world_time=WORLD_TIME)
        text = self.strip_text(WORLD_TIME["date"])
        for part in ("time", "season"):
            self.assertIn(WORLD_TIME[part], text)
        self.app.push(players=PARTY)
        text = self.strip_text("22/27")
        self.assertIn(WORLD_TIME["date"], text, "a player push dropped the clock")

    def test_a_push_that_drops_the_character_clears_it_from_the_strip_and_the_sheet(self):
        # A campaign load replaces the party; the bound character may not be in it.
        self.visit("?char=Mira")
        self.app.push(players=[PARTY[0], dict(PARTY[1], conditions=["Poisoned"])], world_time=WORLD_TIME)
        self.strip_text("Poisoned")
        self.app.push(players=[PARTY[0]], replace_players=True)
        self._wait(_TEXT_WITHOUT % (json.dumps("Mira"), json.dumps("phone-strip")))
        text = self.strip_text(WORLD_TIME["date"])
        self.assertNotIn("22/27", text)
        self.assertNotIn("Poisoned", self.page.js("document.getElementById('cp-live').textContent"))

    def test_a_new_campaign_clears_the_strip_and_the_sheet(self):
        self.visit("?char=Mira")
        self.page.js(_TAB % "character")
        self.app.push(players=[dict(PARTY[1], conditions=["Poisoned"])], world_time=WORLD_TIME,
                      quests=QUESTS, factions=FACTIONS)
        self._wait(_TEXT_WITH % (json.dumps("Lantern Guild"), json.dumps("cp-live")))
        self.app.clear()
        self._wait("document.getElementById('phone-strip').textContent === ''"
                   " && document.getElementById('cp-live').textContent === ''")
        self.assertEqual(self.page.js(_BOXES % json.dumps(["phone-strip"])), {"phone-strip": None},
                         "an empty strip still takes room")

    def test_a_name_typed_on_the_roll_tab_shows_at_once(self):
        # A phone opened without ?char= is bound by the name on the Roll tab.
        self.visit("?view=input")
        self.app.push(players=PARTY, world_time=WORLD_TIME)
        self.strip_text(WORLD_TIME["date"])
        self.page.js(_TAB % "roll")
        self.page.js("(el => { el.value = 'Mira'; el.dispatchEvent(new Event('input', {bubbles: true})); })"
                       "(document.getElementById('dp-name')); true")
        self.assertIn("Mira", self.strip_text("22/27"))

    def test_the_bound_name_matches_in_any_case(self):
        # A hand-typed link, matched the way the display's stream matches it.
        self.visit("?char=mira")
        self.app.push(players=PARTY)
        self.assertIn("Mira", self.strip_text("22/27"))

    def test_a_card_pushed_without_hp_still_shows_the_rest(self):
        # A first push may carry only conditions; the stream handler must not
        # stop there, or the rest of that update (the turn queue) is lost.
        self.visit("?char=Mira")
        self.app.push(players=[{"name": "Mira", "conditions": ["Poisoned"]}], world_time=WORLD_TIME)
        text = self.strip_text("Poisoned")
        self.assertIn("Mira", text)
        self.assertNotIn("undefined", text)

    def test_markup_in_the_pushed_text_shows_as_text(self):
        self.visit("?char=Mira")
        self.app.push(players=[dict(PARTY[1], conditions=["<i>Hexed</i>"], concentration="<b>Haste</b>")])
        text = self.strip_text("<i>Hexed</i>")
        self.assertIn("<b>Haste</b>", text)
        # The clock on its own, so it has its line.
        self.app.push(players=[dict(PARTY[1], conditions=[], concentration=None)],
                      world_time=dict(WORLD_TIME, season="<u>Deep Winter</u>"))
        self.strip_text("<u>Deep Winter</u>")
        self.assertEqual(self.page.js("document.querySelectorAll('#phone-strip i, #phone-strip b, "
                                          "#phone-strip u').length"), 0)

    def test_markup_in_numbers_and_slot_levels_shows_as_text_and_never_runs(self):
        # A pushed card is stored as sent: a number may arrive as a string,
        # and a slot level is whatever key the push used. A wide screen, so
        # every value has room to show in full.
        self.visit("?char=Mira", size=(600, 900))
        self.app.push(players=[dict(PARTY[1], hp={"current": "<b>22</b>", "max": "<i>27</i>", "temp": "<u>5</u>"})])
        text = self.strip_text("<b>22</b>")
        for part in ("<i>27</i>", "<u>5</u>"):
            self.assertIn(part, text)
        self.app.push(players=[{"name": "Mira", "hp": {"current": 22, "max": 27, "temp": 0},
                                "spell_slots": {'<img src=x onerror="window.__ran=1">': {"max": 2},
                                                "1": {"max": "<s>4</s>", "used": 1},
                                                "2": {"max": 2, "remaining": "<b>1</b>"}}}])
        text = self.strip_text("<s>4</s>")
        for part in ('<img src=x onerror="window.__ran=1">', "<b>1</b>"):
            self.assertIn(part, text)
        self.assertEqual(self.page.js("document.querySelectorAll('#phone-strip b, #phone-strip i, "
                                          "#phone-strip u, #phone-strip s, #phone-strip img').length"), 0)
        self.assertIsNone(self.page.js("window.__ran"), "a pushed slot level ran as script")

    def test_the_sheet_tab_opens_on_live_conditions_quests_and_factions(self):
        self.visit("?char=Mira")
        self.page.js(_TAB % "character")
        self.app.push(players=[dict(PARTY[1], conditions=["Poisoned"], concentration="Haste")],
                      quests=QUESTS, factions=FACTIONS)
        # Read as shown, so lower-cased: badges and headings are set in capitals.
        text = self._wait(_TEXT_WITH % (json.dumps("Lantern Guild"), json.dumps("cp-live"))).lower()
        for part in ("poisoned", "haste", "find the missing ferryman", "friendly", "resolved (1)"):
            self.assertIn(part, text)
        self.assertNotIn("return the bell", text, "a resolved quest is not folded away")
        boxes = self.page.js(_BOXES % json.dumps(["cp-live", "cp-status", "cp-body"]))
        self.assertTrue(boxes["cp-live"], "the live block is not on screen")
        self.assertLessEqual(boxes["cp-live"]["b"], (boxes["cp-status"] or boxes["cp-body"])["t"] + 1,
                             "the live block is not above the character file")
        self.page.js(_TAB % "move")
        self.assertEqual(self.page.js(_BOXES % json.dumps(["cp-live"])), {"cp-live": None},
                         "the live block shows on the Move tab")

    def test_the_sheet_opens_on_the_clock_even_when_the_strip_has_no_room_for_it(self):
        self.visit("?char=Mira")
        self.page.js(_TAB % "character")
        self.app.push(world_time=WORLD_TIME)
        self.push_crowded(dict(PARTY[1], **BUSY), _CLOCK_GONE)   # the strip gives up the clock's line
        text = self._wait(_TEXT_WITH % (json.dumps(WORLD_TIME["date"]), json.dumps("cp-live")))
        for part in ("time", "season"):
            self.assertIn(WORLD_TIME[part], text)
        self.assertLess(text.index(WORLD_TIME["date"]), text.lower().index("conditions"), "the clock is not on top")

    def test_an_opened_resolved_fold_on_the_sheet_stays_open_across_pushes(self):
        self.visit("?char=Mira")
        self.page.js(_TAB % "character")
        self.app.push(players=PARTY, quests=QUESTS)
        self._wait(_TEXT_WITH % (json.dumps("Find the missing ferryman"), json.dumps("cp-live")))
        self.page.js("document.querySelector('#cp-live details > summary').click(); true")
        self._wait(_TEXT_WITH % (json.dumps("Return the bell"), json.dumps("cp-live")))
        self.app.push(players=[{"name": "Mira", "hp": {"current": 9}}])
        self.strip_text("9/27")
        self.assertIn("Return the bell", self.page.js("document.getElementById('cp-live').innerText"),
                      "the push shut the fold the player opened")

    def test_no_text_in_the_strip_sits_under_the_settings_button(self):
        for skin in ("vellum", "editorial"):
            with self.subTest(skin=skin):
                self.app.reset()
                self.visit("?char=Mira", skin=skin)
                self.app.push(world_time=WORLD_TIME)
                # A state that fills the first line and wraps (the clock leaves).
                self.push_crowded(dict(PARTY[1], **BUSY), _CLOCK_GONE)
                under = self.page.js(_TEXT_UNDER % (json.dumps("phone-strip"), json.dumps("ph-set-toggle")))
                self.assertEqual(under, [], "strip text under the ⚙ button")

    def test_a_crowded_strip_keeps_to_two_lines_on_a_small_phone(self):
        # Many conditions and long names took 150px of a 640px screen. The
        # full list is on the Sheet tab; the strip keeps to two lines when its
        # tightest form fits them.
        small = (360, 640)
        long_name = "Aldric Thornwood of the Western March"
        slots = {str(lvl): {"max": 3, "used": 1} for lvl in range(1, 6)}
        for skin in ("vellum", "editorial"):
            with self.subTest(skin=skin):
                # Two lines, as a character with only name and HP takes them.
                self.app.reset()
                self.visit("?char=Aldric", size=small, skin=skin)
                self.app.push(players=[PARTY[0]], world_time=WORLD_TIME)
                self.strip_text("31/44")
                two_lines = self.strip_height()

                # Conditions until some fold into +N: the clock gives way, and
                # the strip stays at two lines.
                self.push_crowded(PARTY[0], _FOLDED)
                self.assertLessEqual(self.strip_height(), two_lines + 1)

                # Everything at once, with long names: still two lines, the
                # HP drawn, nothing under the ⚙ button. The longest spell
                # whose tightest form fits two lines in this font; a longer
                # one takes a third line (the next test).
                self.visit("?char=" + quote(long_name), size=small, skin=skin)
                card = {"name": long_name, "hp": {"current": 31, "max": 44}, "spell_slots": slots,
                        "inspiration": True, "conditions": CONDITIONS}
                self.app.push(players=[card])
                self.strip_text("31/44")
                spell = next((spell for spell in ("Mordenkainen's Private Sanctum", "Hunger of Hadar", "Haste")
                              if self.tightest_lines(("ps-name ps-short", long_name), ("ps-hp", "♥ 30/44"),
                                                     ("ps-slots", "✦\u00a02·2·2·2·2"), ("ps-insp", "★"),
                                                     ("ps-cond", f"+{len(CONDITIONS)}"),
                                                     ("ps-cond", "◎ " + spell)) <= 2), None)
                self.assertIsNotNone(spell, "even a short spell needs a third line in this font")
                self.app.push(players=[dict(card, hp={"current": 30, "max": 44}, concentration=spell)])
                self.strip_text("30/44")
                self.assertLessEqual(self.strip_height(), two_lines + 1, f"over two lines with {spell}")
                self.assertTrue(self.page.js(_DRAWN_INSIDE % (json.dumps("phone-strip"), json.dumps("30/44"))),
                                "the HP is cut off")
                self.assertEqual(self.page.js(_TEXT_UNDER % (json.dumps("phone-strip"), json.dumps("ph-set-toggle"))),
                                 [], "strip text under the ⚙ button")

    def test_a_level_9_caster_keeps_what_matters_mid_turn_in_two_lines(self):
        # HP, concentration and conditions always show. When two lines aren't
        # enough the clock leaves first, then the slots shorten and
        # Inspiration becomes its icon; only then do conditions fold into "+N".
        # Nothing is ever cut off unseen.
        caster = {"name": "Mira", "spell_slots": {"1": {"max": 4, "used": 1}, "2": {"max": 3, "used": 1},
                                                  "3": {"max": 3}, "4": {"max": 3, "used": 2}, "5": {"max": 1}},
                  "inspiration": True, "concentration": "Hunger of Hadar"}
        every = ["Blinded", "Charmed", "Frightened", "Poisoned", "Prone", "Restrained"]
        for size in ((360, 640), (390, 844)):
            for skin in ("vellum", "editorial"):
                with self.subTest(size=size, skin=skin):
                    self.app.reset()
                    self.visit("?char=Mira", size=size, skin=skin)
                    self.app.push(players=[PARTY[1]], world_time=WORLD_TIME)   # two lines: name and HP, clock
                    self.strip_text(WORLD_TIME["date"])
                    two_lines = self.strip_height()
                    for n in (0, 2, 6):
                        conds = every[:n]
                        self.app.push(players=[dict(caster, hp={"current": 40 + n, "max": 58}, conditions=conds)])
                        self.strip_text(f"{40 + n}/58")
                        self.assertLessEqual(self.tightest_lines(
                            ("ps-name ps-short", "Mira"), ("ps-hp", f"♥ {40 + n}/58"), ("ps-slots", "✦\u00a03·2·3·1·1"),
                            ("ps-insp", "★"), *([("ps-cond", f"+{n}")] if n else []), ("ps-cond", "◎ Hunger of Hadar")),
                            2, f"this font needs a third line even for the tightest state with {n} conditions")
                        state = self.page.js(_STRIP_TOKENS)
                        texts = [text for text, _ in state["tokens"]]
                        self.assertEqual([text for text, drawn in state["tokens"] if not drawn], [],
                                         f"cut off with {n} conditions")
                        self.assertIn("◎ Hunger of Hadar", texts)
                        folded = [int(text[1:]) for text in texts if re.fullmatch(r"\+\d+", text)]
                        self.assertEqual(len([c for c in conds if c in texts]) + sum(folded), n,
                                         f"a condition neither shown nor counted: {texts}")
                        if folded:
                            self.assertFalse(state["clock"], "conditions fold while the clock shows")
                            self.assertFalse([text for text in texts if text.startswith("✦ L")],
                                             "conditions fold while the full slots show")
                        self.assertLessEqual(self.strip_height(), two_lines + 1, f"over two lines: {texts}")

    def test_a_strip_that_takes_a_third_line_shows_conditions_before_folding_them(self):
        # A level-17 caster with temp HP, Inspiration and a long concentration
        # spell can need a third line even at its tightest. How narrow a phone
        # that takes depends on the font, so the test first finds the widths
        # where it does: with no conditions the strip takes three lines,
        # nothing cut off. Once the strip takes the third line, conditions use
        # the room rather than fold into "+N": only those that would need a
        # fourth line fold.
        caster = {"name": "Mira", "hp": {"current": 60, "max": 88, "temp": 12},
                  "spell_slots": {str(lvl): {"max": n} for lvl, n in enumerate((4, 3, 3, 3, 3, 2, 2, 1, 1), 1)},
                  "inspiration": True, "concentration": "Mordenkainen's Private Sanctum"}
        every = ["Blinded", "Charmed", "Frightened", "Poisoned", "Prone", "Restrained"]
        widths = []
        for width in range(390, 319, -10):   # phones are 320px wide or more
            self.app.reset()
            self.visit("?char=Mira", size=(width, PHONE[1]))
            self.app.push(players=[caster])
            self.strip_text("60/88")
            if self.page.js(_ROW_LINES) == 3 and all(drawn for _, drawn in self.page.js(_STRIP_TOKENS)["tokens"]):
                widths.append(width)
        self.assertTrue(widths, "no phone from 390 to 320px wide needs a third line for this state in this font")
        for width in sorted({widths[0], widths[-1]}, reverse=True):   # the widest and the narrowest
            with self.subTest(width=width):
                self.app.reset()
                self.visit("?char=Mira", size=(width, PHONE[1]))
                for n in (2, 6):
                    self.app.push(players=[dict(caster, hp=dict(caster["hp"], current=60 + n), conditions=every[:n])])
                    self.strip_text(f"{60 + n}/88")
                    strip = self.page.js(_STRIP_TOKENS)
                    texts = [text for text, _ in strip["tokens"]]
                    self.assertEqual([text for text, drawn in strip["tokens"] if not drawn], [], f"{n} conditions: cut off")
                    self.assertEqual(texts[-1], "◎ Mordenkainen's Private Sanctum",
                                     f"{n} conditions: the spell doesn't end the strip: {texts}")
                    shown = [c for c in every[:n] if c in texts]
                    folded = [int(text[1:]) for text in texts if re.fullmatch(r"\+\d+", text)]
                    self.assertEqual(len(shown) + sum(folded), n, f"{n} conditions: {texts}")
                    self.assertEqual(self.page.js(_ROW_LINES), 3, f"{n} conditions took a fourth line: {texts}")
                    self.assertIs(self.page.js(_SLOTS_ICON_WITH_VALUE), True, "the ✦ ends a line apart from its slots")
                    if folded:
                        # Only what doesn't fit folds: one more needs a fourth line.
                        self.assertGreater(self.page.js(_ONE_MORE_LINES % json.dumps(every[len(shown)])), 3,
                                           f"{n} conditions: one more fits, yet folded: {texts}")

    def test_the_strip_fits_again_when_the_phone_turns(self):
        # Fitted on a wide screen, then turned upright: the conditions that no
        # longer fit fold again, so "+N" is on screen, not cut off. Upright
        # first, to find how many conditions fold there in this font.
        self.visit("?char=Aldric", size=(360, 640))
        card = self.push_crowded(PARTY[0], _FOLDED)
        self.app.reset()
        self.visit("?char=Aldric", size=(740, 360))
        self.app.push(players=[card])
        self.assertNotRegex(self.strip_text(f"{card['hp']['current']}/99"), r"\+\d",
                            "the conditions that fold upright fold on the wide screen too")
        self.page.viewport(360, 640, mobile=True)
        self._wait(_DRAWN_INSIDE % (json.dumps("phone-strip"), json.dumps("+")))

    def test_a_resize_that_keeps_the_width_redraws_nothing(self):
        # An on-screen keyboard opening and closing changes only the height:
        # the strip keeps its fit and the Sheet block isn't rebuilt.
        self.visit("?char=Mira")
        self.app.push(players=[dict(PARTY[1], **BUSY)], world_time=WORLD_TIME, quests=QUESTS)
        self.strip_text("Haste")
        self.page.js("""window.__redrawn = {strip: 0, live: 0}; window.__resizes = 0;
            addEventListener('resize', () => window.__resizes++);
            for (const [key, id] of [['strip', 'phone-strip'], ['live', 'cp-live']])
              new MutationObserver(() => window.__redrawn[key]++)
                .observe(document.getElementById(id), {childList: true, subtree: true, characterData: true});
            true""")
        # A resize has settled two frames after its event: the page's own
        # handler has run and the observers have reported.
        settled = "new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r(window.__redrawn))))"
        for i, height in enumerate((600, 500, 700, PHONE[1]), 1):
            self.page.viewport(PHONE[0], height, mobile=True)
            self._wait(f"innerHeight === {height} && window.__resizes >= {i}")
            self.assertEqual(self.page.js(settled), {"strip": 0, "live": 0}, f"redrawn at height {height}")
        # The observers do see a redraw: a new width refits the strip, and
        # only the strip.
        self.page.viewport(360, PHONE[1], mobile=True)
        self._wait("innerWidth === 360 && window.__resizes >= 5")
        redrawn = self.page.js(settled)
        self.assertGreater(redrawn["strip"], 0, "the observers missed the strip's refit")
        self.assertEqual(redrawn["live"], 0, "a new width rebuilt the Sheet block")

    def test_the_strip_and_the_live_block_are_readable_in_every_skin_and_theme(self):
        self.app.push(players=[dict(PARTY[1], **BUSY)], world_time=WORLD_TIME,
                      quests=QUESTS + [{"name": "The Ashen Hound", "status": "Threat"}],
                      factions=FACTIONS + [{"name": "River Wardens", "standing": "Suspicious"},
                                           {"name": "The Grey Choir", "standing": "Hostile"}])
        for skin in ("vellum", "editorial"):
            for theme in ("dark", "light"):
                with self.subTest(skin=skin, theme=theme):
                    self.visit("?char=Mira", skin=skin, theme=theme)
                    self.page.js(_TAB % "character")
                    self._wait(_TEXT_WITH % (json.dumps("Grey Choir"), json.dumps("cp-live")))
                    low = self.page.js(_LOW_CONTRAST % (json.dumps(["phone-strip", "cp-live"]), 4.5))
                    self.assertEqual(low, [], "text below 4.5:1 contrast, as [text, ratio]")

    def test_the_sheet_cards_are_set_at_a_phone_reading_size(self):
        # The sidebar's cards are sized for a TV's side column (names 10.5px,
        # badges 7.5px); on the Sheet tab they are read at arm's length.
        self.app.push(players=PARTY, quests=QUESTS, factions=FACTIONS)
        for skin in ("vellum", "editorial"):
            with self.subTest(skin=skin):
                self.visit("?char=Mira", skin=skin)
                self.page.js(_TAB % "character")
                self._wait(_TEXT_WITH % (json.dumps("Lantern Guild"), json.dumps("cp-live")))
                sizes = self.page.js(_FONT_SIZES % json.dumps("cp-live"))
                small = [s for s in sizes if s[1] < 10]
                self.assertEqual(small, [], "text under 10px, as [text, px]")
                names = [s for s in sizes if s[0] in ("Lantern Guild", "Find the missing ferryman")]
                self.assertEqual(len(names), 2)
                for text, px in names:
                    self.assertGreaterEqual(px, 13, text)

    def test_a_phone_with_nothing_to_show_has_no_strip(self):
        # Bound to a name the DM has not pushed, and no clock yet.
        self.visit("?char=Nobody")
        self.app.push(players=PARTY)
        self._wait("document.querySelectorAll('#char-tabs .char-tab').length > 1")
        self.assertEqual(self.page.js(_BOXES % json.dumps(["phone-strip"])), {"phone-strip": None})

    def test_the_shared_screen_shows_no_strip(self):
        # Its dice drawer remembers the last name typed there, as a phone does.
        self.app.push(players=PARTY)
        for skin in ("vellum", "editorial"):
            with self.subTest(skin=skin):
                self.visit("", DESKTOP, skin, storage={"dnd_player_name": "Mira"})
                self._wait("document.getElementById('sidebar').classList.contains('has-data')")
                self.assertEqual(self.page.js(_BOXES % json.dumps(["phone-strip"])),
                                 {"phone-strip": None})


#: The text of an element once it includes the given text, else ''. Takes
#: the text, then the element's id, both as JSON strings.
_TEXT_WITH = r"""((want, el) => {
  const text = el ? el.innerText.replace(/\u00a0/g, ' ') : '';   // no-break spaces read as spaces
  return text.includes(want) ? text : '';
})(%s, document.getElementById(%s))"""
#: Taps a phone tab the way a player does.
_TAB = "document.querySelector('.dp-tab[data-tab=\"%s\"]').click(); true"
#: True once the element's text no longer includes the given text.
_TEXT_WITHOUT = r"""((gone, el) => !!el && !el.innerText.includes(gone))(%s, document.getElementById(%s))"""
#: The pieces of text inside the first element (by id) whose line boxes
#: overlap the second element's box, as [text, ...].
_TEXT_UNDER = r"""((boxId, overId) => {
  const o = document.getElementById(overId).getBoundingClientRect(), hits = [];
  const walk = document.createTreeWalker(document.getElementById(boxId), NodeFilter.SHOW_TEXT);
  for (let n = walk.nextNode(); n; n = walk.nextNode()) {
    const r = document.createRange(); r.selectNodeContents(n);
    for (const b of r.getClientRects())
      if (b.width && b.left < o.right && o.left < b.right && b.top < o.bottom && o.top < b.bottom) {
        hits.push(n.textContent.trim()); break;
      }
  }
  return hits.filter(Boolean);
})(%s, %s)"""
#: True when the text node holding the given text is drawn inside the
#: element's box, so not cut off by it.
_DRAWN_INSIDE = r"""((id, want) => {
  const el = document.getElementById(id), box = el.getBoundingClientRect();
  const walk = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
  for (let n = walk.nextNode(); n; n = walk.nextNode()) {
    if (!n.textContent.includes(want)) continue;
    const r = document.createRange(); r.selectNodeContents(n);
    const b = r.getBoundingClientRect();
    return b.top >= box.top - 1 && b.bottom <= box.bottom + 1 && b.right <= box.right + 1;
  }
  return false;
})(%s, %s)"""
#: How many lines the strip's state row takes.
_ROW_LINES = r"""(r => r ? Math.round(r.scrollHeight / parseFloat(getComputedStyle(r).lineHeight)) : 0)(
  document.querySelector('#phone-strip .ps-row1'))"""
#: How many lines the state row would take with one more condition (given,
#: as a JSON string) shown in place of one counted in its "+N". The row is
#: put back as it was. null when nothing is folded.
_ONE_MORE_LINES = r"""(next => {
  const r = document.querySelector('#phone-strip .ps-row1');
  const more = r && [...r.children].find(s => /^\+\d+$/.test(s.textContent));
  if (!more) return null;
  const saved = more.textContent, left = +saved.slice(1) - 1;
  const add = document.createElement('span');
  add.className = 'ps-cond'; add.textContent = next;
  const gap = document.createTextNode(' ');
  more.before(add, gap);
  if (left) more.textContent = '+' + left; else more.style.display = 'none';
  const lines = Math.round(r.scrollHeight / parseFloat(getComputedStyle(r).lineHeight));
  add.remove(); gap.remove(); more.textContent = saved; more.style.display = '';
  return lines;
})(%s)"""
#: True when the slots' ✦ is drawn on the same line as the first value after
#: it, null without slots.
_SLOTS_ICON_WITH_VALUE = r"""(() => {
  const s = document.querySelector('#phone-strip .ps-slots');
  if (!s) return null;
  const text = s.firstChild, top = i => {
    const r = document.createRange(); r.setStart(text, i); r.setEnd(text, i + 1);
    return Math.round(r.getClientRects()[0].top); };
  return top(0) === top(2);
})()"""
#: True once the clock has left the strip (the state needs its line).
_CLOCK_GONE = "!!document.querySelector('#phone-strip .ps-row1') && !document.querySelector('#phone-strip .ps-row2')"
#: True when some conditions are folded into "+N".
_FOLDED = r"[...document.querySelectorAll('#phone-strip .ps-row1 > span')].some(s => /^\+\d+$/.test(s.textContent))"
#: How many lines the strip's state row takes with just the given items (a
#: list of [class, text], as JSON) in place of its own; the row is put back.
_LINES_WITH = r"""(items => {
  const r = document.querySelector('#phone-strip .ps-row1');
  const saved = [...r.childNodes];
  r.replaceChildren(...items.flatMap(([cls, text], i) => {
    const s = document.createElement('span');
    s.className = cls; s.textContent = text;
    return i ? [document.createTextNode(' '), s] : [s];
  }));
  const lines = Math.round(r.scrollHeight / parseFloat(getComputedStyle(r).lineHeight));
  r.replaceChildren(...saved);
  return lines;
})(%s)"""
#: The strip as drawn: each item of its first row as [text, fully drawn
#: inside the strip, not cut off or shortened with "…"], and whether the
#: clock row is drawn.
_STRIP_TOKENS = r"""(() => {
  const strip = document.getElementById('phone-strip'), box = strip.getBoundingClientRect();
  const drawn = el => { const b = el.getBoundingClientRect();
    return b.width > 0 && b.top >= box.top - 1 && b.bottom <= box.bottom + 1
        && b.left >= box.left - 1 && b.right <= box.right + 1 && el.scrollWidth <= el.clientWidth + 1; };
  const row1 = strip.querySelector('.ps-row1'), row2 = strip.querySelector('.ps-row2');
  return { tokens: row1 ? [...row1.children].map(el => [el.textContent.replace(/\u00a0/g, ' '), drawn(el)]) : [],
           clock: !!row2 && drawn(row2) };
})()"""
#: Every piece of text on screen inside the elements with these ids whose
#: contrast (WCAG) with what is behind it is below the given ratio, as
#: [text, ratio]. Translucent colours are blended as drawn: the text over
#: the stack of backgrounds behind it, each faded by its opacity.
_LOW_CONTRAST = r"""((ids, min) => {
  const parse = c => { const v = (c.match(/[\d.]+/g) || []).map(Number);
                       return v.length < 3 ? null : [v[0], v[1], v[2], v.length > 3 ? v[3] : 1]; };
  const over = (top, a, under) => under.map((u, i) => top[i] * a + u * (1 - a));
  const lum = rgb => rgb.map(v => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; })
                        .reduce((s, v, i) => s + v * [0.2126, 0.7152, 0.0722][i], 0);
  const behind = el => {           // the drawn colour of el's background
    const layers = [];
    for (let e = el; e; e = e.parentElement) {
      const c = parse(getComputedStyle(e).backgroundColor);
      if (c && c[3] > 0) { layers.push(c); if (c[3] >= 1) break; }
    }
    let rgb = [255, 255, 255];
    layers.reverse().forEach(c => { rgb = over(c, c[3], rgb); });
    return rgb;
  };
  const out = [];
  ids.forEach(id => {
    const walk = document.createTreeWalker(document.getElementById(id), NodeFilter.SHOW_TEXT);
    for (let n = walk.nextNode(); n; n = walk.nextNode()) {
      const el = n.parentElement, text = n.textContent.trim();
      // checkVisibility: a shut <details> keeps its content laid out but undrawn.
      if (!text || !el.checkVisibility({ visibilityProperty: true })) continue;
      const fg = parse(getComputedStyle(el).color);
      let alpha = fg[3];
      for (let e = el; e; e = e.parentElement) alpha *= +getComputedStyle(e).opacity;
      const bg = behind(el), a = lum(over(fg, alpha, bg)), b = lum(bg);
      const ratio = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
      if (ratio < min) out.push([text, Math.round(ratio * 100) / 100]);
    }
  });
  return out;
})(%s, %s)"""
#: Every piece of text on screen inside the element with this id, with its
#: font size in px, as [text, px].
_FONT_SIZES = r"""(id => {
  const out = [], walk = document.createTreeWalker(document.getElementById(id), NodeFilter.SHOW_TEXT);
  for (let n = walk.nextNode(); n; n = walk.nextNode()) {
    const el = n.parentElement, text = n.textContent.trim();
    if (text && el.checkVisibility({ visibilityProperty: true }))
      out.push([text, parseFloat(getComputedStyle(el).fontSize)]);
  }
  return out;
})(%s)"""
#: Layout boxes of the elements with these ids that are on screen (null if not).
_BOXES = r"""(ids => Object.fromEntries(ids.map(id => {
  const el = document.getElementById(id);
  if (!el || !el.getClientRects().length) return [id, null];
  const b = el.getBoundingClientRect();
  return [id, b.width && b.height ? { l: b.left, t: b.top, r: b.right, b: b.bottom } : null];
})))(%s)"""


if __name__ == "__main__":
    unittest.main()
