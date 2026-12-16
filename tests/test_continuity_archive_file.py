"""The Continuity Archive lives in its own file, read on demand.

WHY
===
`/dm:dnd load` reads `state.md` in full. The archive step of `/dm:dnd save`
used to write a 3–5 bullet summary of every archived session into
`state.md → ## Continuity Archive`, so every session made every later load
more expensive, forever. The summaries now go to `continuity-archive.md`,
which is hidden like `state.md` but never read at load.

Existing campaigns are moved once by `scripts/migrate_continuity_archive.py`:
word for word, `state.md` backed up first, idempotent, and an archive file
that already exists is merged into, never overwritten.
"""
from __future__ import annotations

import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SKILL = ROOT / "skills" / "dnd"
SCRIPTS = SKILL / "scripts"
MIGRATE = SCRIPTS / "migrate_continuity_archive.py"

CAMPAIGN = "demo"

HEAD = """# Campaign: Demo
**Created:** 2026-01-01  **Last session:** 2026-02-01  **Session count:** 6  **Ruleset:** 2014

## Current Situation
- **Location:** Harbour town

## Recent Events
- The party reached the harbour.

"""

ARCHIVE_BODY = """### Session 1 — 2026-01-01 — The road in
- Met the ferryman, who asked for "two coins, not one".
- Rolled a 3 on the river crossing; lost the lantern.

### Session 2 — 2026-01-08 — Harbour
- Bought passage on the *Gull*.
"""

TAIL = """
## Active Combat
*(none)*

## DM Notes (hidden from players)
- The ferryman reports to the harbourmaster.
"""

STATE_WITH_ARCHIVE = HEAD + "## Continuity Archive\n\n" + ARCHIVE_BODY + TAIL


class _Campaign(unittest.TestCase):
    """A throwaway campaign root, so no test touches real campaign data."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._td.name)
        self.camp = self.root / "campaigns" / CAMPAIGN
        self.camp.mkdir(parents=True)
        # CLAUDE_SKILL_DIR is pinned too: inside a DM session it may point at
        # an installed copy of the skill, whose templates are not these.
        self.env = dict(os.environ, DND_CAMPAIGN_ROOT=str(self.root), CLAUDE_SKILL_DIR=str(SKILL))

    def tearDown(self):
        self._td.cleanup()

    def write_state(self, text: str) -> None:
        (self.camp / "state.md").write_text(text, encoding="utf-8")

    def run_script(self, script: pathlib.Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(script), *args],
                              capture_output=True, encoding="utf-8", env=self.env)

    def migrate(self, *args: str) -> subprocess.CompletedProcess:
        return self.run_script(MIGRATE, CAMPAIGN, *args)


class MigrationCheckTests(_Campaign):
    def test_check_flags_entries_still_in_state(self):
        self.write_state(STATE_WITH_ARCHIVE)
        r = self.migrate("--check")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("needs-migration", r.stdout)

    def test_missing_state_exits_two(self):
        for flag in ("--check", "--yes"):
            r = self.migrate(flag)
            self.assertEqual(r.returncode, 2, flag)
            self.assertIn("No state.md", r.stderr, flag)


class MigrationMoveTests(_Campaign):
    def test_entries_move_word_for_word_and_state_keeps_a_pointer(self):
        self.write_state(STATE_WITH_ARCHIVE)
        r = self.migrate("--yes")
        self.assertEqual(r.returncode, 0, r.stderr)

        archive = (self.camp / "continuity-archive.md").read_text(encoding="utf-8")
        self.assertIn(ARCHIVE_BODY.strip(), archive)

        state = (self.camp / "state.md").read_text(encoding="utf-8")
        self.assertNotIn("### Session 1", state)
        section = state[state.index("## Continuity Archive"):state.index("## Active Combat")]
        self.assertIn("`continuity-archive.md`", section)
        # Every other section is left exactly as it was.
        self.assertTrue(state.startswith(HEAD), state)
        self.assertTrue(state.endswith(TAIL), state)

    def test_the_rest_of_state_is_kept_byte_for_byte(self):
        # CRLF line endings and a pasted U+2028 must survive untouched outside
        # the archive section; only that section may change.
        text = STATE_WITH_ARCHIVE.replace("harbourmaster.", "harbour master.")
        original = text.replace("\n", "\r\n").encode("utf-8")
        (self.camp / "state.md").write_bytes(original)
        self.assertEqual(self.migrate("--yes").returncode, 0)
        after = (self.camp / "state.md").read_bytes()
        cut = b"## Continuity Archive"
        self.assertEqual(after[:after.index(cut)], original[:original.index(cut)])
        tail = b"## Active Combat"
        self.assertEqual(after[after.index(tail):], original[original.index(tail):])
        self.assertNotIn(b"\r\r", after)
        self.assertNotIn(b"### Session", after)

    def test_a_new_archive_file_starts_from_the_template(self):
        self.write_state(STATE_WITH_ARCHIVE)
        self.assertEqual(self.migrate("--yes").returncode, 0)
        template = (SKILL / "templates" / "continuity-archive.md").read_text(encoding="utf-8")
        archive = (self.camp / "continuity-archive.md").read_text(encoding="utf-8")
        self.assertTrue(archive.startswith(template.replace("<campaign-name>", CAMPAIGN).rstrip("\n")),
                        archive)
        self.assertTrue(archive.rstrip("\n").endswith(ARCHIVE_BODY.strip()), archive)

    def test_state_is_backed_up_before_the_move(self):
        self.write_state(STATE_WITH_ARCHIVE)
        original = (self.camp / "state.md").read_bytes()
        r = self.migrate("--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        backups = sorted(self.camp.glob("state.md.backup-pre-continuity-archive-*"))
        self.assertEqual(len(backups), 1, sorted(p.name for p in self.camp.iterdir()))
        self.assertEqual(backups[0].read_bytes(), original)
        self.assertIn(backups[0].name, r.stdout)

    def test_a_second_run_is_a_no_op(self):
        self.write_state(STATE_WITH_ARCHIVE)
        self.assertEqual(self.migrate("--yes").returncode, 0)
        before = {p.name: p.read_bytes() for p in self.camp.iterdir()}

        self.assertEqual(self.migrate("--check").returncode, 0)
        r = self.migrate("--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        after = {p.name: p.read_bytes() for p in self.camp.iterdir()}
        self.assertEqual(after, before)

    def test_entries_under_a_second_heading_are_moved_too(self):
        # A DM writing by habit may start a fresh `## Continuity Archive` at
        # the end of state.md instead of using the pointer section.
        self.write_state(STATE_WITH_ARCHIVE)
        self.assertEqual(self.migrate("--yes").returncode, 0)
        late = "### Session 7 — 2026-02-01 — Open water\n- The *Gull* sailed at dawn.\n"
        state = (self.camp / "state.md").read_text(encoding="utf-8")
        self.write_state(state + "\n## Continuity Archive\n\n" + late)

        self.assertEqual(self.migrate("--check").returncode, 1)
        self.assertEqual(self.migrate("--yes").returncode, 0)
        state = (self.camp / "state.md").read_text(encoding="utf-8")
        self.assertEqual(state.count("## Continuity Archive"), 1, state)
        self.assertNotIn("### Session 7", state)
        self.assertTrue(state.endswith(TAIL), state)
        archive = (self.camp / "continuity-archive.md").read_text(encoding="utf-8")
        self.assertIn(late.strip(), archive)

    def test_only_the_pointer_itself_stays_behind(self):
        # A note that merely mentions the file is archive text, not the pointer.
        note = "*S12 note: see continuity-archive.md for the lighthouse; the keeper lied.*"
        self.write_state(STATE_WITH_ARCHIVE)
        self.assertEqual(self.migrate("--yes").returncode, 0)
        state = (self.camp / "state.md").read_text(encoding="utf-8")
        self.write_state(state.replace("## Active Combat", note + "\n\n## Active Combat"))
        self.assertEqual(self.migrate("--yes").returncode, 0)
        archive = (self.camp / "continuity-archive.md").read_text(encoding="utf-8")
        self.assertIn(note, archive)
        self.assertNotIn(note, (self.camp / "state.md").read_text(encoding="utf-8"))

    def test_without_yes_it_asks_and_no_changes_nothing(self):
        self.write_state(STATE_WITH_ARCHIVE)
        r = subprocess.run([sys.executable, str(MIGRATE), CAMPAIGN], input="n\n",
                           capture_output=True, encoding="utf-8", env=self.env)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("Proceed?", r.stdout)
        self.assertEqual([p.name for p in self.camp.iterdir()], ["state.md"])
        self.assertEqual((self.camp / "state.md").read_text(encoding="utf-8"), STATE_WITH_ARCHIVE)

    def test_without_yes_and_no_one_to_answer_nothing_is_written(self):
        # A tool runner with an empty stdin must not count as a yes.
        self.write_state(STATE_WITH_ARCHIVE)
        r = subprocess.run([sys.executable, str(MIGRATE), CAMPAIGN], input="",
                           capture_output=True, encoding="utf-8", env=self.env)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual([p.name for p in self.camp.iterdir()], ["state.md"])


EXISTING_ARCHIVE = """# Continuity Archive — demo

*Written by hand before the upgrade.*

### Session 3 — 2026-01-15 — The lighthouse
- The keeper's lamp was out; the party relit it.
"""


class MergeTests(_Campaign):
    def write_archive(self, text: str) -> None:
        (self.camp / "continuity-archive.md").write_text(text, encoding="utf-8")

    def read_archive(self) -> str:
        return (self.camp / "continuity-archive.md").read_text(encoding="utf-8")

    def test_existing_archive_is_merged_not_overwritten(self):
        self.write_state(STATE_WITH_ARCHIVE)
        self.write_archive(EXISTING_ARCHIVE)
        r = self.migrate("--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        archive = self.read_archive()
        self.assertTrue(archive.startswith("# Continuity Archive — demo\n\n"
                                           "*Written by hand before the upgrade.*\n"), archive)
        self.assertIn("### Session 3 — 2026-01-15 — The lighthouse\n"
                      "- The keeper's lamp was out; the party relit it.\n", archive)
        self.assertIn(ARCHIVE_BODY.strip(), archive)
        # Oldest first: the entries from state.md predate the file's own.
        self.assertLess(archive.index("### Session 2"), archive.index("### Session 3"))

    def test_existing_archive_is_backed_up_before_the_merge(self):
        self.write_state(STATE_WITH_ARCHIVE)
        self.write_archive(EXISTING_ARCHIVE)
        original = (self.camp / "continuity-archive.md").read_bytes()
        self.assertEqual(self.migrate("--yes").returncode, 0)
        backups = list(self.camp.glob("continuity-archive.md.backup-pre-continuity-archive-*"))
        self.assertEqual(len(backups), 1, sorted(p.name for p in self.camp.iterdir()))
        self.assertEqual(backups[0].read_bytes(), original)

    def test_entries_already_in_the_file_are_not_duplicated(self):
        # A run interrupted between its two writes, or a state.md restored
        # from its backup, leaves the same entries in both places.
        self.write_state(STATE_WITH_ARCHIVE)
        self.write_archive(EXISTING_ARCHIVE.replace("### Session 3", ARCHIVE_BODY + "\n### Session 3"))
        self.assertEqual(self.migrate("--yes").returncode, 0)
        archive = self.read_archive()
        self.assertEqual(archive.count("### Session 1 "), 1, archive)
        self.assertEqual(archive.count("### Session 2 "), 1, archive)
        self.assertEqual(archive.count("### Session 3 "), 1, archive)

    def test_a_session_already_there_with_other_text_is_kept_and_reported(self):
        # E.g. the file's copy was trimmed by the graph-init compression pass
        # and state.md was later restored from its backup. Neither copy may be
        # dropped silently, so both stay and the run says so.
        trimmed = ("### Session 1 — 2026-01-01 — The road in\n"
                   "- Rolled a 3 on the river crossing; lost the lantern.\n")
        self.write_state(STATE_WITH_ARCHIVE)
        self.write_archive("# Continuity Archive — demo\n\n" + trimmed)
        r = self.migrate("--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Session 1 now has 2 entries", r.stderr)
        archive = self.read_archive()
        self.assertIn(trimmed.strip(), archive)
        self.assertIn('Met the ferryman, who asked for "two coins, not one".', archive)

    def test_newer_entries_land_in_session_order(self):
        # After the upgrade a DM may still write an entry into state.md out of
        # habit; on the next run it belongs after the file's own entries.
        late = "### Session 7 — 2026-02-01 — Open water\n- The *Gull* sailed at dawn.\n"
        self.write_state(STATE_WITH_ARCHIVE.replace(ARCHIVE_BODY, ARCHIVE_BODY + "\n" + late))
        self.write_archive(EXISTING_ARCHIVE)
        self.assertEqual(self.migrate("--yes").returncode, 0)
        archive = self.read_archive()
        order = [archive.index(f"### Session {n} ") for n in (1, 2, 3, 7)]
        self.assertEqual(order, sorted(order), archive)
        self.assertIn(late.strip(), archive)

    def test_unreadable_archive_file_is_refused_before_any_write(self):
        self.write_state(STATE_WITH_ARCHIVE)
        (self.camp / "continuity-archive.md").write_bytes(b"\xff\xff\xff\n")
        r = self.migrate("--yes")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("refusing to touch", r.stderr)
        self.assertEqual(sorted(p.name for p in self.camp.iterdir()),
                         ["continuity-archive.md", "state.md"])
        self.assertEqual((self.camp / "state.md").read_text(encoding="utf-8"), STATE_WITH_ARCHIVE)


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    nxt = text.find("\n## ", start + len(heading))
    return text[start: nxt if nxt != -1 else len(text)]


class TemplateTests(_Campaign):
    def test_archive_template_has_no_session_heading_text(self):
        # Graph init calls a campaign legacy when the file has a `### Session`
        # entry; a fresh file made from the template must not look like one.
        template = (SKILL / "templates" / "continuity-archive.md").read_text(encoding="utf-8")
        self.assertNotIn("### Session", template)

    def test_state_template_holds_the_pointer_the_migration_leaves(self):
        template = _section((SKILL / "templates" / "state.md").read_text(encoding="utf-8"),
                            "## Continuity Archive")
        self.assertIn("`continuity-archive.md`", template)
        self.assertNotIn("### Session", template)

        self.write_state(STATE_WITH_ARCHIVE)
        self.assertEqual(self.migrate("--yes").returncode, 0)
        state = (self.camp / "state.md").read_text(encoding="utf-8")
        self.assertEqual(_section(state, "## Continuity Archive").strip(), template.strip())


class ScriptsFollowTheArchiveTests(_Campaign):
    """Scripts that covered the archive inside state.md cover the new file."""

    def setUp(self):
        super().setUp()
        self.write_state(HEAD + "## Continuity Archive\n\n*(moved)*\n" + TAIL)
        (self.camp / "continuity-archive.md").write_text(
            "# Continuity Archive — demo\n\n"
            "### Session 1 — 2026-01-01 — The road in\n"
            "- Aldric Voss sold the party a leaking boat.\n",
            encoding="utf-8")

    def test_npc_rename_renames_in_the_archive_file(self):
        r = self.run_script(SCRIPTS / "npc_rename.py", "--campaign", CAMPAIGN,
                            "--old", "Aldric Voss", "--new", "Bram Hollow", "--yes")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        archive = (self.camp / "continuity-archive.md").read_text(encoding="utf-8")
        self.assertIn("Bram Hollow sold the party", archive)
        self.assertNotIn("Aldric Voss", archive)

    def test_campaign_search_finds_archive_entries_by_default(self):
        r = self.run_script(SCRIPTS / "campaign_search.py", "-c", CAMPAIGN, "leaking", "boat")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("[continuity-archive.md  line 4]  ### Session 1", r.stdout)


def _doc(name: str) -> str:
    return (SKILL / name).read_text(encoding="utf-8")


class RuleTextTests(unittest.TestCase):
    """The DM follows prose, so the guard is on the prose."""

    @classmethod
    def setUpClass(cls):
        cls.skill = _doc("SKILL.md")
        cls.commands = _doc("SKILL-commands.md")
        cls.load = _section(cls.commands, "## `/dm:dnd load")

    def test_load_never_reads_the_archive(self):
        self.assertIn("Do NOT read `continuity-archive.md` at load", self.load)

    def test_load_moves_an_old_archive_before_reading_state(self):
        check = self.load.index("migrate_continuity_archive.py <campaign-name> --check")
        self.assertIn("migrate_continuity_archive.py <campaign-name> --yes", self.load)
        self.assertLess(check, self.load.index("Then read state.md"))
        # The ruleset check comes first; none of its outcomes may jump past
        # the move (an already-stamped campaign is the common case).
        ruleset = self.load[self.load.index("migrate_ruleset.py <campaign-name> --check"):check]
        self.assertNotIn("proceed to step 3", ruleset)

    def test_load_says_what_to_do_when_the_move_fails(self):
        move = self.load[self.load.index("**Continuity Archive move**"):self.load.index("3. **Read campaign ruleset**")]
        self.assertIn("If the `--yes` run fails", move)

    def test_save_writes_summaries_to_the_archive_file(self):
        save = _section(self.commands, "## `/dm:dnd save`")
        self.assertIn("write it to `continuity-archive.md`", save)
        self.assertIn("`${CLAUDE_SKILL_DIR}/templates/continuity-archive.md`", save)
        self.assertTrue((SKILL / "templates" / "continuity-archive.md").is_file())

    def test_a_past_event_is_looked_up_in_the_archive_file(self):
        reread = self.skill[self.skill.index("**For a specific past event:**"):]
        reread = reread[: reread.index("\n")]
        self.assertIn("read `continuity-archive.md` first", reread)
        save = _section(self.commands, "## `/dm:dnd save`")
        self.assertIn("When a past detail surfaces mid-scene, check `continuity-archive.md` first", save)

    def test_graph_init_reads_and_compresses_the_archive_file(self):
        init = self.load[self.load.index("**Detect legacy.**"):self.load.index("Re-run scene-context")]
        self.assertIn("`continuity-archive.md` has at least one `### Session N` entry", init)
        self.assertIn("trim the existing entries in `continuity-archive.md`", init)
        self.assertIn("Add a one-line note at the top of `continuity-archive.md`", init)

    def test_no_instruction_points_at_the_old_section(self):
        # Every mention of the state.md section must be about the pointer, so
        # it also names the file; otherwise it sends the DM to the old home.
        for path in sorted(SKILL.glob("SKILL*.md")):
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if "## Continuity Archive" in line:
                    self.assertIn("continuity-archive.md", line, f"{path.name}:{n}")

    def test_search_docs_name_the_archive_key(self):
        search = _section(_doc("SKILL-scripts.md"), "## Campaign Search")
        self.assertIn("File keys: `state`, `continuity`, `log`", search)
        self.assertIn("Default files searched: state, continuity, log", search)

    def test_file_layouts_list_the_archive_file(self):
        layout = _section(self.skill, "## Directory Layout")
        self.assertIn("continuity-archive.md", layout[layout.index("<DATA root>/campaigns"):])
        self.assertIn("continuity-archive.md", layout[layout.index("templates/"):])
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        tree = readme[readme.index("~/.claude/dnd/campaigns/<name>/\n├── state.md"):]
        self.assertIn("├── continuity-archive.md", tree[: tree.index("```")])


class WriteErrorTests(_Campaign):
    def test_a_write_error_exits_two_with_a_message(self):
        self.write_state(STATE_WITH_ARCHIVE)
        archive = self.camp / "continuity-archive.md"
        archive.write_text(EXISTING_ARCHIVE, encoding="utf-8")
        os.chmod(archive, stat.S_IREAD)
        try:
            if os.access(archive, os.W_OK):
                self.skipTest("cannot make a file read-only here (running as root?)")
            r = self.migrate("--yes")
        finally:
            os.chmod(archive, stat.S_IREAD | stat.S_IWRITE)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("could not write", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual((self.camp / "state.md").read_text(encoding="utf-8"), STATE_WITH_ARCHIVE)


class NothingToMoveTests(_Campaign):
    """Young campaigns: nothing is written, backed up or created."""

    def assert_untouched(self, state_text: str) -> None:
        self.write_state(state_text)
        self.assertEqual(self.migrate("--check").returncode, 0)
        r = self.migrate("--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([p.name for p in self.camp.iterdir()], ["state.md"])
        self.assertEqual((self.camp / "state.md").read_text(encoding="utf-8"), state_text)

    def test_campaign_without_an_archive_section(self):
        self.assert_untouched(HEAD + TAIL.lstrip("\n"))

    def test_campaign_with_an_empty_archive_section(self):
        self.assert_untouched(HEAD + "## Continuity Archive\n\n" + TAIL)

    def test_campaign_whose_archive_holds_only_a_placeholder(self):
        self.assert_untouched(HEAD + "## Continuity Archive\n*(no archived sessions yet)*\n" + TAIL)


if __name__ == "__main__":
    unittest.main()
