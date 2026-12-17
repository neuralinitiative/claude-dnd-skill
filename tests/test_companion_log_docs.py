"""A companion's words survive a session that breaks off.

WHY
===
A companion subagent keeps its memory of the session inside its own
conversation. Its sheet is only updated at `/dm:dnd save` or `/dm:dnd end`
(REMEMBER lines into `## Journal`), so when a session breaks off (a crash, a
lost terminal, a context limit), everything the companion said and lived
since the last save is gone, and the next spawn starts from an older sheet.

The fix is prose the DM and the agent follow:

  * the agent ends every reply with a `LOG:` line, in its own voice;
  * the DM holds that line and writes it to the companion's own log file,
    `companions/<Slug>-log.md`, at the checkpoints the skill already has
    (the continuity micro-save and the autosave hook that prompts it,
    `/dm:dnd save`, `/dm:dnd end`), so a turn pays no extra file write;
  * the log, and any line still held, go back to the agent at the next spawn;
  * the end-of-session journal is distilled from the log as well.

The guard is on that prose, and on the files and sections it writes to.
"""
from __future__ import annotations

import importlib.util
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SKILL = ROOT / "skills" / "dnd"
AGENT = ROOT / "agents" / "companion.md"


def _read(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    nxt = text.find("\n## ", start + len(heading))
    return text[start: nxt if nxt != -1 else len(text)]


def _flat(text: str) -> str:
    """The prose with line wrapping undone, so a phrase can be checked
    wherever the paragraph happens to break."""
    return " ".join(text.split())


class CompanionAgentLogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agent = _read(AGENT)

    def test_every_reply_carries_a_log_line(self):
        fmt = _section(self.agent, "## Reply format")
        block = re.search(r"```\n(.*?)```", fmt, re.S).group(1)
        self.assertRegex(block, r"(?m)^LOG: ")

    def test_the_log_is_one_of_the_things_the_agent_knows(self):
        known = _flat(_section(self.agent, "## What you know"))
        self.assertIn("your own **log**", known)

    def test_the_pasted_log_is_the_agents_own_memory(self):
        cont = _flat(_section(self.agent, "## Continuity"))
        self.assertIn("ends with a `LOG:` line", cont)
        self.assertIn("Treat those lines as your own memory", cont)



class CompanionLogFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.procedure = _read(SKILL / "SKILL-companions.md")
        cls.agent_text = _flat(_read(AGENT))

    def test_the_dm_holds_each_log_line_until_a_checkpoint(self):
        # A file write per companion on every turn, before the narration,
        # slows every turn for the sake of the session that breaks off. The
        # line waits in the DM's context for a checkpoint the skill already
        # has; a broken-off session loses at most the turns since the last one.
        using = _flat(_section(self.procedure, "## Using the reply"))
        self.assertIn("**LOG**", using)
        self.assertIn("**hold it, don't write it this turn**", using)
        self.assertIn("write every held line at the next checkpoint", using)
        self.assertIn("`companions/<Slug>-log.md`", using)
        self.assertNotIn("the same turn", using)
        self.assertNotIn("the same turn", self.agent_text)

    def test_a_written_line_is_no_longer_held(self):
        # Otherwise the next checkpoint writes it again, and a fresh spawn
        # gets it twice: from the file and as a held line.
        using = _flat(_section(self.procedure, "## Using the reply"))
        self.assertIn("Once written, a line is no longer held", using)

    def test_load_reads_the_sheets_not_the_logs(self):
        # The logs are kept for good; reading them at every load would cost
        # more each session and gain nothing.
        load = _flat(_section(self.procedure, "## At load"))
        self.assertIn("(not the `-log.md` files)", load)

    def test_an_attempt_is_logged_with_its_real_outcome(self):
        # DOES is only an attempt. A line that says the rope was cut, when the
        # roll failed, would come back at the next spawn as a false memory.
        using = _flat(_section(self.procedure, "## Using the reply"))
        self.assertIn("once you have decided the outcome", using)
        self.assertIn("` → outcome: <what really happened>`", using)
        self.assertIn("unless its `→ outcome:` or a briefing corrects it", self.agent_text)

    def test_the_log_holds_only_what_the_companion_may_know(self):
        # The log is pasted back to the agent, so whatever is in it, the
        # companion knows: no private thoughts made fact, no DM secrets.
        using = _flat(_section(self.procedure, "## Using the reply"))
        # Word for word is about what the DM adds: nothing. What the agent may
        # put in a line is its own rule, in agents/companion.md.
        self.assertIn("add nothing to it: never THINKS, never DM knowledge, no links", using)
        self.assertIn("nothing you only suspect stated as fact", self.agent_text)

    def test_an_out_of_character_question_is_not_logged(self):
        # `companion ask` is the DM checking the companion's read of a scene;
        # logged, it would come back as something that happened in play.
        using = _flat(_section(self.procedure, "## Using the reply"))
        self.assertIn("A reply to `companion ask` is not logged", using)
        self.assertIn("When the DM asks you something out of character, answer `LOG: —`", self.agent_text)

    def test_a_spawn_gets_its_log_back(self):
        # Everything the sheet doesn't hold yet, a session that broke off
        # included: the log after the last "sheet updated" marker.
        spawn = _flat(_section(self.procedure, "## Spawning and continuing"))
        # In the first spawn's prompt, right after the sheet...
        self.assertIn("the full companion sheet, its log after the last `— sheet updated` line", spawn)
        # ...and in the fallback that spawns afresh for every call. Lines are
        # held until a checkpoint, so the file alone would miss this
        # session's last few turns: the held lines go in too.
        self.assertIn("then the `LOG:` lines you still hold for it", spawn)
        self.assertIn(
            "sheet + its log after the last `— sheet updated` line + the lines you still hold + briefing",
            spawn)

    def test_the_sheet_takes_in_the_log_and_marks_how_far(self):
        # Folding only "this session" would lose a session that broke off;
        # the marker says how far the sheet has taken the log in.
        end = _flat(_section(self.procedure, "## At end of session"))
        self.assertIn("with anything from its log after the last `— sheet updated` line they missed", end)
        self.assertIn("append `— sheet updated S<N> —` to the log", end)
        self.assertIn("The log itself is kept", end)

    def test_handing_a_companion_to_the_dm_takes_in_its_log(self):
        # In dm mode no agent writes LOG lines any more, so the handover is
        # the last point where its log reaches the sheet.
        cmd = _flat(_section(self.procedure, "## `/dm:dnd companion"))
        self.assertIn("update the sheet from it and from the log as *At end of session* does", cmd)
        # Held lines first, or the sheet folds a log missing its last turns.
        self.assertIn("`dm`: first write any `LOG:` line you still hold for it, then send one last", cmd)

    def test_the_session_heading_says_where_its_number_comes_from(self):
        using = _flat(_section(self.procedure, "## Using the reply"))
        self.assertIn("`## Session <N>`", using)
        self.assertIn("`Session count` in `state.md`'s header", using)
        self.assertIn("**Session count:**", _read(SKILL / "templates" / "state.md"))


class HeldLogCheckpointTests(unittest.TestCase):
    """Each checkpoint the skill already has writes the held lines, by name,
    so no line stays in the DM's context past it."""

    HELD = "write every companion `LOG:` line you are holding to its log"

    def test_the_continuity_micro_save_writes_the_held_lines(self):
        # Scene boundaries and "every several turns" are this one rule.
        skill = _read(SKILL / "SKILL.md")
        autosave = skill[skill.index("**Continuity micro-save"):]
        autosave = _flat(autosave[: autosave.index("\n\n")])
        self.assertIn(self.HELD, autosave)

    def test_the_autosave_hook_asks_for_the_held_lines(self):
        # The opt-in Stop hook prompts the micro-save every DND_AUTOSAVE_EVERY
        # turns with its own list of what to flush, and the DM works from that
        # list, so the list names the held lines too.
        script = SKILL / "scripts" / "autosave_checkpoint.py"
        spec = importlib.util.spec_from_file_location("autosave_checkpoint", str(script))
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        _, reason = hook.decide({}, 0, every_n=1)
        self.assertIn(self.HELD.replace("`", ""), reason)

    def test_a_save_leaves_no_line_held(self):
        # `/dm:dnd save` is also the first step of `/dm:dnd end`, and the only
        # checkpoint when a table runs with `autosave: off`.
        save = _flat(_section(_read(SKILL / "SKILL-commands.md"), "## `/dm:dnd save`"))
        self.assertIn(self.HELD, save)
        self.assertIn("No line stays held after a save", save)

    def test_the_end_of_session_step_writes_what_is_still_held_first(self):
        # `mode <name> dm` runs this step without a save before it; the sheet
        # can only take in lines that reached the log.
        end = _flat(_section(_read(SKILL / "SKILL-companions.md"), "## At end of session"))
        self.assertIn("first write any `LOG:` line you still hold for it", end)


class CampaignLayoutTests(unittest.TestCase):
    def test_the_log_file_is_in_the_campaign_layout(self):
        skill = _read(SKILL / "SKILL.md")
        self.assertIn("companions/<name>-log.md", skill)

    def test_the_sheet_journal_names_the_log_as_a_source(self):
        # The end-of-session step writes the log's missed moments into the
        # sheet's `## Journal`; the template must have it and say so.
        journal = _flat(_section(_read(SKILL / "templates" / "companion.md"), "## Journal"))
        self.assertIn("`companions/<Slug>-log.md`", journal)


if __name__ == "__main__":
    unittest.main()
