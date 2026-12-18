"""The phone's Sheet tab finds slug-named character files.

WHY
===
The phone asks `/character/<name>` for the sheet of the character it plays,
by the name on the party card ("Ann Lee"). The route only looked for
`characters/Ann Lee.md`, but sheets are usually saved under a slug, and
`npc_rename.py --type pc` itself moves a PC's file to `characters/<slug>.md`.
So the Sheet tab answered "No sheet found" for a sheet that was right there.

The sheet modal also appended " ft" to every speed, so a speed pushed with its
own unit ("10.5 m", "30 ft, fly 60 ft") read "10.5 m ft". Only a bare number
means feet.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from urllib.parse import quote

ROOT = pathlib.Path(__file__).resolve().parent.parent
DISPLAY = ROOT / "skills" / "dnd" / "display"
SCRIPTS = ROOT / "skills" / "dnd" / "scripts"
HTML = DISPLAY / "templates" / "index.html"
NODE = shutil.which("node")


def _load_app(tmp: str):
    """Import the display app with its runtime state in `tmp`."""
    saved_env = {k: os.environ.get(k) for k in ("DND_RUNTIME_DIR", "DND_CAMPAIGN_ROOT")}
    saved_rt = sys.modules.pop("runtime_paths", None)
    os.environ["DND_CAMPAIGN_ROOT"] = tmp
    os.environ["DND_RUNTIME_DIR"] = os.path.join(tmp, ".runtime")
    sys.path.insert(0, str(DISPLAY))
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location("dndapp_sheet", DISPLAY / "dnd-display-app.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m
    except Exception as exc:                          # flask/deps absent
        raise unittest.SkipTest(f"display app not importable: {exc}")
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        # Never leave this temp-dir runtime_paths behind for the next import.
        sys.modules.pop("runtime_paths", None)
        if saved_rt is not None:
            sys.modules["runtime_paths"] = saved_rt


class SheetLookupTests(unittest.TestCase):
    CAMPAIGN = "demo"

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        try:
            cls.m = _load_app(cls.tmp)
        except unittest.SkipTest:
            shutil.rmtree(cls.tmp, ignore_errors=True)
            raise
        cls.client = cls.m.app.test_client()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        # A fresh data root per test; HOME too, because the route's global
        # roster fallback lives under ~/.claude/dnd/characters.
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        env = mock.patch.dict(os.environ, {
            "DND_CAMPAIGN_ROOT": str(self.root),
            "HOME": str(self.root / "home"),
            "USERPROFILE": str(self.root / "home"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.chars = self.root / "campaigns" / self.CAMPAIGN / "characters"
        self.chars.mkdir(parents=True)
        pathlib.Path(self.m.CAMP_FILE).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(self.m.CAMP_FILE).write_text(self.CAMPAIGN, encoding="utf-8")

    def _sheet(self, name: str):
        return self.client.get("/character/" + quote(name))

    def test_a_sheet_saved_under_its_slug_is_found(self):
        (self.chars / "ann-lee.md").write_text("# Ann Lee\nRanger 3\n", encoding="utf-8")
        r = self._sheet("Ann Lee")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIn("Ranger 3", r.get_data(as_text=True))

    def test_a_pc_renamed_by_npc_rename_keeps_its_sheet(self):
        camp = self.chars.parent
        (camp / "state.md").write_text("# State\nParty: Mira Vale\n", encoding="utf-8")
        (self.chars / "mira_vale.md").write_text("# Mira Vale\nRanger 3\n", encoding="utf-8")
        out = subprocess.run(
            [sys.executable, str(SCRIPTS / "npc_rename.py"), "--campaign", self.CAMPAIGN,
             "--old", "Mira Vale", "--new", "Ann Lee", "--type", "pc", "--yes"],
            capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        r = self._sheet("Ann Lee")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIn("Ranger 3", r.get_data(as_text=True))

    def test_a_pc_renamed_to_a_name_with_an_accent_keeps_its_sheet(self):
        try:
            os.fsencode("Zoë Hart")
        except UnicodeEncodeError:
            # An ASCII locale cannot put the name on a command line at all, so
            # the rename never starts. The UTF-8 and Windows jobs cover it.
            self.skipTest("this locale cannot pass a non-ASCII argument to a subprocess")
        camp = self.chars.parent
        (camp / "state.md").write_text("# State\nParty: Mira Vale\n", encoding="utf-8")
        (self.chars / "mira_vale.md").write_text("# Mira Vale\nRanger 3\n", encoding="utf-8")
        out = subprocess.run(
            [sys.executable, str(SCRIPTS / "npc_rename.py"), "--campaign", self.CAMPAIGN,
             "--old", "Mira Vale", "--new", "Zoë Hart", "--type", "pc", "--yes"],
            capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        r = self._sheet("Zoë Hart")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIn("Ranger 3", r.get_data(as_text=True))

    def test_a_name_cannot_reach_a_file_outside_characters(self):
        (self.chars.parent / "state.md").write_text("# State\nSECRET\n", encoding="utf-8")
        for name in ("..\\state", "..\\..\\demo\\state", ". . state"):
            with self.subTest(name=name):
                self.assertNotIn("SECRET", self._sheet(name).get_data(as_text=True))

    def test_the_campaign_sheet_wins_over_a_roster_copy(self):
        (self.chars / "ann-lee.md").write_text("# Ann Lee\nRanger 3\n", encoding="utf-8")
        roster = self.root / "home" / ".claude" / "dnd" / "characters"
        roster.mkdir(parents=True)
        (roster / "Ann Lee.md").write_text("# Ann Lee\nRanger 1\n", encoding="utf-8")
        r = self._sheet("Ann Lee")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIn("Ranger 3", r.get_data(as_text=True))


#: _fillSheet() builds the structured sheet for the sheet modal and the
#: phone's Sheet tab; it is run as written, with the page's own _escHtml(),
#: on a DOM shim that only records what the function builds.
_FILL_SHEET = re.compile(r"(function _fillSheet\(p, content[^)]*\) \{.*?\n\})\n", re.S)
_ESC_HTML = re.compile(r"(function _escHtml\(s\) \{.*?\n\})\n", re.S)
_DOM_SHIM = """
function _el(tag) {
  return { tag, className: '', textContent: '', innerHTML: '', id: '', src: '',
           alt: '', style: {}, dataset: {}, children: [], scrollTop: 0,
           classList: { add() {}, remove() {} },
           appendChild(c) { this.children.push(c); return c; }, remove() {} };
}
const _byId = {};
const document = {
  createElement: _el,
  getElementById(id) { return _byId[id] || (_byId[id] = _el('div')); },
};
function _classIconSrc() { return null; }
function _smDivider() { return _el('hr'); }
let _openSheetName = null;
"""


def _shown_speed(speed) -> str:
    """The Speed cell of the sheet modal for a player pushed with `speed`."""
    page = HTML.read_text(encoding="utf-8")
    m, esc = _FILL_SHEET.search(page), _ESC_HTML.search(page)
    if not (m and esc):
        raise AssertionError("_fillSheet() or _escHtml() not found in the template")
    script = _DOM_SHIM + "const _playerData = " + json.dumps(
        {"Ann": {"name": "Ann", "speed": speed}}) + ";\n" + esc.group(1) + "\n" + m.group(1) + """
_fillSheet(_playerData.Ann, document.getElementById('sheet-content'));
const strip = _byId['sheet-content'].children.find(c => c.className === 'sm-combat-strip');
const cell = strip.children.find(c => c.innerHTML.includes('>Speed<'));
console.log(JSON.stringify(cell.innerHTML.match(/sm-stat-val">([^<]*)</)[1]));
"""
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
        f.write(script)
        path = f.name
    try:
        out = subprocess.run([NODE, path], capture_output=True, text=True,
                             encoding="utf-8", timeout=60)
    finally:
        pathlib.Path(path).unlink()
    if out.returncode != 0:
        raise AssertionError(out.stderr[:2000])
    return json.loads(out.stdout.strip().splitlines()[-1])


@unittest.skipUnless(NODE, "node not available")
class SheetSpeedTests(unittest.TestCase):
    def test_a_speed_with_its_own_unit_is_shown_as_written(self):
        for speed in ("10.5 m", "fly 18 m", "30 ft, fly 60 ft"):
            with self.subTest(speed=speed):
                self.assertEqual(_shown_speed(speed), speed)

    def test_a_number_means_feet(self):
        self.assertEqual(_shown_speed(30), "30 ft")

    def test_a_bare_number_means_feet_even_as_text(self):
        for speed in ("30", " 30 "):
            with self.subTest(speed=speed):
                self.assertEqual(_shown_speed(speed), "30 ft")

    def test_an_empty_speed_shows_the_placeholder(self):
        self.assertEqual(_shown_speed(""), "—")



def _doc(name: str) -> str:
    return (ROOT / "skills" / "dnd" / name).read_text(encoding="utf-8")


class SheetDocsTests(unittest.TestCase):
    """The phone shows the sheet file as written, so the DM is told so."""

    def test_new_sheets_keep_secrets_out_of_the_file(self):
        create = _doc("SKILL-commands.md")
        step = create[create.index("Write to `characters/<name>.md` using"):]
        step = step[: step.index("\n8. ")]
        self.assertIn("the player sees this file on the display's Sheet tab", step)
        self.assertIn("`state.md → ## DM Notes`", step)
        self.assertIn("## DM Notes", _doc("templates/state.md"))

    def test_the_push_docs_say_how_a_speed_is_shown(self):
        rule = 'a number means feet (30 → "30 ft"); a string with its own unit is shown as written'
        scripts = _doc("SKILL-scripts.md")
        self.assertIn(rule, scripts[scripts.index("## Stats Display Script"):])
        commands = _doc("SKILL-commands.md")
        load_push = commands[commands.index("6. Push full party stats to display sidebar."):]
        self.assertIn(rule, load_push[: load_push.index("\n7. ")])


if __name__ == "__main__":
    unittest.main()
