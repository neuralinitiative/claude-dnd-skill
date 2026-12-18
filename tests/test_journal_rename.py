"""A rename reaches every journal file, and says the players will see it.

WHY
===
`npc_rename.py` renamed inside the players' notes (`journal/*-notes.md`) but
not in `journal/events.md` or `journal/prices.md`, so after a rename the
events and prices on every screen kept the old name, and a name that appeared
only there was "not found". Every journal file is player-visible, so the plan
and the prompt list those files apart, with a warning.

Driven through the script's command line, the way the skill calls it.
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "skills" / "dnd" / "scripts"
SKILL = ROOT / "skills" / "dnd"


class _Campaign(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.td.name)
        self.camp = self.root / "campaigns" / "demo"
        self.write("state.md", "# Campaign: demo\n**Session count:** 3\n\n- Aldric Voss owns the mill.\n")

    def tearDown(self):
        self.td.cleanup()

    def write(self, rel: str, text: str) -> pathlib.Path:
        path = self.camp / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def rename(self, *args: str, stdin: str = "") -> subprocess.CompletedProcess:
        env = dict(os.environ, DND_CAMPAIGN_ROOT=str(self.root))
        return subprocess.run([sys.executable, str(SCRIPTS / "npc_rename.py"), "--campaign", "demo",
                               "--old", "Aldric Voss", "--new", "Corin Hale", *args],
                              capture_output=True, encoding="utf-8", env=env, input=stdin)

    def _events_and_prices(self):
        events = self.write("journal/events.md", "# Events\n\n- Aldric Voss paid the party 20 gp.\n")
        prices = self.write("journal/prices.md", "# Prices\n\n## Mill — Aldric Voss\n")
        return events, prices


class RenameReachesTheJournalTests(_Campaign):
    def test_a_rename_rewrites_events_and_prices(self):
        events, prices = self._events_and_prices()
        r = self.rename("--yes")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Corin Hale paid the party", events.read_text(encoding="utf-8"))
        self.assertIn("## Mill — Corin Hale", prices.read_text(encoding="utf-8"))

    def test_a_name_only_in_the_journal_is_found(self):
        self.write("state.md", "# Campaign: demo\n**Session count:** 3\n")
        events, _ = self._events_and_prices()
        r = self.rename("--yes")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("Aldric Voss", events.read_text(encoding="utf-8"))

    def test_the_plan_lists_what_the_players_read_apart(self):
        self._events_and_prices()
        r = self.rename("--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        main, _, seen = r.stdout.partition("players read these")
        self.assertIn("state.md: 1 matches", main)
        self.assertNotIn("events.md", main)
        self.assertNotIn("prices.md", main)
        self.assertIn("journal/events.md: 1 matches", seen)
        self.assertIn("journal/prices.md: 1 matches", seen)
        self.assertIn("WARNING: the players will see the new name in journal/events.md, journal/prices.md", seen)
        self.assertIn("Aldric Voss paid", (self.camp / "journal" / "events.md").read_text(encoding="utf-8"))

    def test_every_journal_file_is_seen_whatever_its_case(self):
        # Every journal/*.md is player-visible, the players' notes included,
        # and a disk that ignores case serves Events.MD as events.md.
        events = self.write("journal/Events.MD", "# Events\n\n- Aldric Voss paid the party 20 gp.\n")
        self.write("journal/ann-lee-notes.md", "Aldric Voss owes us 5 gp.\n")
        r = self.rename("--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        main, _, seen = r.stdout.partition("players read these")
        self.assertNotIn("Events.MD", main)
        self.assertNotIn("ann-lee-notes.md", main)
        warning = next(line for line in seen.splitlines() if "WARNING" in line)
        for name in ("journal/Events.MD", "journal/ann-lee-notes.md"):
            self.assertIn(f"{name}: 1 matches", seen)
            self.assertIn(name, warning)
        r = self.rename("--yes")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Corin Hale paid the party", events.read_text(encoding="utf-8"))

    def test_the_prompt_names_what_the_players_read(self):
        self._events_and_prices()
        r = self.rename(stdin="n\n")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("Apply rename (with backup)? The players will see it in journal/events.md, "
                      "journal/prices.md. [y/n]", r.stdout)
        self.assertIn("cancelled.", r.stdout)
        self.assertIn("Aldric Voss paid", (self.camp / "journal" / "events.md").read_text(encoding="utf-8"))

    def test_a_rename_the_players_dont_read_has_no_warning(self):
        self.write("journal/events.md", "# Events\n\n- Paid the miller 20 gp.\n")
        r = self.rename(stdin="n\n")
        self.assertNotIn("players", r.stdout)
        self.assertIn("Apply rename (with backup)? [y/n]", r.stdout)


class RenameDocsTests(unittest.TestCase):
    def test_the_rename_command_names_the_journal_and_the_warning(self):
        text = (SKILL / "SKILL-commands.md").read_text(encoding="utf-8")
        start = text.index("## `/dm:dnd npc rename")
        rename = text[start:text.find("\n## ", start + 1)]
        self.assertIn("`journal/*.md` (the events, the prices and the players' notes)", rename.split("\n\n")[0])
        self.assertIn("Every `journal/*.md` is player-visible, so the plan and the prompt list those files "
                      "apart, with a warning that the players will see the change", rename)
        self.assertIn("A reveal (a new name the party learns) is a new event, not a rename", rename)


if __name__ == "__main__":
    unittest.main()
