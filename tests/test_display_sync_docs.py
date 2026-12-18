"""The display stays in step with the sheets: the DM's rules.

WHY
===
The cards drifted at every point of play: coin, HP, XP, spell slots. The
cause is two copies of each number, the sheet and the display, written by
separate delta calls that nothing reconciles. Either copy can be the stale
one: after a compaction it is often the sheet, so a push from the sheet would
put a wounded caster back at full HP. The rules:

  * the sheet is the record and the display a view of it, written in that
    order, in the same turn, under the card's exact name;
  * at every micro-save, rest, level-up and compaction the DM runs
    `scripts/sync_display.py --from-sheet`, which fills in what a card lacks
    and lists each difference without pushing it; the DM settles each from
    what happened in play: `--take` the sheet's value, or fix the sheet;
  * nothing else pushes the sheet's numbers over a live card: a rest or
    level-up settles the differences first, works from the settled sheet,
    and then takes only the differences the sync lists; a level-up pushes
    only what the level changes; the load reads temp HP from the sheet
    rather than zeroing it;
  * `/dm:dnd end` checks each card against its sheet, and settles a card
    shown under another name before replacing it.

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
        start = skill.index("**The sheet is the record; the display is a view of it.**")
        cls.sync = _flat(skill[start: skill.index("\n\n", start)])
        cls.skill = _flat(skill)

    def test_the_sheet_is_written_first_then_the_display_in_the_same_turn(self):
        self.assertIn("to the sheet first, then push it, in the same turn", self.sync)

    def test_cards_use_exact_names(self):
        self.assertIn("under the card's exact name", self.sync)

    def test_the_sync_runs_at_each_micro_save_rest_level_up_and_compaction(self):
        self.assertIn(SYNC, self.sync)
        for moment in ("micro-save", "rest", "level-up", "context compaction"):
            self.assertIn(moment, self.sync)

    def test_each_difference_is_settled_from_play_not_pushed_from_the_sheet(self):
        # After a compaction the sheet is the copy most likely to be stale.
        self.assertIn("lists each value where card and sheet differ, pushing none.", self.sync)
        self.assertIn("Settle each from what happened in play", self.sync)
        self.assertIn('`--take "<Name>:<field>"` pushes the sheet\'s value', self.sync)
        self.assertIn("where the card was right, fix the sheet", self.sync)

    def test_the_rule_does_not_repeat_the_clock_and_quest_rules(self):
        # They have their own homes: Keep the clock honest, and the rule that
        # a job given or finished is written down the turn it happens.
        for repeat in ("--world-time", "--quests", "calendar.py"):
            self.assertNotIn(repeat, self.sync)

    def test_the_micro_save_checks_every_card(self):
        micro = self.skill[self.skill.index("**Continuity micro-save (autosave).**"):]
        micro = micro[:micro.index(" - **", 1)]
        self.assertIn("check the cards with `sync_display.py`", micro)


class DisplaySyncCommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.commands = _read("SKILL-commands.md")

    def test_the_end_of_a_session_settles_each_card_against_its_sheet(self):
        end = _flat(_section(self.commands, "## `/dm:dnd end`"))
        self.assertIn("check each card against its sheet", end)
        self.assertIn(SYNC, end)
        self.assertIn("fix the sheet where the card was right", end)
        # Before the display is stopped, or there is nothing to check.
        self.assertLess(end.index(SYNC), end.index("Stop the display"))

    def test_a_card_under_another_name_is_settled_before_it_is_replaced(self):
        end = _flat(_section(self.commands, "## `/dm:dnd end`"))
        step = end[end.index("e4."):end.index(" f. ")]
        self.assertIn("settle them against that sheet first", step)
        self.assertLess(step.index("settle them against that sheet first"),
                        step.index("--remove-player"))

    def _steps(self):
        rest = _flat(_section(self.commands, "## `/dm:dnd rest <short|long>`"))
        level_up = _flat(_section(self.commands, "## `/dm:dnd level up [name]`"))
        long_at = rest.index("**Long (8 hours):**")
        return {"short rest": (rest[:long_at], "character.py hitdie"),
                "long rest": (rest[long_at:], "character.py rest long"),
                "level-up": (level_up, "character.py levelup")}

    def test_rests_and_level_ups_settle_the_cards_before_working_from_the_sheet(self):
        # After a compaction the sheet can be the stale copy: a rest or level
        # worked out from it would put a wounded card back at full HP.
        for step, (text, works_it_out) in self._steps().items():
            with self.subTest(step):
                self.assertIn("settle each difference it lists", text)
                self.assertLess(text.index("settle each difference it lists"),
                                text.index(works_it_out))

    def test_rests_and_level_ups_take_only_the_differences_listed(self):
        # A field already in step isn't a difference: naming it stops the
        # whole run, so the step names none of its own.
        for step, (text, works_it_out) in self._steps().items():
            with self.subTest(step):
                after = text[text.index(works_it_out):]
                self.assertIn("take each difference it lists", after)
                self.assertNotRegex(after, r'--take "<Name>:(hp|level|hit-dice)"')

    def test_a_level_up_pushes_only_what_the_sync_does_not_carry(self):
        # The load's push carries "temp": 0, "conditions": [] and
        # "inspiration": 0: sent again at a level-up it would wipe live ones.
        level_up = _flat(_section(self.commands, "## `/dm:dnd level up [name]`"))
        self.assertNotIn("full stats as at load", level_up)
        self.assertIn("`class`, `ability_scores`, `ac` and `sheet` (features, spells)", level_up)
        self.assertIn("never `hp`, `conditions` or `inspiration`", level_up)
        when = _flat(_read("SKILL-scripts.md"))
        when = when[when.index("**When to push stats:**"):]
        self.assertNotIn("full stats as at load", when)

    def test_the_load_reads_temp_hp_from_the_sheet(self):
        load = _section(self.commands, "## `/dm:dnd load")
        self.assertIn('"hp": {"current": N, "max": N, "temp": N}', load)
        self.assertNotIn('"temp": 0', load)

    def test_the_load_push_carries_coin_and_resources(self):
        load = _section(self.commands, "## `/dm:dnd load")
        self.assertIn('"coin":', load)
        self.assertIn('"resources": [{"name":', load)


class DisplaySyncScriptDocTests(unittest.TestCase):
    def test_the_script_is_documented_with_when_to_run_it(self):
        scripts = _flat(_read("SKILL-scripts.md"))
        self.assertIn("## Display Sync Script — `scripts/sync_display.py`", _read("SKILL-scripts.md"))
        self.assertIn('--take "Mira:hp"', scripts)
        self.assertNotIn("--dry-run", scripts)
        # The cards come from the display it pushes to, not from a file
        # that can be another display's.
        self.assertIn("asks that display for its cards (`GET /stats`)", scripts)
        self.assertNotIn("reads the cards from the `stats.json`", scripts)
        when = scripts[scripts.index("**When to push stats:**"):]
        self.assertIn(SYNC, when)

    def test_the_readmes_describe_the_check_not_a_rebuild(self):
        for name in ("README.md", "skills/dnd/display/README.md"):
            with self.subTest(name):
                text = _flat((ROOT / name).read_text(encoding="utf-8"))
                sync = text[text.index("sync_display.py"):][:600]
                self.assertTrue("--take" in sync)
                self.assertFalse("--dry-run" in sync or "rebuilds every card" in sync)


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
