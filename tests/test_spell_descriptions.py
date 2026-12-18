"""A spell on the character sheet can carry its own level and description.

WHY
===
The sheet modal listed spells as plain names, and clicking one looked the name
up in the bundled SRD. A homebrew spell, or one the dataset lacks, opened on
"not in the local dataset", so the player could not read what their own spell
does. A pushed spell may now be an object, `{"name", "level", "desc"}`, as
well as a plain string: the sheet shows its level, and the spell modal shows
the pushed description.

The sheet tests drive the real page in headless Chrome (tests/chrome_harness.py),
against the real app on a spare port: stats go in through `/stats`, the page
gets them over `/stream`, and the tests click what a player clicks. They skip
when no Chrome or Chromium is installed, and for now on Windows.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from chrome_harness import (CHROME, AppServer, Chrome, display_runtime,  # noqa: E402
                            load_display_app, untried_on_windows)

REPO = Path(__file__).resolve().parent.parent
DISPLAY = REPO / "skills" / "dnd" / "display"


@unittest.skipUnless(CHROME, "Chrome or Chromium not available")
@untried_on_windows
class SpellSheetTest(unittest.TestCase):
    """The sheet modal on the desktop/TV view, in a real browser."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.app = load_display_app(Path(cls._tmp.name))
        cls.client = cls.app.app.test_client()
        cls._server = AppServer(cls.app.app)
        cls.url = cls._server.base + "/"
        try:
            cls.browser = Chrome()
        except BaseException:
            cls._server.close()
            cls._tmp.cleanup()
            raise
        cls.page = cls.browser.page

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.close()
        cls._server.close()
        cls._tmp.cleanup()

    def _load(self, url: str) -> None:
        # Mark the current document, so a reload of the same URL is not
        # mistaken for done while the old page is still up.
        self.page.js("window.__previousPage = true")
        self.page.navigate(url)
        self.page.wait_for(f"!window.__previousPage && location.href === {json.dumps(url)}"
                           " && document.readyState !== 'loading' && typeof openSheet === 'function'")

    def _show_sheet(self, spells: dict) -> None:
        """Push one caster with these spells, load the page, open the sheet."""
        r = self.client.post("/stats", json={"replace_players": True, "players": [{
            "name": "Ann", "class": "Wizard 5", "level": 5,
            "hp": {"current": 30, "max": 30}, "sheet": {"spells": spells}}]})
        self.assertIn(r.status_code, (200, 204), r.data)
        self._load(self.url)
        self.page.wait_for("!!document.querySelector('.sb-player[data-player-name=\"Ann\"]')")
        self.page.js("document.querySelector('.sb-player[data-player-name=\"Ann\"]').click()")

    def _spell_tags(self) -> list:
        return self.page.js(
            "[...document.querySelectorAll('#sheet-content .sm-spell-tag')].map(t => t.innerText)")

    def _click_spell(self, name: str) -> dict:
        """Click a spell on the open sheet; return what its modal shows."""
        self.page.js(
            "[...document.querySelectorAll('#sheet-content .sm-spell-tag')]"
            f".find(t => t.dataset.srdName === {json.dumps(name)}).click()")
        self.page.wait_for("document.getElementById('srd-modal').classList.contains('open')"
                           " && !document.getElementById('srd-loading')")
        return self.page.js("""({
            badge: document.getElementById('srd-category-badge').textContent,
            text: document.getElementById('srd-body').innerText,
            lookups: performance.getEntriesByType('resource')
                       .filter(e => e.name.includes('/srd-lookup')).length,
        })""")

    def test_a_spell_pushed_as_an_object_shows_its_level(self) -> None:
        self._show_sheet({"prepared": [
            {"name": "Ember Lash", "level": 2, "desc": "A whip of embers."}]})
        self.assertEqual(self._spell_tags(), ["Ember Lash 2nd"])

    def test_its_description_opens_without_an_srd_lookup(self) -> None:
        self._show_sheet({"prepared": [
            {"name": "Ember Lash", "level": 2, "desc": "A whip of embers.\nIt burns twice."}]})
        shown = self._click_spell("Ember Lash")
        self.assertEqual(shown["text"], "Ember Lash\nLevel 2\nA whip of embers.\nIt burns twice.")
        self.assertEqual(shown["badge"], "spells")
        self.assertEqual(shown["lookups"], 0)

    def test_a_spell_pushed_as_a_name_still_opens_the_srd_entry(self) -> None:
        self._show_sheet({"cantrips": ["Fire Bolt"]})
        shown = self._click_spell("Fire Bolt")
        self.assertEqual(shown["lookups"], 1)
        self.assertEqual(shown["badge"], "spells")
        self.assertTrue(shown["text"].startswith("Fire Bolt"), shown["text"])
        self.assertIn("Cantrip", shown["text"].splitlines()[0])

    def test_an_object_without_a_description_opens_the_srd_entry(self) -> None:
        self._show_sheet({"cantrips": [{"name": "Fire Bolt", "level": 0}]})
        self.assertEqual(self._spell_tags(), ["Fire Bolt"])   # cantrips carry no level mark
        shown = self._click_spell("Fire Bolt")
        self.assertEqual(shown["lookups"], 1)
        self.assertTrue(shown["text"].startswith("Fire Bolt"), shown["text"])

    def test_a_cantrip_description_says_cantrip(self) -> None:
        self._show_sheet({"cantrips": [{"name": "Spark Step", "level": 0, "desc": "Step 5 feet."}]})
        self.assertEqual(self._click_spell("Spark Step")["text"], "Spark Step\nCantrip\nStep 5 feet.")

    def test_a_level_written_as_a_word_reads_the_same_on_the_sheet_and_in_the_modal(self) -> None:
        self._show_sheet({
            "cantrips": [{"name": "Spark Step", "level": "cantrip", "desc": "Step 5 feet."}],
            "prepared": [{"name": "Ember Lash", "level": "2nd", "desc": "A whip of embers."}]})
        self.assertEqual(self._spell_tags(), ["Spark Step", "Ember Lash 2nd"])
        self.assertEqual(self._click_spell("Spark Step")["text"], "Spark Step\nCantrip\nStep 5 feet.")
        self.assertEqual(self._click_spell("Ember Lash")["text"], "Ember Lash\nLevel 2\nA whip of embers.")

    def test_a_spell_object_without_a_name_is_left_off(self) -> None:
        # A mistyped key leaves nothing to show or look up: no blank tag.
        self._show_sheet({"prepared": [{"spell": "Ember Lash", "level": 2, "desc": "A whip."}, "Shield"]})
        self.assertEqual(self._spell_tags(), ["Shield"])

    def test_markup_in_a_pushed_spell_is_shown_as_text(self) -> None:
        # The push is data, not page code: a stray tag must not render or run.
        name = "Ember <i>Lash</i>"
        desc = 'Deals <b>2d6</b> fire & smoke. <img src=x onerror="window.__ran = 1">'
        self._show_sheet({"prepared": [{"name": name, "level": 2, "desc": desc}]})
        shown = self._click_spell(name)
        self.assertEqual(shown["text"], f"{name}\nLevel 2\n{desc}")
        self.assertEqual(self.page.js(
            "document.querySelectorAll('#srd-body b, #srd-body i, #srd-body img').length"), 0)
        self.assertIsNone(self.page.js("window.__ran"))

    def test_a_lookup_still_on_its_way_does_not_replace_a_later_spell(self) -> None:
        # The pushed text shows at once; the reply for a spell clicked just
        # before must not land on top of it.
        self._show_sheet({"cantrips": ["Fire Bolt"],
                          "prepared": [{"name": "Ember Lash", "level": 2, "desc": "A whip of embers."}]})
        self.page.js("""(() => {
            const tag = n => [...document.querySelectorAll('#sheet-content .sm-spell-tag')]
                               .find(t => t.dataset.srdName === n);
            tag('Fire Bolt').click();
            tag('Ember Lash').click();
        })()""")
        self.page.wait_for("performance.getEntriesByType('resource')"
                           ".some(e => e.name.includes('/srd-lookup') && e.responseEnd > 0)")
        self.page.js("new Promise(r => setTimeout(r, 300))")
        self.assertEqual(self.page.js("document.getElementById('srd-body').innerText"),
                         "Ember Lash\nLevel 2\nA whip of embers.")


class SpellPushTest(unittest.TestCase):
    """push_stats.py and /stats carry a spell object through untouched.

    push_stats.py runs in-process; its one network call is handed to the
    app's test client, so nothing is sent to any port.
    """

    SPELLS = {
        "cantrips": ["Fire Bolt", {"name": "Spark Step", "level": 0, "desc": "Step 5 feet."}],
        "prepared": [{"name": "Ember Lash", "level": 2, "desc": "A whip of embers.\nIt burns."},
                     "Shield"],
    }

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        rt_dir = Path(self._tmp.name)
        self.app = load_display_app(rt_dir)
        self.client = self.app.app.test_client()
        with display_runtime(rt_dir):
            spec = importlib.util.spec_from_file_location(
                f"_spell_desc_push_{id(rt_dir)}", DISPLAY / "push_stats.py")
            self.push = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.push)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _deliver(self, req, timeout=None, context=None):
        r = self.client.post(urllib.parse.urlsplit(req.full_url).path, data=req.data,
                             headers=dict(req.header_items()))
        self.assertIn(r.status_code, (200, 204), r.data)

    def _push(self, *argv: str) -> None:
        with mock.patch("urllib.request.urlopen", self._deliver), \
                mock.patch.object(sys, "argv", ["push_stats.py", *argv]):
            self.push.main()

    def _spells_on_display(self):
        resp = self.client.get("/stream", buffered=False)
        try:
            for chunk in resp.response:
                text = chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
                payload = json.loads(text[len("data: "):])
                if "stats" in payload:
                    ann = next(p for p in payload["stats"]["players"] if p["name"] == "Ann")
                    return ann.get("sheet", {}).get("spells")
        finally:
            resp.close()

    def test_spell_objects_reach_the_display_unchanged(self) -> None:
        for flag, argv in (
            ("--json", ["--json", json.dumps(
                {"players": [{"name": "Ann", "sheet": {"spells": self.SPELLS}}]})]),
            ("--sheet", ["--player", "Ann", "--sheet", json.dumps({"spells": self.SPELLS})]),
            ("--spells", ["--player", "Ann", "--spells", json.dumps(self.SPELLS)]),
        ):
            with self.subTest(flag=flag):
                self._push("--replace-players", "--json", json.dumps({"players": [{"name": "Ann"}]}))
                self._push(*argv)
                self.assertEqual(self._spells_on_display(), self.SPELLS)


class SupplementalScanTest(unittest.TestCase):
    """build_supplemental.py reads spell names out of a character file's push JSON.

    A spell object that carries its own desc needs no wikidot fetch, and the
    object's keys and text are not spell names. Run with --dry-run: it lists
    what it would fetch and touches no network.
    """

    def _would_fetch(self, sheet: str) -> list:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ann.md"
            path.write_text(sheet, encoding="utf-8")
            r = subprocess.run(
                [sys.executable, str(REPO / "skills" / "dnd" / "scripts" / "build_supplemental.py"),
                 "--character", str(path), "--dry-run"],
                capture_output=True, encoding="utf-8",
                env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        self.assertEqual(r.returncode, 0, r.stderr)
        return [line.split("] ", 1)[1] for line in r.stdout.splitlines()
                if line.startswith("  [spell] ")]

    def test_it_reads_names_from_spell_objects_and_skips_those_with_a_desc(self) -> None:
        sheet = ("# Ann\n\n## Display push\n\n```json\n" + json.dumps({"spells": {
            "cantrips": ["Thorn Ward"],
            "prepared": [{"name": "Ember Lash", "level": 2, "desc": "A whip of embers [and ash]."},
                         {"name": "Gloam Needle", "level": 1},
                         "Hollow Chime"],
        }}, indent=2) + "\n```\n")
        self.assertEqual(self._would_fetch(sheet), ["Thorn Ward", "Gloam Needle", "Hollow Chime"])

    def test_a_list_that_is_not_strict_json_is_still_read(self) -> None:
        sheet = '# Ann\n\n"prepared": ["Gloam Needle", "Hollow Chime",]\n'
        self.assertEqual(self._would_fetch(sheet), ["Gloam Needle", "Hollow Chime"])


def _doc(name: str) -> str:
    return (REPO / "skills" / "dnd" / name).read_text(encoding="utf-8")


class SpellPushDocsTest(unittest.TestCase):
    """The DM builds the sheet push from these docs, so they name the format."""

    def test_the_stats_script_docs_describe_a_spell_object(self) -> None:
        scripts = _doc("SKILL-scripts.md")
        section = scripts[scripts.index("## Stats Display Script"):]
        section = section[: section.index("\n## ")]
        self.assertIn('a name ("Fire Bolt") or an object {"name", "level", "desc"}', section)

    def test_the_load_push_names_the_spell_keys_the_sheet_shows(self) -> None:
        commands = _doc("SKILL-commands.md")
        step = commands[commands.index("6. Push full party stats to display sidebar."):]
        step = step[: step.index("\n7. ")]
        self.assertIn('"spells": {"cantrips":["..."],"prepared":["..."]}', step)
        self.assertNotIn("level1", step)     # the sheet never showed that key
        self.assertIn('{"name":"...","level":2,"desc":"..."}', step)


if __name__ == "__main__":
    unittest.main()
