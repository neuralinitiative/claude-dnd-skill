"""The display stays in step with the sheets: the DM's rules.

WHY
===
The cards drifted at every point of play: the clock, coin, HP, XP, spell
slots, quests, companion cards. Fight turns pushed most changes, the end of a
session some, and ordinary beats almost none. The cause is two copies of each
number, the sheet and the display, written by separate delta calls that
nothing reconciles. The rules:

  * the sheet is the record and the display a view of it, written in that
    order, in the same turn;
  * the clock, quests and companion cards are pushed the turn they change;
  * every card is pushed whole from its sheet at every micro-save, rest,
    level-up and compaction (`scripts/sync_display.py --from-sheet`), never
    by deltas alone;
  * cards use exact names, and a card that should go is removed with
    `push_stats.py --remove-player`;
  * `/dm:dnd end` checks each card against its sheet.

The guard is on that prose, and on the sheet template the script reads: a
rule that points at a line or table the template never creates is one the
model has to improvise.
"""
from __future__ import annotations

import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SKILL = ROOT / "skills" / "dnd"
SYNC = "sync_display.py --campaign <name> --from-sheet"


def _read(name: str) -> str:
    return (SKILL / name).read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    nxt = text.find("\n## ", start + len(heading))
    return text[start: nxt if nxt != -1 else len(text)]


def _flat(text: str) -> str:
    """The prose with line wrapping undone."""
    return " ".join(text.split())


class DisplaySyncRuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        skill = _read("SKILL.md")
        start = skill.index("**Display sync (when `_display_running = true`):**")
        cls.sync = _flat(skill[start: skill.index("\n## ", start)])
        cls.skill = _flat(skill)

    def test_the_sheet_is_written_first_then_the_display_in_the_same_turn(self):
        self.assertIn("The sheet is the record; the display is a view of it.", self.sync)
        self.assertIn("write it to the sheet first, then push it, in the same turn", self.sync)

    def test_the_clock_quests_and_companion_cards_are_pushed_the_turn_they_change(self):
        self.assertIn("Push the turn it changes", self.sync)
        for what in ("`--world-time`", "`--quests`", "A companion's card"):
            self.assertIn(what, self.sync)

    def test_cards_are_reconciled_whole_from_the_sheet_never_by_deltas_alone(self):
        self.assertIn("Reconcile from the sheet, never by deltas alone.", self.sync)
        self.assertIn(SYNC, self.sync)
        for moment in ("continuity micro-save", "rest", "level-up", "context compaction"):
            self.assertIn(moment, self.sync)

    def test_the_micro_save_pushes_every_card_from_its_sheet(self):
        micro = self.skill[self.skill.index("**Continuity micro-save (autosave).**"):]
        micro = micro[:micro.index(" - **", 1)]
        self.assertIn("sync_display.py", micro)

    def test_cards_use_exact_names_and_leave_with_remove_player(self):
        self.assertIn("Cards merge by exact name", self.sync)
        self.assertIn('`push_stats.py --remove-player "<Name>"`', self.sync)


class DisplaySyncCommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.commands = _read("SKILL-commands.md")

    def test_the_end_of_a_session_checks_each_card_against_its_sheet(self):
        end = _flat(_section(self.commands, "## `/dm:dnd end`"))
        self.assertIn("check each card against its sheet", end)
        self.assertIn(SYNC, end)
        # Before the display is stopped, or there is nothing to check.
        self.assertLess(end.index(SYNC), end.index("Stop the display"))

    def test_rests_and_level_ups_push_the_whole_card(self):
        for heading in ("## `/dm:dnd rest <short|long>`", "## `/dm:dnd level up [name]`"):
            with self.subTest(heading):
                self.assertIn(SYNC, _flat(_section(self.commands, heading)))

    def test_a_level_up_also_pushes_what_the_sync_does_not_carry(self):
        # The sync carries the numbers; a new level also changes ability
        # scores, AC, features and spells, which only the full push carries.
        level_up = _flat(_section(self.commands, "## `/dm:dnd level up [name]`"))
        self.assertIn("push_stats.py --json", level_up)
        self.assertIn("ability scores, AC, features and spells", level_up)
        when = _flat(_read("SKILL-scripts.md"))
        when = when[when.index("**When to push stats:**"):]
        self.assertIn("Level up → push the full stats as at load", when)

    def test_the_load_push_carries_coin_and_resources(self):
        load = _section(self.commands, "## `/dm:dnd load")
        self.assertIn('"coin":', load)
        self.assertIn('"resources": [{"name":', load)


class DisplaySyncScriptDocTests(unittest.TestCase):
    def test_the_script_is_documented_with_when_to_run_it(self):
        scripts = _flat(_read("SKILL-scripts.md"))
        self.assertIn("## Display Sync Script — `scripts/sync_display.py`", _read("SKILL-scripts.md"))
        self.assertIn("--dry-run", scripts)
        when = scripts[scripts.index("**When to push stats:**"):]
        self.assertIn(SYNC, when)
        self.assertIn("--quests", when)


class SheetTemplateTests(unittest.TestCase):
    """The sheet holds every number a card shows, in the shape the script reads."""

    @classmethod
    def setUpClass(cls):
        cls.template = _read("templates/character-sheet.md")
        sys.path.insert(0, str(SKILL / "scripts"))
        import session_recap
        cls.parse = staticmethod(session_recap.parse_character_sheet)

    def test_the_template_has_a_coin_line(self):
        self.assertRegex(self.template, r"(?m)^\*\*Coin:\*\* ")
        self.assertNotIn("**Currency:**", self.template)

    def test_the_template_has_a_resources_table(self):
        section = _section(self.template, "## Resources")
        self.assertRegex(section, r"(?m)^\| Name \| Used \| Max \|$")

    def test_a_filled_in_template_reads_back(self):
        filled = (self.template.replace("**Coin:** 0gp 0sp 0cp", "**Coin:** 12gp 0sp 0cp")
                  .replace("|-----|\n| | | |\n", "|-----|\n| Channel Divinity | 1 | 2 |\n"))
        snap = self.parse(filled)
        self.assertEqual(snap["coin"], "12gp 0sp 0cp")
        self.assertEqual(snap["resources"], [{"name": "Channel Divinity", "used": 1, "max": 2}])


if __name__ == "__main__":
    unittest.main()
