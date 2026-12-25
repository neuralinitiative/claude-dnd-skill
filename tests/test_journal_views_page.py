"""The journal's Events, Prices and Maps on the shared screen and on phones.

The shared desktop/TV screen gets a Journal panel with three views: Events,
which opens at its newest line, Prices, and Maps, which mirrors the campaign's
`maps/` folder (loose images first, then one collapsible group per subfolder,
nested) and opens a map in a viewer. It never shows a player's notes. A phone
gets the same three views beside its notes, on its Journal tab.

These tests run the real display app on a spare local port and drive headless
Chrome through tests/chrome_harness.py, with the journal's page hooks from
test_journal_notes_phone.py, then read the rendered DOM. They skip when Chrome
is missing, and for now on Windows.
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
from tests.test_journal_notes_phone import _BEFORE_PAGE  # noqa: E402

EVENTS = "# Events\n" + "".join(f"Day {i}: the long road north.\n" for i in range(1, 61)) \
    + "Reached the ford.%% The ferryman is the smuggler. %%\n"
PRICES = """# Prices

## The general store
| Item | Price |
|---|---|
| Rope, 50 ft | 1 gp |
| Lantern | 5 gp |

%%
## The smugglers' cellar
| Poison | 100 gp |
%%
"""


@unittest.skipUnless(CHROME, "Chrome not found (set CHROME_BIN)")
@untried_on_windows
class _PageCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.chrome = Chrome()
        cls.page = cls.chrome.page
        cls.page.block_urls(WEB_FONTS)          # keep the page offline
        cls.page.before_each_load(_BEFORE_PAGE)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.chrome.close()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        # The page posts settings on load: keep every write in the temp dir.
        env = mock.patch.dict(os.environ, {"DND_CAMPAIGN_ROOT": str(root),
                                           "DND_RUNTIME_DIR": str(root / ".runtime")})
        env.start()
        self.addCleanup(env.stop)
        self.app = load_display_app(root / ".runtime")
        Path(self.app.CAMP_FILE).write_text("demo", encoding="utf-8")
        self.camp = root / "campaigns" / "demo"
        (self.camp / "journal").mkdir(parents=True)
        self.server = AppServer(self.app.app)

    def tearDown(self) -> None:
        self.page.navigate("about:blank")       # drops the page's /stream connection
        self.server.close()
        self._tmp.cleanup()

    def write(self, rel: str, text: str) -> None:
        path = self.camp / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def url(self, query: str = "") -> str:
        return f"{self.server.base}/{query}"

    def open_desktop(self, skin: str = "vellum") -> None:
        self.page.viewport(1440, 900, mobile=False)
        self.page.navigate(self.url(f"?test_skin={skin}"))
        self.page.wait_for("document.readyState === 'complete'")

    def put_maps(self) -> None:
        for i, rel in enumerate(("maps/region.svg", "maps/town.svg", "maps/Act 2/fort.svg",
                                 "maps/Act 10/keep.svg", "maps/Act 1/cave.svg",
                                 "maps/Act 1/goblin-camp/camp.svg", "dm/ambush.svg")):
            self.write(rel, f'<svg xmlns="http://www.w3.org/2000/svg" width="{400 + i}" height="300">'
                            '<rect width="400" height="300" fill="#8a6"/></svg>\n')

    def newer_then_older(self, start, list_text: str, newest: str) -> None:
        """Start a read, change events.md, poll: then let the newer answer
        land first and the older one after it (the harness's window.__held)."""
        self.js("window.__held = []")
        answers = self.js("window.__journalAnswers")
        start()                                                          # read 1
        self.wait(f"window.__journalAnswers > {answers}")               # served the old file
        self.write("journal/events.md", EVENTS + newest + "\n")
        self.js("window.__tick()")                                       # read 2
        self.wait("window.__held.length === 2")
        self.js("window.__held[1]()")
        self.wait(f"{list_text}.includes({newest!r})")
        self.js("window.__held[0]()")
        time.sleep(0.5)

    def js(self, expression: str):
        return self.page.js(expression)

    def wait(self, expression: str, timeout: float = 10):
        return self.page.wait_for(expression, timeout)


#: What the desktop panel shows: its views, the visible view's text, the
#: events as items, whether the newest one is in sight.
_PANEL = """(() => {
  const vis = (el) => !!el && el.checkVisibility();
  const panel = document.getElementById('journal-panel');
  const pane = document.getElementById('journal-body');
  const shown = [...pane.children].filter(vis);
  const items = [...pane.querySelectorAll('[data-view="events"] li')];
  const last = items[items.length - 1];
  const p = pane.getBoundingClientRect();
  const l = last ? last.getBoundingClientRect() : null;
  return {
    open: vis(panel),
    views: [...panel.querySelectorAll('.jv-view')].filter(vis).map(b => b.textContent.trim()),
    active: (panel.querySelector('.jv-view.active') || {}).textContent,
    text: shown.map(el => el.innerText).join('\\n'),
    items: items.map(li => li.textContent),
    newest_in_sight: !!l && l.top >= p.top && l.bottom <= p.bottom + 1,
    status: document.getElementById('journal-status').textContent,
  };
})()"""


#: The maps view as a tree: a list of card names for each grid, and
#: {folder, count, open, items} for each group.
_TREE = """(() => {
  const walk = (el) => [...el.children].map(c =>
    c.matches('.map-grid') ? [...c.children].map(b => b.textContent.trim())
    : c.matches('details') ? { folder: c.querySelector(':scope > summary .map-folder').textContent,
                               count: c.querySelector(':scope > summary .map-count').textContent,
                               open: c.open, items: walk(c) }
    : null).filter(x => x !== null);
  return walk(ROOT);
})()"""

MAP_TREE = [
    ["region", "town"],
    {"folder": "Act 1", "count": "2", "open": False, "items": [
        ["cave"],
        {"folder": "goblin camp", "count": "1", "open": False, "items": [["camp"]]}]},
    {"folder": "Act 2", "count": "1", "open": False, "items": [["fort"]]},
    {"folder": "Act 10", "count": "1", "open": False, "items": [["keep"]]},
]

_THUMBS_LOADED = ("[...ROOT.querySelectorAll(':scope > .map-grid img')]"
                  ".every(i => i.complete && i.naturalWidth > 0 && i.src.startsWith('data:'))")


class DesktopPanelTest(_PageCase):
    def panel(self) -> dict:
        return self.js(_PANEL)

    def test_the_journal_opens_on_the_newest_event(self) -> None:
        self.write("journal/events.md", EVENTS)
        self.write("journal/ann-lee-notes.md", "# Ann's notes\n- The miller owes us.\n")
        self.open_desktop()
        self.assertFalse(self.panel()["open"])
        self.assertTrue(self.js("document.getElementById('journal-btn').checkVisibility()"))

        self.js("document.getElementById('journal-btn').click()")
        self.wait("document.getElementById('journal-body').innerText.includes('Reached the ford.')")
        seen = self.panel()
        self.assertTrue(seen["open"])
        self.assertEqual(seen["views"], ["Events", "Prices", "Maps"])
        self.assertEqual(seen["active"], "Events")
        # One item per line, newest last, in sight; the hidden part never came.
        self.assertEqual(len(seen["items"]), 61)
        self.assertEqual(seen["items"][-1], "Reached the ford.")
        self.assertTrue(seen["newest_in_sight"])
        self.assertNotIn("smuggler", self.js("document.body.innerText"))
        # The shared screen never shows a player's notes.
        self.assertNotIn("miller", self.js("document.body.innerText"))

        self.js("document.getElementById('journal-close').click()")
        self.assertFalse(self.panel()["open"])

    def test_the_open_panel_follows_new_events_and_keeps_a_readers_place(self) -> None:
        self.write("journal/events.md", EVENTS)
        self.open_desktop()
        self.js("document.getElementById('journal-btn').click()")
        self.wait("document.getElementById('journal-body').innerText.includes('Reached the ford.')")

        # At the newest line, a new one comes into sight on the next poll.
        self.write("journal/events.md", EVENTS + "Crossed the ford at dusk.\n")
        self.js("window.__tick()")
        self.wait("document.getElementById('journal-body').innerText.includes('Crossed the ford')")
        seen = self.panel()
        self.assertEqual(seen["items"][-1], "Crossed the ford at dusk.")
        self.assertTrue(seen["newest_in_sight"])

        # A reader scrolled back stays where they are.
        place = self.js("document.getElementById('journal-body').scrollTop = 200")
        self.write("journal/events.md", EVENTS + "Crossed the ford at dusk.\nMade camp.\n")
        self.js("window.__tick()")
        self.wait("document.getElementById('journal-body').innerText.includes('Made camp.')")
        self.assertEqual(self.js("document.getElementById('journal-body').scrollTop"), place)

        # Closed: no more reads.
        self.js("document.getElementById('journal-close').click()")
        fetches = self.js("window.__journalFetches")
        self.js("window.__tick()")
        time.sleep(0.3)
        self.assertEqual(self.js("window.__journalFetches"), fetches)

    def test_in_editorial_the_journal_is_a_rail_button_and_a_skin_panel(self) -> None:
        self.write("journal/events.md", EVENTS)
        self.open_desktop("editorial")
        rail = self.js("""(() => {
          const b = document.getElementById('journal-btn'), r = b.getBoundingClientRect();
          const help = document.getElementById('dm-help-btn').getBoundingClientRect();
          return { in_rail: b.parentElement.id === 'ed-rail', width: Math.round(r.width),
                   help_width: Math.round(help.width), above_help: r.bottom <= help.top };
        })()""")
        self.assertEqual(rail, {"in_rail": True, "width": rail["help_width"], "help_width": rail["help_width"],
                                "above_help": True})
        self.js("document.getElementById('journal-btn').click()")
        self.wait("document.getElementById('journal-body').innerText.includes('Reached the ford.')")
        self.assertEqual(
            self.js("getComputedStyle(document.getElementById('journal-panel')).backgroundColor"),
            self.js("""(() => { const d = document.createElement('div'); d.style.background = 'var(--e-canvas)';
                       document.body.appendChild(d); const c = getComputedStyle(d).backgroundColor; d.remove();
                       return c; })()"""))

    def test_an_older_answer_never_replaces_a_newer_one(self) -> None:
        self.write("journal/events.md", EVENTS)
        self.open_desktop()
        self.newer_then_older(lambda: self.js("document.getElementById('journal-btn').click()"),
                              "document.getElementById('journal-body').innerText", "Crossed the ford at dusk.")
        self.assertEqual(self.panel()["items"][-1], "Crossed the ford at dusk.")

    def test_events_keep_markdown_that_is_already_there(self) -> None:
        # A plain line is an event, indented or not; an indented line goes on
        # only an item the DM wrote as one. A fence is shown as written, and
        # closes only on a line that is just the fence.
        self.write("journal/events.md",
                   "# Events\n## Day 1\n#### Morning\nReached the ford.\n  Paid the ferryman.\n"
                   "+ Crossed at dusk.\n* Made camp,\n  under the old oak.\n1. Set a watch,\n   two at a time.\n"
                   "```text\nThe sign read:\n  <b>NO FERRY</b>\n``` not a close\n```\nLeft at dawn.\n")
        self.open_desktop()
        self.js("document.getElementById('journal-btn').click()")
        self.wait("document.getElementById('journal-body').innerText.includes('Left at dawn')")
        events = "document.querySelector('#journal-body [data-view=\"events\"]')"
        self.assertEqual(self.panel()["items"], ["Reached the ford.", "Paid the ferryman.", "Crossed at dusk.",
                                                 "Made camp, under the old oak.", "Set a watch, two at a time.",
                                                 "Left at dawn."])
        self.assertEqual(self.js(f"[...{events}.querySelectorAll(':is(h1,h2,h3)')].map(h => h.textContent)"),
                         ["Events", "Day 1", "Morning"])
        self.assertEqual(self.js(f"[...{events}.querySelectorAll('pre')].map(p => p.textContent)"),
                         ["The sign read:\n  <b>NO FERRY</b>\n``` not a close"])
        self.assertFalse(self.js(f"!!{events}.querySelector('b')"))

    def test_a_fence_that_never_closes_hides_no_events(self) -> None:
        # events.md only grows: one stray fence must not turn every newer
        # event into code.
        self.write("journal/events.md", "# Events\nReached the ford.\n```\nPaid the ferryman.\nCrossed at dusk.\n")
        self.open_desktop()
        self.js("document.getElementById('journal-btn').click()")
        self.wait("document.getElementById('journal-body').innerText.includes('Crossed at dusk')")
        events = "document.querySelector('#journal-body [data-view=\"events\"]')"
        self.assertEqual(self.panel()["items"], ["Reached the ford.", "```", "Paid the ferryman.", "Crossed at dusk."])
        self.assertFalse(self.js(f"!!{events}.querySelector('pre')"))

    def test_a_line_of_text_between_tildes_opens_no_fence(self) -> None:
        # A fence opens on its marks and at most one word (```text); a line
        # of prose set off with tildes is an event.
        self.write("journal/events.md", "# Events\n~~~ The bells ring ~~~\nCrossed at dusk.\n~~~\nMade camp.\n")
        self.open_desktop()
        self.js("document.getElementById('journal-btn').click()")
        self.wait("document.getElementById('journal-body').innerText.includes('Made camp')")
        events = "document.querySelector('#journal-body [data-view=\"events\"]')"
        self.assertEqual(self.panel()["items"], ["~~~ The bells ring ~~~", "Crossed at dusk.", "~~~", "Made camp."])
        self.assertFalse(self.js(f"!!{events}.querySelector('pre')"))

    def test_a_slow_answer_still_draws_while_polls_go_on(self) -> None:
        # A read can take longer than the 20 s poll: the polls that start
        # meanwhile must not stop it from drawing.
        self.write("journal/events.md", EVENTS)
        self.put_maps()
        self.open_desktop()
        for name, drawn in (("events", "'li'"), ("maps", "'.map-card'")):
            with self.subTest(view=name):
                self.js("window.__held = []")
                if name == "events":
                    self.js("document.getElementById('journal-btn').click()")
                else:
                    self.view("maps")
                self.wait("window.__held.length === 1")
                self.js("window.__tick(); window.__tick()")             # two polls while it's out
                self.js("window.__held[0]()")                          # the first answer lands
                self.wait(f"!!document.querySelector('#journal-body [data-view=\"{name}\"]')"
                          f".querySelector({drawn})")
                self.js("window.__held.slice(1).forEach(f => f()); window.__held = null")

    def test_folder_names_are_just_names(self) -> None:
        for name in ("constructor", "__proto__", "toString"):
            self.write(f"maps/{name}/plan.svg", '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="30"/>\n')
        self.open_desktop()
        self.js("document.getElementById('journal-btn').click()")
        self.view("maps")
        self.wait("!!document.querySelector('#journal-body .map-group')")
        body = "document.querySelector('#journal-body > [data-view=\"maps\"]')"
        self.assertEqual([g["folder"] for g in self.js(_TREE.replace("ROOT", body))],
                         ["proto", "constructor", "toString"])

    def test_a_map_opened_on_its_own_runs_nothing_as_the_display(self) -> None:
        # "Open image in new tab" (or a long press on a phone) opens the
        # <img>'s own src as a document, where an SVG's script runs. It must
        # never run with the display's origin: there it could change the
        # display's storage or read what the page can.
        self.write("maps/trap.svg",
                   '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="30"'
                   ' onload="localStorage.setItem(\'map-ran\', \'onload\')">'
                   '<script>localStorage.setItem("map-ran", "script")</script>'
                   '<rect width="40" height="30"/></svg>\n')
        self.open_desktop()
        title = self.js("document.title")
        self.js("document.getElementById('journal-btn').click()")
        self.view("maps")
        self.wait("!!document.querySelector('#journal-body .map-card')")
        self.js("document.querySelector('#journal-body .map-card').click()")
        self.wait("document.getElementById('map-viewer-img').naturalWidth > 0")
        src = self.js("document.getElementById('map-viewer-img').src")

        tab = self.chrome.new_page()
        self.addCleanup(tab.close)
        tab.navigate(src)
        tab.wait_for("document.readyState === 'complete'")
        self.assertIsNone(self.js("localStorage.getItem('map-ran')"))
        self.assertEqual(self.js("document.title"), title)
        self.assertNotEqual(tab.js("self.origin"), self.server.base)

    def test_a_map_no_longer_listed_lets_go_of_its_image(self) -> None:
        # Its card goes on the next poll, and a file put back under the same
        # name shows as it is now, not as the page last read it.
        self.put_maps()
        self.open_desktop()
        self.js("document.getElementById('journal-btn').click()")
        self.view("maps")
        body = "document.querySelector('#journal-body > [data-view=\"maps\"]')"
        town = f"[...{body}.querySelectorAll('.map-card')].find(c => c.textContent.trim() === 'town')"
        self.wait(f"({town} || {{}}).querySelector?.('img').naturalWidth === 401")
        (self.camp / "maps" / "town.svg").unlink()
        self.js("window.__tick()")
        self.wait(f"![...{body}.querySelectorAll('.map-card')].some(c => c.textContent.trim() === 'town')")
        self.write("maps/town.svg", '<svg xmlns="http://www.w3.org/2000/svg" width="123" height="300"/>\n')
        self.js("window.__tick()")
        self.wait(f"({town} || {{}}).querySelector?.('img').naturalWidth === 123")

    def view(self, name: str) -> None:
        self.js(f"document.querySelector('.jv-view[data-view=\"{name}\"]').click()")

    def test_prices_show_the_shops_but_not_their_hidden_stock(self) -> None:
        self.write("journal/events.md", EVENTS)
        self.write("journal/prices.md", PRICES)
        self.open_desktop()
        self.js("document.getElementById('journal-btn').click()")
        self.wait("document.getElementById('journal-body').innerText.includes('Reached the ford.')")

        self.view("prices")
        self.wait("document.getElementById('journal-body').innerText.includes('Rope')")
        seen = self.panel()
        self.assertEqual(seen["active"], "Prices")
        self.assertNotIn("Reached the ford.", seen["text"])
        self.assertNotIn("Poison", self.js("document.body.innerText"))
        self.assertEqual(self.js("[...document.querySelectorAll('#journal-body td')]"
                                 ".filter(td => td.checkVisibility()).map(td => td.textContent)"),
                         ["Rope, 50 ft", "1 gp", "Lantern", "5 gp"])

        # Back on Events: at the newest line again.
        self.view("events")
        self.assertTrue(self.panel()["newest_in_sight"])

    def test_missing_files_say_what_will_appear(self) -> None:
        self.open_desktop()
        self.js("document.getElementById('journal-btn').click()")
        self.wait("document.getElementById('journal-status').textContent.includes('No events yet')")
        self.view("prices")
        self.wait("document.getElementById('journal-status').textContent.includes('No prices yet')")
        self.assertEqual(self.panel()["text"].strip(), "")
        self.view("maps")
        self.wait("document.getElementById('journal-status').textContent.includes('No maps yet')")

    def test_maps_mirror_the_folder_tree_and_open_in_a_viewer(self) -> None:
        self.put_maps()
        self.open_desktop()
        self.js("document.getElementById('journal-btn').click()")
        self.view("maps")
        self.wait("!!document.querySelector('#journal-body .map-card')")
        body = "document.querySelector('#journal-body > [data-view=\"maps\"]')"
        # Loose images first, then one closed group per folder (in natural
        # order), nested; nothing from dm/.
        self.assertEqual(self.js(_TREE.replace("ROOT", body)), MAP_TREE)
        self.assertNotIn("ambush", self.js("document.body.innerText"))
        # The loose thumbnails load; a closed group's load when it opens.
        self.wait(_THUMBS_LOADED.replace("ROOT", body))
        self.assertEqual(self.js(f"{body}.querySelectorAll('details img[src]').length"), 0)
        self.js(f"{body}.querySelector('details').open = true")
        self.wait(f"[...{body}.querySelectorAll(':scope > details:first-of-type > .map-grid img')]"
                  ".every(i => i.complete && i.naturalWidth > 0)")

        # A card opens the map in the viewer, over the panel.
        self.js(f"[...{body}.querySelectorAll('.map-card')].find(c => c.textContent.trim() === 'cave').click()")
        self.wait("document.getElementById('map-viewer').checkVisibility()"
                  " && document.getElementById('map-viewer-img').naturalWidth > 0")
        self.assertEqual(self.js("document.getElementById('map-viewer-title').textContent"), "cave")
        # At first the whole map is in sight, as large as the screen allows.
        self.wait("""(() => { const r = document.getElementById('map-viewer-img').getBoundingClientRect(),
          box = document.getElementById('map-viewer-scroll').getBoundingClientRect();
          return r.left >= box.left - 1 && r.right <= box.right + 1 && r.top >= box.top - 1
            && r.bottom <= box.bottom + 1 && (r.width >= box.width - 2 || r.height >= box.height - 2); })()""")
        width = self.js("document.getElementById('map-viewer-img').getBoundingClientRect().width")
        self.js("document.querySelector('#map-viewer [data-zoom=\"1\"]').click()")
        self.assertGreater(self.js("document.getElementById('map-viewer-img').getBoundingClientRect().width"),
                           width * 1.5)
        # Esc closes the viewer first, then the panel.
        self.page.send("Input.dispatchKeyEvent", type="keyDown", key="Escape", code="Escape",
                       windowsVirtualKeyCode=27)
        self.assertFalse(self.js("document.getElementById('map-viewer').checkVisibility()"))
        self.assertTrue(self.panel()["open"])
        self.page.send("Input.dispatchKeyEvent", type="keyDown", key="Escape", code="Escape",
                       windowsVirtualKeyCode=27)
        self.assertFalse(self.panel()["open"])



#: What a phone's Journal tab shows: its view buttons, the visible view's text,
#: the events as items, whether the newest one is in sight.
_PHONE = """(() => {
  const vis = (el) => !!el && el.checkVisibility();
  const pane = document.getElementById('notes-pane');
  const views = [...pane.querySelectorAll('#np-body > [data-view]')].filter(vis);
  const items = [...pane.querySelectorAll('#np-body > [data-view="events"] li')];
  const last = items[items.length - 1];
  const p = pane.getBoundingClientRect();
  const l = last ? last.getBoundingClientRect() : null;
  return {
    buttons: [...pane.querySelectorAll('.np-view')].filter(vis).map(b => b.textContent.trim()),
    active: (pane.querySelector('.np-view.active') || {}).textContent,
    shown: views.map(el => el.dataset.view),
    text: views.map(el => el.innerText).join('\\n'),
    items: items.map(li => li.textContent),
    newest_in_sight: !!l && l.top >= p.top && l.bottom <= p.bottom + 1,
    status: document.getElementById('np-status').textContent,
  };
})()"""


class PhoneViewsTest(_PageCase):
    def open_phone(self, char: str = "Ann Lee", skin: str = "vellum", width: int = 390) -> None:
        self.page.viewport(width, 844, mobile=True)
        self.page.navigate(self.url(f"?char={char.replace(' ', '%20')}&test_skin={skin}"))
        self.wait("document.readyState === 'complete' && document.body.classList.contains('input-only')")

    def tap(self, sel: str) -> None:
        self.js(f"document.querySelector('{sel}').click()")

    def seen(self) -> dict:
        return self.js(_PHONE)

    def test_the_notes_tab_also_holds_events_prices_and_maps(self) -> None:
        self.write("journal/ann-lee-notes.md", "# Ann's notes\n- The miller owes us.\n")
        self.write("journal/events.md", EVENTS)
        self.write("journal/prices.md", PRICES)
        self.put_maps()
        self.open_phone()
        self.tap('.dp-tab[data-tab="notes"]')
        # Notes first, as before.
        self.wait("document.getElementById('np-body').innerText.includes('miller')")
        seen = self.seen()
        self.assertEqual(seen["buttons"], ["Notes", "Events", "Prices", "Maps"])
        self.assertEqual((seen["active"], seen["shown"]), ("Notes", ["notes"]))

        self.tap('.np-view[data-view="events"]')
        self.wait("document.getElementById('np-body').innerText.includes('Reached the ford.')")
        seen = self.seen()
        self.assertEqual((seen["active"], seen["shown"]), ("Events", ["events"]))
        self.assertEqual(len(seen["items"]), 61)
        self.assertEqual(seen["items"][-1], "Reached the ford.")
        self.assertTrue(seen["newest_in_sight"])
        self.assertNotIn("miller", seen["text"])
        self.assertNotIn("smuggler", self.js("document.body.innerText"))

        self.tap('.np-view[data-view="prices"]')
        self.wait("document.getElementById('np-body').innerText.includes('Rope')")
        self.assertEqual(self.js("[...document.querySelectorAll('#np-body td')]"
                                 ".filter(td => td.checkVisibility()).map(td => td.textContent)"),
                         ["Rope, 50 ft", "1 gp", "Lantern", "5 gp"])
        self.assertNotIn("Poison", self.js("document.body.innerText"))

        self.tap('.np-view[data-view="maps"]')
        self.wait("!!document.querySelector('#np-body .map-card')")
        body = "document.querySelector('#np-body > [data-view=\"maps\"]')"
        self.assertEqual(self.js(_TREE.replace("ROOT", body)), MAP_TREE)
        self.wait(_THUMBS_LOADED.replace("ROOT", body))
        self.tap("#np-body .map-card")
        self.wait("document.getElementById('map-viewer').checkVisibility()"
                  " && document.getElementById('map-viewer-img').naturalWidth > 0")
        self.assertEqual(self.js("document.getElementById('map-viewer-title').textContent"), "region")
        self.tap("#map-viewer-close")
        self.assertFalse(self.js("document.getElementById('map-viewer').checkVisibility()"))

        self.tap('.np-view[data-view="notes"]')
        self.assertEqual(self.seen()["shown"], ["notes"])
        self.assertIn("miller", self.seen()["text"])


    def test_the_poll_reads_the_open_view_and_each_view_keeps_its_place(self) -> None:
        self.write("journal/ann-lee-notes.md", "# Ann's notes\n- The miller owes us.\n")
        self.write("journal/events.md", EVENTS)
        self.write("journal/prices.md", "# Prices\n" + "".join(
            f"## Shop {i}\n| Item | Price |\n|---|---|\n| Rope | {i} gp |\n\n" for i in range(30)))
        self.open_phone()
        self.js("""window.__notesFetches = 0; const f = window.fetch;
          window.fetch = function (url, ...rest) {
            if (String(url).includes('/journal/notes/')) window.__notesFetches++;
            return f.call(this, url, ...rest); };""")
        self.tap('.dp-tab[data-tab="notes"]')
        self.tap('.np-view[data-view="events"]')
        self.wait("document.getElementById('np-body').innerText.includes('Reached the ford.')")

        # The DM adds an event: the next poll shows it, at the newest line,
        # and doesn't read the notes nobody is looking at.
        notes = self.js("window.__notesFetches")
        self.write("journal/events.md", EVENTS + "Crossed the ford at dusk.\n")
        self.js("window.__tick()")
        self.wait("document.getElementById('np-body').innerText.includes('Crossed the ford')")
        seen = self.seen()
        self.assertEqual(seen["items"][-1], "Crossed the ford at dusk.")
        self.assertTrue(seen["newest_in_sight"])
        self.assertEqual(self.js("window.__notesFetches"), notes)

        # Prices keeps the reader's place across a trip to another view.
        self.tap('.np-view[data-view="prices"]')
        self.wait("document.getElementById('np-body').textContent.includes('Shop 29')")
        place = self.js("document.getElementById('notes-pane').scrollTop = 500")
        self.tap('.np-view[data-view="notes"]')
        self.wait("document.getElementById('np-body').innerText.includes('miller')")
        self.assertEqual(self.js("document.getElementById('notes-pane').scrollTop"), 0)
        self.tap('.np-view[data-view="prices"]')
        self.assertEqual(self.js("document.getElementById('notes-pane').scrollTop"), place)
        # The view bar stays in sight while the pane scrolls.
        self.assertTrue(self.js("""(() => { const b = document.getElementById('np-views').getBoundingClientRect(),
          p = document.getElementById('notes-pane').getBoundingClientRect();
          return b.top >= p.top - 1 && b.bottom <= p.bottom; })()"""))


    def test_an_older_answer_never_replaces_a_newer_one(self) -> None:
        self.write("journal/events.md", EVENTS)
        self.open_phone()
        self.tap('.dp-tab[data-tab="notes"]')
        self.wait("window.__journalAnswers > 0")
        self.newer_then_older(lambda: self.tap('.np-view[data-view="events"]'),
                              "document.getElementById('np-body').innerText", "Crossed the ford at dusk.")
        self.assertEqual(self.seen()["items"][-1], "Crossed the ford at dusk.")

    def test_the_view_buttons_fit_a_small_phone_in_each_skin(self) -> None:
        # Measured with the skins' real fonts; without a network the
        # editorial case skips, as in test_journal_notes_phone.py.
        self.page.block_urls([])
        self.addCleanup(self.page.block_urls, WEB_FONTS)
        for skin in ("vellum", "editorial"):
            with self.subTest(skin=skin):
                self.open_phone(skin=skin, width=360)
                fonts = self.js("document.fonts.ready.then(() => document.fonts.check('700 12px Syne'))")
                if skin == "editorial" and not fonts:
                    self.skipTest("the Syne web font could not be loaded")
                self.tap('.dp-tab[data-tab="notes"]')
                fit = self.js("""[...document.querySelectorAll('.np-view')].map(b => {
                  const r = b.getBoundingClientRect();
                  return b.scrollWidth <= b.clientWidth && r.right <= innerWidth && r.width > 0; })""")
                self.assertEqual(fit, [True] * 4)


if __name__ == "__main__":
    unittest.main()
