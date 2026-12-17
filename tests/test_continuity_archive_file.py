"""The opt-in cold archive: `cold_archive: on|off` in `## Session Flags`.

WHY
===
`/dm:dnd load` reads `state.md` in full, and the archive step of
`/dm:dnd save` writes a 3–5 bullet summary of every archived session into
`state.md → ## Continuity Archive`, so every load costs more than the last.
That archive is also the DM's long memory, so it stays there by default. A
table can turn `cold_archive` on to move the entries to
`continuity-archive.md`, read on demand; `state.md` then keeps one heading
per archived session as an index.

`scripts/migrate_continuity_archive.py` does every move: word for word,
backed up first, idempotent, merging into an existing file, never
overwriting it; `--off` moves the entries back.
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

## Session Flags
- autosave: on
- cold_archive: on

## DM Notes (hidden from players)
- The ferryman reports to the harbourmaster.
"""

# The flag is on, set by hand, and the entries have not moved yet.
STATE_WITH_ARCHIVE = HEAD + "## Continuity Archive\n\n" + ARCHIVE_BODY + TAIL
# The default: no flag, the archive inline in state.md as it has always been.
STATE_OFF = STATE_WITH_ARCHIVE.replace("- cold_archive: on\n", "")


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


class OptInTests(_Campaign):
    """`cold_archive` is off unless a table turns it on."""

    def test_off_by_default_nothing_moves(self):
        self.write_state(STATE_OFF)
        r = self.migrate("--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("cold_archive is off", r.stdout)
        self.assertEqual([p.name for p in self.camp.iterdir()], ["state.md"])
        self.assertEqual((self.camp / "state.md").read_text(encoding="utf-8"), STATE_OFF)

    def test_check_never_asks_to_move_while_off(self):
        self.write_state(STATE_OFF)
        r = self.migrate("--check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("off", r.stdout)

    def test_turning_it_on_backs_up_writes_the_flag_and_moves(self):
        self.write_state(STATE_OFF)
        r = self.migrate("--on", "--yes")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        backups = list(self.camp.glob("state.md.backup-pre-continuity-archive-*"))
        self.assertEqual(len(backups), 1, sorted(p.name for p in self.camp.iterdir()))
        self.assertEqual(backups[0].read_text(encoding="utf-8"), STATE_OFF)
        archive = (self.camp / "continuity-archive.md").read_text(encoding="utf-8")
        self.assertIn(ARCHIVE_BODY.strip(), archive)
        state = (self.camp / "state.md").read_text(encoding="utf-8")
        self.assertNotIn("Bought passage", state)
        # The flag joins the section's other flags, in their style.
        self.assertTrue(state.startswith(HEAD), state)
        self.assertTrue(state.endswith(TAIL), state)

    def test_the_flag_follows_a_star_bullet_list(self):
        self.write_state(STATE_OFF.replace("- autosave: on", "* autosave: on"))
        self.assertEqual(self.migrate("--on", "--yes").returncode, 0)
        self.assertIn("* autosave: on\n* cold_archive: on\n",
                      (self.camp / "state.md").read_text(encoding="utf-8"))

    def test_turning_it_on_keeps_crlf_line_endings(self):
        (self.camp / "state.md").write_bytes(STATE_OFF.replace("\n", "\r\n").encode("utf-8"))
        self.assertEqual(self.migrate("--on", "--yes").returncode, 0)
        after = (self.camp / "state.md").read_bytes()
        self.assertIn(b"- cold_archive: on\r\n", after)
        self.assertEqual(after.count(b"\n"), after.count(b"\r\n"), after)

    def test_turning_it_on_with_nothing_archived_only_writes_the_flag(self):
        young = HEAD + TAIL.lstrip("\n")
        self.write_state(young.replace("- cold_archive: on\n", ""))
        self.assertEqual(self.migrate("--on", "--yes").returncode, 0)
        self.assertEqual((self.camp / "state.md").read_text(encoding="utf-8"), young)
        self.assertFalse((self.camp / "continuity-archive.md").exists())

    def test_turning_it_off_puts_the_archive_back_in_state(self):
        self.write_state(STATE_OFF)
        self.assertEqual(self.migrate("--on", "--yes").returncode, 0)
        archive = (self.camp / "continuity-archive.md").read_text(encoding="utf-8")

        r = self.migrate("--off", "--yes")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        state = (self.camp / "state.md").read_text(encoding="utf-8")
        # state.md is back to the default layout, the flag now written as off.
        self.assertEqual(state, STATE_OFF.replace("- autosave: on\n",
                                                  "- autosave: on\n- cold_archive: off\n"))
        # The file is gone from the campaign, kept whole as a backup, and both
        # state.md backups (before on, before off) are still there.
        self.assertFalse((self.camp / "continuity-archive.md").exists())
        kept = list(self.camp.glob("continuity-archive.md.backup-pre-continuity-archive-*"))
        self.assertEqual([p.read_text(encoding="utf-8") for p in kept], [archive])
        self.assertEqual(len(list(self.camp.glob("state.md.backup-pre-continuity-archive-*"))), 2)
        # Off is the default again: nothing moves until it is turned back on.
        self.assertEqual(self.migrate("--check").returncode, 0)


    def test_turning_it_off_leaves_the_file_title_and_note_behind(self):
        # Even when they differ from the template: another spelling of the
        # campaign name, or the note from an older template.
        self.write_state(STATE_OFF)
        self.assertEqual(self.migrate("--on", "--yes").returncode, 0)
        path = self.camp / "continuity-archive.md"
        head, rest = path.read_text(encoding="utf-8").split("### Session 1", 1)
        path.write_text("# Continuity Archive — Demo\n\n*Hidden from players, like `state.md`. "
                        "Older wording.*\n\n*Compressed 2026-02-01 (graph init pass).*\n\n"
                        "### Session 1" + rest, encoding="utf-8")
        self.assertEqual(self.migrate("--off", "--yes").returncode, 0)
        section = _section((self.camp / "state.md").read_text(encoding="utf-8"),
                           "## Continuity Archive")
        self.assertNotIn("# Continuity Archive — Demo", section)
        self.assertNotIn("Hidden from players", section)
        self.assertIn("*Compressed 2026-02-01 (graph init pass).*", section)  # a real note stays
        self.assertIn(ARCHIVE_BODY.strip(), section)


class MigrationMoveTests(_Campaign):
    def test_entries_move_word_for_word_and_state_keeps_a_pointer(self):
        self.write_state(STATE_WITH_ARCHIVE)
        r = self.migrate("--yes")
        self.assertEqual(r.returncode, 0, r.stderr)

        archive = (self.camp / "continuity-archive.md").read_text(encoding="utf-8")
        self.assertIn(ARCHIVE_BODY.strip(), archive)

        state = (self.camp / "state.md").read_text(encoding="utf-8")
        self.assertNotIn("Met the ferryman", state)  # only the headings stay, as the index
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
        self.assertNotIn(b"Bought passage", after)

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
        self.assertNotIn("sailed at dawn", state)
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

    def test_a_note_in_italic_brackets_is_archive_text(self):
        # Only the template's own placeholder lines are scaffolding. A real
        # note that happens to be an italic parenthetical moves with the rest.
        note = "*(S5: the keeper lied)*"
        self.write_state(STATE_WITH_ARCHIVE.replace(ARCHIVE_BODY, ARCHIVE_BODY + note + "\n"))
        self.assertEqual(self.migrate("--yes").returncode, 0)
        self.assertIn(note, (self.camp / "continuity-archive.md").read_text(encoding="utf-8"))
        self.assertNotIn(note, (self.camp / "state.md").read_text(encoding="utf-8"))

    def test_without_yes_it_asks_and_no_changes_nothing(self):
        self.write_state(STATE_WITH_ARCHIVE)
        r = subprocess.run([sys.executable, str(MIGRATE), CAMPAIGN], input="n\n",
                           capture_output=True, encoding="utf-8", env=self.env)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("Proceed?", r.stdout)
        self.assertEqual([p.name for p in self.camp.iterdir()], ["state.md"])
        self.assertEqual((self.camp / "state.md").read_text(encoding="utf-8"), STATE_WITH_ARCHIVE)

    def test_the_prompt_names_the_backup_it_will_write(self):
        self.write_state(STATE_WITH_ARCHIVE)  # flag on: a save's move
        r = subprocess.run([sys.executable, str(MIGRATE), CAMPAIGN], input="n\n",
                           capture_output=True, encoding="utf-8", env=self.env)
        self.assertIn("state.md.backup-pre-continuity-archive-last", r.stdout)
        self.write_state(STATE_OFF)
        r = subprocess.run([sys.executable, str(MIGRATE), CAMPAIGN, "--on"], input="n\n",
                           capture_output=True, encoding="utf-8", env=self.env)
        self.assertIn("state.md.backup-pre-continuity-archive-<timestamp>", r.stdout)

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


HEADINGS = ["### Session 1 — 2026-01-01 — The road in",
            "### Session 2 — 2026-01-08 — Harbour"]


class IndexTests(_Campaign):
    """With the flag on, state.md keeps one heading per archived session, so
    the DM still sees at load what the file holds and when to open it."""

    def index(self) -> list[str]:
        section = _section((self.camp / "state.md").read_text(encoding="utf-8"),
                           "## Continuity Archive")
        body = [line for line in section.split("\n")[1:] if line.strip()]
        self.assertIn("`continuity-archive.md`", body[0])  # the pointer
        return body[1:]

    def test_state_keeps_one_heading_per_archived_session(self):
        self.write_state(STATE_WITH_ARCHIVE)
        self.assertEqual(self.migrate("--yes").returncode, 0)
        self.assertEqual(self.index(), HEADINGS)

    def test_a_save_that_adds_an_entry_keeps_the_index_current(self):
        self.write_state(STATE_WITH_ARCHIVE)
        self.assertEqual(self.migrate("--yes").returncode, 0)
        # /dm:dnd save writes the next summary under the heading, as it always
        # has, then runs the move.
        late = "### Session 3 — 2026-01-15 — The lighthouse\n- The keeper's lamp was out.\n"
        state = (self.camp / "state.md").read_text(encoding="utf-8")
        self.write_state(state.replace(HEADINGS[-1] + "\n", HEADINGS[-1] + "\n" + late))
        self.assertEqual(self.migrate("--check").returncode, 1)

        self.assertEqual(self.migrate("--yes").returncode, 0)
        self.assertEqual(self.index(), HEADINGS + [late.split("\n")[0]])
        archive = (self.camp / "continuity-archive.md").read_text(encoding="utf-8")
        self.assertIn(late.strip(), archive)
        self.assertNotIn("lamp was out", (self.camp / "state.md").read_text(encoding="utf-8"))
        self.assertEqual(self.migrate("--check").returncode, 0)
        # One rolling backup per file, not a dated pair for every save.
        self.assertEqual(len(list(self.camp.glob("state.md.backup-*"))), 1)
        self.assertEqual(len(list(self.camp.glob("continuity-archive.md.backup-*"))), 1)

    def test_a_missing_archive_file_is_refused_not_rebuilt_from_the_index(self):
        # Moved, deleted or not synced: the index rows are all that is left,
        # and neither a save's move nor --off may pass them off as the archive.
        self.write_state(STATE_WITH_ARCHIVE)
        self.assertEqual(self.migrate("--yes").returncode, 0)
        (self.camp / "continuity-archive.md").unlink()
        state = (self.camp / "state.md").read_text(encoding="utf-8")
        for args in (("--yes",), ("--off", "--yes")):
            r = self.migrate(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn("continuity-archive.md is missing", r.stderr, args)
            self.assertEqual((self.camp / "state.md").read_text(encoding="utf-8"), state, args)
            self.assertFalse((self.camp / "continuity-archive.md").exists(), args)

    def test_a_heading_relabelled_in_the_file_updates_the_index(self):
        # The DM fixes a label in the file; the old index row is derived text,
        # not a new entry to move.
        self.write_state(STATE_WITH_ARCHIVE)
        self.assertEqual(self.migrate("--yes").returncode, 0)
        path = self.camp / "continuity-archive.md"
        fixed = HEADINGS[0].replace("The road in", "The river road")
        path.write_text(path.read_text(encoding="utf-8").replace(HEADINGS[0], fixed),
                        encoding="utf-8")
        self.assertEqual(self.migrate("--check").returncode, 1)

        r = self.migrate("--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Warning", r.stderr)
        self.assertEqual(self.index(), [fixed, HEADINGS[1]])
        self.assertEqual(path.read_text(encoding="utf-8").count("### Session 1 "), 1)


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

    def test_a_new_campaign_starts_with_cold_archive_off(self):
        # /dm:dnd new copies this template: no flag and no pointer, so a new
        # campaign keeps its archive in state.md, as before.
        template = (SKILL / "templates" / "state.md").read_text(encoding="utf-8")
        self.assertNotIn("`continuity-archive.md`", template)
        self.write_state(template)
        self.assertEqual(self.migrate("--check").stdout.strip(), "off")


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
    """The DM follows prose, so the guard is on the prose. Off reads as it
    always has; each place that reads or writes archive entries says, in a
    clause, where they are with the flag on."""

    @classmethod
    def setUpClass(cls):
        cls.skill = _doc("SKILL.md")
        cls.commands = _doc("SKILL-commands.md")
        cls.load = _section(cls.commands, "## `/dm:dnd load")
        cls.save = _section(cls.commands, "## `/dm:dnd save`")

    def toggle(self) -> str:
        return _section(self.commands, "## `/dm:dnd cold-archive on`")

    def test_the_flag_is_a_session_flag_off_by_default(self):
        self.assertIn("`cold_archive: on|off` to `state.md → ## Session Flags`", self.toggle())
        self.assertIn("**Default is off.**", self.toggle())

    def test_turning_it_on_or_off_runs_the_script(self):
        self.assertIn("migrate_continuity_archive.py <campaign-name> --on --yes", self.toggle())
        self.assertIn("migrate_continuity_archive.py <campaign-name> --off --yes", self.toggle())

    def test_load_moves_nothing(self):
        # Off loads exactly as before; on, state.md already holds the index.
        self.assertNotIn("migrate_continuity_archive.py", self.load)

    def test_save_moves_new_summaries_when_on(self):
        archival = self.save[self.save.index("**Session log archival"):]
        archival = archival[: archival.index("```")]
        self.assertIn("write it to `## Continuity Archive` in state.md", archival)
        self.assertIn("`cold_archive: on`", archival)
        self.assertIn("migrate_continuity_archive.py <campaign-name> --yes", archival)

    def test_every_read_of_past_entries_says_where_they_are_when_on(self):
        sites = [
            (self.skill, "**For a specific past event:**", "\n"),
            (self.save, "When a past detail surfaces mid-scene", "\n"),
            (self.load, "trim each archive entry surgically", "\n"),
            (_section(self.commands, "## `/dm:dnd arc"), "Read `## DM Notes`, `## World State`", "\n"),
            (_doc("SKILL-companions.md"), "drawing on `npcs-full.md`", "`session-log.md`:"),
        ]
        for text, start, end in sites:
            span = text[text.index(start):]
            span = span[: span.index(end)]
            self.assertIn("`cold_archive: on`", span, start)
            self.assertIn("`continuity-archive.md`", span, start)

    def test_tagged_rows_send_the_dm_to_the_archive(self):
        rule = self.skill[self.skill.index("**With `cold_archive: on`:**"):]
        rule = rule[: rule.index("\n")]
        for phrase in ("before a recap", "`(archive: S4, S9)`", "`continuity-archive.md`"):
            self.assertIn(phrase, rule)

    def test_save_and_readme_describe_the_tags(self):
        archival = self.save[self.save.index("**Session log archival"):]
        self.assertIn("`(archive: S<N>)`", archival[: archival.index("```")])
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        section = readme[readme.index("### Cold archive (opt-in)"):]
        self.assertIn("`(archive: S4, S9)`", section[: section.index("\n---")])
        self.assertIn("`[[Name|alias]]`", section[: section.index("\n---")])

    def test_readme_documents_the_flag(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("| `/dm:dnd cold-archive on` |", readme)
        self.assertIn("| `/dm:dnd cold-archive off` |", readme)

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

    def test_campaign_whose_archive_holds_only_a_template_placeholder(self):
        placeholder = "*(none yet)*"
        self.assertIn("\n" + placeholder + "\n",
                      (SKILL / "templates" / "state.md").read_text(encoding="utf-8"))
        self.assert_untouched(HEAD + "## Continuity Archive\n" + placeholder + "\n" + TAIL)


TAG_BODY = """### Session 1 — 2026-01-01 — The road in
- Hesk Varlow ferried the party over the Dun at Gull Ford for two coins.

### Session 2 — 2026-01-08 — Smelt Row
- HESK VARLOW's cousin sold them a lantern in Smelt Row.

### Session 3 — 2026-01-15 — Carrowmere
- Reached Carrowmere on a feast day of the river calendar; the gate wardens took names.
"""

NPCS = """# NPCs — demo

| Name | Role | Faction | Location | Attitude | Notes |
|------|------|---------|----------|----------|-------|
| Hesk Varlow | Ferryman | independent | Gull Ford | neutral | Big hands, few words. |
| Pim Ochre | Miller's boy | independent | Brackwater | friendly | Swims like an otter. |
"""


WORLD = """# World: demo

## World Foundations
### Calendar
- **Year length:** 360 days.

## The Settlement — Carrowmere
A walled river city.
- **Scale:** city
- **Notable Districts & Locations:**
  - Smelt Row: glassblowers' street.
  - Vane Bridge: a dueling ground.
- **Law & Order:** 3

## Places
### Gull Ford
A rope-ferry crossing.
- **Obvious:** a ferry-house.

## Factions
### Gull Ford Wardens — *civic authority*
- **Goals:** tolls.
"""


class ArchiveTagTests(_Campaign):
    """With the flag on, the always-loaded NPC rows and places name the
    archived sessions that mention them: a local trigger to look."""

    def setUp(self):
        super().setUp()
        self.write_state(HEAD + "## Continuity Archive\n\n" + TAG_BODY + TAIL)
        (self.camp / "npcs.md").write_text(NPCS, encoding="utf-8")

    def npcs(self) -> str:
        return (self.camp / "npcs.md").read_text(encoding="utf-8")

    def test_an_npc_row_names_the_sessions_that_mention_it(self):
        self.assertEqual(self.migrate("--yes").returncode, 0)
        self.assertEqual(self.npcs(), NPCS.replace(
            "| Big hands, few words. |", "| Big hands, few words. (archive: S1, S2) |"))

    def test_places_in_world_name_the_sessions_that_mention_them(self):
        (self.camp / "world.md").write_text(WORLD, encoding="utf-8")
        self.assertEqual(self.migrate("--yes").returncode, 0)
        world = (self.camp / "world.md").read_text(encoding="utf-8")
        # A heading keeps its text (names and heading links read it); its tag
        # goes on the line below. A `Name: ...` item keeps the tag at its end.
        self.assertEqual(world, WORLD
                         .replace("— Carrowmere\n", "— Carrowmere\n(archive: S3)\n")
                         .replace("street.\n", "street. (archive: S2)\n")
                         .replace("### Gull Ford\n", "### Gull Ford\n(archive: S1)\n"))

    def test_the_plus_a_common_word_needs_the_capital(self):
        # "The Well" must not catch "went well"; "the Well" still counts.
        world = "## Places\n### The Well\nA stone well.\n### The Old Mill\nA ruin.\n"
        (self.camp / "world.md").write_text(world, encoding="utf-8")
        body = TAG_BODY.replace("for two coins.", "for two coins; it went well.").replace(
            "took names.", "took names by the Well and the old mill.")
        self.write_state(HEAD + "## Continuity Archive\n\n" + body + TAIL)
        self.assertEqual(self.migrate("--yes").returncode, 0)
        self.assertEqual((self.camp / "world.md").read_text(encoding="utf-8"),
                         world.replace("### The Well\n", "### The Well\n(archive: S3)\n")
                              .replace("### The Old Mill\n", "### The Old Mill\n(archive: S3)\n"))

    def test_an_unreadable_row_file_is_skipped_not_fatal(self):
        bad = b"| Name | Notes |\n|---|---|\n| Hesk Varlow | \xff\xfe |\n"
        (self.camp / "npcs.md").write_bytes(bad)
        (self.camp / "world.md").write_text(WORLD, encoding="utf-8")
        for args in (("--yes",), ("--check",), ("--off", "--yes")):
            r = self.migrate(*args)
            self.assertEqual(r.returncode, 0, (args, r.stderr))
            self.assertIn("npcs.md", r.stderr, args)
            self.assertEqual((self.camp / "npcs.md").read_bytes(), bad, args)
        state = (self.camp / "state.md").read_text(encoding="utf-8")
        self.assertIn("Hesk Varlow ferried", state)  # --off put the archive back
        self.assertEqual((self.camp / "world.md").read_text(encoding="utf-8"), WORLD)

    def test_a_row_right_above_a_bare_rule_is_still_a_row(self):
        # The template puts `---` after the table; with no blank line between,
        # the last row is not a header.
        npcs = NPCS + "| Gate Wardens | City watch | city | Carrowmere | wary | Took names. |\n---\n"
        (self.camp / "npcs.md").write_text(npcs, encoding="utf-8")
        self.assertEqual(self.migrate("--yes").returncode, 0)
        self.assertIn("| Took names. (archive: S3) |\n---\n", self.npcs())
        # The alias check reads the rows the same way.
        (self.camp / "npcs.md").write_text(
            NPCS + "| Ivo Marr | Wardens | city | Carrowmere | wary | - |\n---\n", encoding="utf-8")
        self.assertIn("'Ivo Marr'", self.migrate("--check").stderr)

    def test_a_title_or_a_note_in_the_name_cell_is_not_part_of_the_name(self):
        (self.camp / "npcs.md").write_text(NPCS + (
            "| Mayor Aldric Brandt | Mayor | city | Carrowmere | wary | Signs. |\n"
            "| Odile Marsh (the gate warden) | Warden | city | Carrowmere | wary | Counts. |\n"
            "| Captain Ruel | Captain | city | Carrowmere | wary | Shouts. |\n"
            "| Captain Mosse | Captain | city | Carrowmere | wary | Sulks. |\n"), encoding="utf-8")
        body = TAG_BODY.replace("took names.", "took names for Aldric Brandt; Odile Marsh counted; "
                                "Ruel shouted while the captain's mosses grew.")
        self.write_state(HEAD + "## Continuity Archive\n\n" + body + TAIL)
        self.assertEqual(self.migrate("--yes").returncode, 0)
        for row in ("Signs.", "Counts.", "Shouts."):
            self.assertIn(f"| {row} (archive: S3) |", self.npcs())
        self.assertIn("| Sulks. |", self.npcs())  # one word left: only capitalised

    def test_a_link_to_a_heading_names_that_heading(self):
        (self.camp / "npcs.md").write_text(
            NPCS + "| Sallow Penn | Pilgrim | independent | roads | neutral | Gaunt. |\n", encoding="utf-8")
        late = ("### Session 4 — 2026-01-22 — The waystation\n"
                "- [the pilgrim](npcs.md#sallow-penn) sold a tooth; [[npcs#Pim Ochre|the boy]] watched.\n")
        self.write_state(HEAD + "## Continuity Archive\n\n" + TAG_BODY + "\n" + late + TAIL)
        self.assertEqual(self.migrate("--yes").returncode, 0)
        self.assertIn("| Gaunt. (archive: S4) |", self.npcs())
        self.assertIn("| Swims like an otter. (archive: S4) |", self.npcs())

    def test_bold_place_items_are_places_too(self):
        world = ("## The Settlement — Saltmere\n- **Notable Districts & Locations:**\n"
                 "  - **Smelt Row**: glassblowers.\n  - **Gull Ford:** a ferry.\n")
        (self.camp / "world.md").write_text(world, encoding="utf-8")
        self.assertEqual(self.migrate("--yes").returncode, 0)
        self.assertEqual((self.camp / "world.md").read_text(encoding="utf-8"),
                         world.replace("glassblowers.", "glassblowers. (archive: S2)")
                              .replace("a ferry.", "a ferry. (archive: S1)"))

    def test_the_prompts_name_the_row_files_they_change(self):
        (self.camp / "world.md").write_text(WORLD, encoding="utf-8")
        ask = lambda *a: subprocess.run([sys.executable, str(MIGRATE), CAMPAIGN, *a], input="n\n",
                                        capture_output=True, encoding="utf-8", env=self.env).stdout
        before = ask()  # a save's move, cancelled
        self.assertEqual(self.migrate("--yes").returncode, 0)
        for out in (before, ask("--off")):
            for name in ("npcs.md", "world.md"):
                self.assertIn(f"{name}.backup-pre-continuity-archive-", out)
        self.assertIn("stale tags", self.migrate("--help").stdout)

    def test_off_removes_only_its_own_tags_and_huge_ranges_are_refused(self):
        world = WORLD + "\n## Notes\nThe ledger stays shut. (archive: kept by the reeve)\n"
        npcs = NPCS.replace("few words. |", "few words. (archive: S1-S600) |")
        (self.camp / "world.md").write_text(world, encoding="utf-8")
        (self.camp / "npcs.md").write_text(npcs, encoding="utf-8")
        r = self.migrate("--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("left the tag on 'Hesk Varlow' as written", r.stderr)
        self.assertEqual(self.migrate("--off", "--yes").returncode, 0)
        self.assertEqual(self.npcs(), npcs)
        self.assertEqual((self.camp / "world.md").read_text(encoding="utf-8"), world)

    def test_the_graph_still_reads_tagged_place_names(self):
        (self.camp / "world.md").write_text(WORLD, encoding="utf-8")
        self.assertEqual(self.migrate("--yes").returncode, 0)
        sys.path.insert(0, str(SCRIPTS))
        try:
            import graph_extract_deterministic as gx
        finally:
            sys.path.remove(str(SCRIPTS))
        entities = gx.build_entity_set(self.camp)
        self.assertIn("Gull Ford", entities)
        self.assertIn("Hesk Varlow", entities)
        self.assertFalse([e for e in entities if "archive" in e], entities)

    def test_tagging_is_idempotent_and_keeps_crlf(self):
        (self.camp / "npcs.md").write_bytes(NPCS.replace("\n", "\r\n").encode("utf-8"))
        self.assertEqual(self.migrate("--yes").returncode, 0)
        once = (self.camp / "npcs.md").read_bytes()
        self.assertIn(b"few words. (archive: S1, S2) |\r\n", once)
        self.assertEqual(once.count(b"\n"), once.count(b"\r\n"))
        self.assertEqual(self.migrate("--check").returncode, 0)
        r = self.migrate("--yes")
        self.assertIn("Nothing to move", r.stdout)
        self.assertEqual((self.camp / "npcs.md").read_bytes(), once)

    def test_sessions_added_by_hand_stay_and_runs_shorten(self):
        # Session 3 calls Hesk "the ferryman"; the DM tagged it by hand.
        (self.camp / "npcs.md").write_text(
            NPCS.replace("few words. |", "few words. (archive: S3) |"), encoding="utf-8")
        self.assertEqual(self.migrate("--yes").returncode, 0)
        self.assertEqual(self.npcs(), NPCS.replace("few words. |", "few words. (archive: S1-S3) |"))

    def test_a_tag_in_another_shape_is_left_as_written(self):
        odd = NPCS.replace("few words. |", "few words. (archive: see S1) |")
        (self.camp / "npcs.md").write_text(odd, encoding="utf-8")
        r = self.migrate("--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.npcs(), odd)
        self.assertIn("left the tag on 'Hesk Varlow' as written", r.stderr)

    def test_turning_it_on_tags_in_the_same_run(self):
        self.write_state(HEAD + "## Continuity Archive\n\n" + TAG_BODY
                         + TAIL.replace("- cold_archive: on\n", ""))
        self.assertEqual(self.migrate("--on", "--yes").returncode, 0)
        self.assertIn("few words. (archive: S1, S2) |", self.npcs())
        self.assertEqual(len(list(self.camp.glob("npcs.md.backup-pre-continuity-archive-2*"))), 1)

    def test_a_row_added_later_gets_the_older_sessions_at_the_next_save(self):
        self.assertEqual(self.migrate("--yes").returncode, 0)
        with (self.camp / "npcs.md").open("a", encoding="utf-8") as f:
            f.write("| Gate Wardens | City watch | city | Carrowmere | wary | Took names. |\n")
        self.assertEqual(self.migrate("--check").returncode, 1)
        self.assertEqual(self.migrate("--yes").returncode, 0)
        self.assertIn("| Took names. (archive: S3) |", self.npcs())

    def test_a_linked_alias_counts_as_a_mention(self):
        # The entry says only "the ferryman" and "the reeve's boy", but links
        # them; the link target names the row. The link text stays as written.
        late = ("### Session 4 — 2026-01-22 — The crossing\n"
                "- [[npcs/hesk-varlow#Debts|The ferryman]] wanted his coins back.\n"
                "- [the reeve's boy](Pim%20Ochre.md) carried the rope.\n")
        self.write_state(HEAD + "## Continuity Archive\n\n" + TAG_BODY + "\n" + late + TAIL)
        self.assertEqual(self.migrate("--yes").returncode, 0)
        self.assertIn("few words. (archive: S1, S2, S4) |", self.npcs())
        self.assertIn("Swims like an otter. (archive: S4) |", self.npcs())
        self.assertIn(late.strip(), (self.camp / "continuity-archive.md").read_text(encoding="utf-8"))

    def test_check_names_an_untagged_npc_whose_role_an_entry_uses(self):
        # S4 says only "the gaunt pilgrim": no name, no link, so no tag. The
        # check points at the row; it never writes.
        late = ("### Session 4 — 2026-01-22 — The waystation\n"
                "- The gaunt pilgrim sold Corin a ghoul's tooth; a spy watched from the door.\n")
        self.write_state(HEAD + "## Continuity Archive\n\n" + TAG_BODY + "\n" + late + TAIL)
        (self.camp / "npcs.md").write_text(NPCS + (
            "| Sallow Penn | Pilgrim, relic-seller | independent | river roads | neutral | Gaunt. |\n"
            "| Ivo Marr | Spy | the Company | Carrowmere | hostile | Never seen. |\n"), encoding="utf-8")
        self.assertEqual(self.migrate("--yes").returncode, 0)
        before = self.npcs()
        r = self.migrate("--check")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "migrated"), r.stderr)
        self.assertIn("Sallow Penn", r.stderr)
        self.assertIn("'Pilgrim' (S4)", r.stderr)
        self.assertNotIn("Ivo Marr", r.stderr)     # "Spy" is too short to tell
        self.assertNotIn("Hesk Varlow", r.stderr)  # tagged already
        self.assertEqual(self.npcs(), before)

    def test_turning_it_off_removes_the_tags(self):
        (self.camp / "world.md").write_text(WORLD, encoding="utf-8")
        self.assertEqual(self.migrate("--yes").returncode, 0)
        self.assertEqual(self.migrate("--off", "--yes").returncode, 0)
        self.assertEqual(self.npcs(), NPCS)
        self.assertEqual((self.camp / "world.md").read_text(encoding="utf-8"), WORLD)


if __name__ == "__main__":
    unittest.main()
