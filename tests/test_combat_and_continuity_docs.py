"""Fights end, the fallen stay down, and the record keeps up with play.

WHY
===
Each rule below covers a way a campaign drifts while every script works:

  * a fight nobody closed stays in `## Active Combat`, so round effects keep
    ticking and a stale turn order follows the party into later scenes;
  * a creature dropped to 0 HP comes back for the next fight at full health;
  * a character at 0 HP gets an action resolved for them;
  * a fresh enemy group arrives on the first beat after every fight;
  * a blow lands in the prose with no damage roll, so the sheet never moves;
  * a job an NPC hands out mid-session never reaches the quest list, and a
    finished one stays active until `/dm:dnd save`;
  * an NPC's face is described differently the second time;
  * a new character has no thread into the world the story can pull on.

These are prose the model follows, so the guard is on the prose, and on the
template sections the prose writes to: an instruction to write to a section
the template never creates is one the model has to improvise.
"""
from __future__ import annotations

import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SKILL = ROOT / "skills" / "dnd"


def _read(name: str) -> str:
    return (SKILL / name).read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    nxt = text.find("\n## ", start + len(heading))
    return text[start: nxt if nxt != -1 else len(text)]


class CombatRuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.skill = _read("SKILL.md")
        cls.combat = _section(_read("SKILL-commands.md"), "## `/dm:dnd combat start`")

    def test_a_quiet_fight_is_closed(self):
        self.assertIn("A fight ends when it is over", self.skill)
        self.assertIn("two rounds or three turns pass with no attack", self.combat)
        self.assertIn("or the fight went quiet", self.combat)

    def test_the_fallen_are_recorded_and_left_out(self):
        self.assertIn("The fallen stay down", self.skill)
        self.assertIn("`Fallen:` line", self.combat)
        self.assertIn("leave it out of any later `combat.py init`", self.combat)

    def test_zero_hp_does_not_act(self):
        self.assertIn("A character at 0 HP does not act", self.skill)

    def test_the_aftermath_gets_room(self):
        self.assertIn("Give the aftermath room", self.skill)

    def test_a_narrated_hit_is_a_rolled_hit(self):
        seq = self.skill[self.skill.index("**Per-turn combat sequence"):]
        self.assertIn("A hit you narrate is a hit you rolled", seq)

    def test_a_readied_reaction_is_kept_and_applied_before_the_hit(self):
        # Enemy turns are resolved inside the DM's reply, so a player who said
        # "if the wolf would hit me I cast Shield" took the bite anyway.
        seq = self.skill[self.skill.index("**Per-turn combat sequence"):]
        rule = seq[seq.index("**A reaction comes before the hit it changes.**"):]
        self.assertIn("`Readied:` line under `## Active Combat`", rule)
        self.assertIn("keep it for the whole fight", rule)
        self.assertIn("Before you narrate an enemy hit or spell that a readied reaction would change, apply it", rule)
        self.assertIn("One reaction per character per round", rule)
        self.assertIn("With `roll_mode: players`", rule)
        self.assertIn("`Readied:` line", self.combat)

    def test_each_reaction_has_its_numbers(self):
        table = self.skill[self.skill.index("| Reaction | Trigger | Effect |"):]
        for name, number in (("Shield", "AC +5"), ("Counterspell", "DC 10 + the spell's level"),
                             ("Hellish Rebuke", "2d10 fire"), ("Uncanny Dodge", "halved"),
                             ("Deflect Attacks", "1d10 + DEX modifier + Monk level"),
                             ("Feather Fall", "no falling damage"), ("Slow Fall", "5 × Monk level")):
            self.assertIn(name, table)
            self.assertIn(number, table)
        # Both rulesets where they differ.
        self.assertIn("2014: a spell of the slot's level or lower fails", table)
        self.assertIn("2024: the caster makes a CON save", table)


class ContinuityRuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.skill = _read("SKILL.md")
        cls.commands = _read("SKILL-commands.md")
        cls.state = _read("templates/state.md")
        cls.sheet = _read("templates/character-sheet.md")

    def test_quests_are_written_the_turn_they_change(self):
        self.assertIn("A job given or finished is written down the turn it happens", self.skill)
        self.assertIn("## Active Quests", self.state)

    def test_the_micro_save_carries_hp_and_quests(self):
        autosave = self.skill[self.skill.index("**Continuity micro-save"):]
        autosave = autosave[: autosave.index("\n\n")]
        self.assertIn("current HP to their character sheet", autosave)
        self.assertIn("`## Active Quests`", autosave)

    def test_npc_looks_are_read_before_they_are_described(self):
        self.assertIn("or describing how they look", self.skill)

    def test_a_new_character_is_tied_into_the_story(self):
        new = _section(self.commands, "## `/dm:dnd character new")
        self.assertIn("tie the character into the story", new)
        self.assertIn("Active hooks", self.sheet)
        self.assertIn("## Open Threads & Rumours", self.state)

    def test_level_up_does_not_heal(self):
        lvl = _section(self.commands, "## `/dm:dnd level up")
        self.assertIn("a character at 0 HP stays at 0", lvl)
        self.assertIn("--hp <current> --max-hp <max>", lvl)


if __name__ == "__main__":
    unittest.main()
