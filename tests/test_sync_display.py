"""The display's cards are rebuilt from the character sheets.

WHY
===
Every number on a card has two copies: the sheet and the display. They are
written by separate calls, and the display's are deltas (`--slot-use`,
`--inventory-add`, `--hp`) that nothing ever reconciles. One missed delta, or a
context compaction that loses track of which went out, and the card is wrong
for the rest of the session: HP, XP, slots, coin, class-feature uses.

`scripts/sync_display.py --from-sheet` reads each sheet with
`session_recap.parse_character_sheet()` and pushes absolute values to the cards
already on the display, printing what was out of step.

The script runs as the DM runs it, as a process; its push goes to a stub
display on a spare port set through DND_DISPLAY_PORT, never a real one.
"""
from __future__ import annotations

import http.server
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "dnd" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import sync_display  # noqa: E402

MIRA = textwrap.dedent("""\
    # Mira
    **Player:** Sam  **Campaign:** demo  **Last Updated:** today

    ## Identity
    - **Race:** Elf | **Class:** Druid | **Level:** 4 | **Background:** Hermit
    - **Alignment:** NG | **XP:** 2900 / 6500

    ## Combat Stats
    - **HP:** 18 / 27 | **Temp HP:** 3
    - **AC:** 14 | **Initiative:** +2 | **Speed:** 30
    - **Hit Dice:** 4d8 (remaining: 2)
    - **Death Saves:** Successes: 0 | Failures: 0
""")


def _campaign(tmp: str, sheets: dict) -> pathlib.Path:
    camp = pathlib.Path(tmp) / "campaigns" / "demo"
    (camp / "characters").mkdir(parents=True)
    for name, text in sheets.items():
        (camp / "characters" / name).write_bytes(text.encode("utf-8"))
    return camp


class BuildCardsTest(unittest.TestCase):
    def test_a_card_carries_the_sheets_hp_as_absolute_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cards = sync_display.build_cards(_campaign(tmp, {"mira.md": MIRA}))
        self.assertEqual(cards[0]["name"], "Mira")
        self.assertEqual(cards[0]["hp"], {"current": 18, "max": 27, "temp": 3})

    def test_a_card_carries_level_xp_and_hit_dice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            card = sync_display.build_cards(_campaign(tmp, {"mira.md": MIRA}))[0]
        self.assertEqual(card["level"], 4)
        self.assertEqual(card["xp"], {"current": 2900, "next": 6500})
        self.assertEqual(card["hit_dice"], {"die": "d8", "max": 4, "remaining": 2})

    def test_spell_slots_carry_used_of_total_and_blank_rows_are_skipped(self) -> None:
        sheet = MIRA + textwrap.dedent("""\

            ## Spell Slots (if applicable)
            | Level | Total | Used |
            |-------|-------|------|
            | 1st | 4 | 3 |
            | 2nd | 3 | |
            | 3rd | | |
        """)
        with tempfile.TemporaryDirectory() as tmp:
            card = sync_display.build_cards(_campaign(tmp, {"mira.md": sheet}))[0]
        self.assertEqual(card["spell_slots"], {"1": {"used": 3, "max": 4},
                                               "2": {"used": 0, "max": 3}})

    def test_coin_is_the_coin_line_as_written(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            card = sync_display.build_cards(_campaign(
                tmp, {"mira.md": MIRA + "\n## Equipment & Inventory\n**Coin:** 14 gp 5 sp\n"}))[0]
        self.assertEqual(card["coin"], "14 gp 5 sp")

    def test_an_older_sheets_currency_line_counts_as_coin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            card = sync_display.build_cards(_campaign(
                tmp, {"mira.md": MIRA + "\n**Currency:** 3gp 0sp 7cp\n"}))[0]
        self.assertEqual(card["coin"], "3gp 0sp 7cp")

    def test_resources_are_the_resources_table_rows(self) -> None:
        sheet = MIRA + textwrap.dedent("""\

            ## Resources
            | Name | Used | Max |
            |------|------|-----|
            | Wild Shape | 1 | 2 |
            | Natural Recovery | | 1 |
            | | | |

            ## Backstory & Notes
            | Not | a | resource |
        """)
        with tempfile.TemporaryDirectory() as tmp:
            card = sync_display.build_cards(_campaign(tmp, {"mira.md": sheet}))[0]
        self.assertEqual(card["resources"], [
            {"name": "Wild Shape", "used": 1, "max": 2},
            {"name": "Natural Recovery", "used": 0, "max": 1},
        ])

    def test_a_resources_table_is_read_by_its_column_names(self) -> None:
        # A table kept before the template had one may count uses left, or
        # put Max first; reading it by position would show it inverted.
        sheet = MIRA + textwrap.dedent("""\

            ## Resources
            | Max | Name | Left |
            |-----|------|------|
            | 2 | Wild Shape | 2 |
            | 5 | Ki | 1 |
        """)
        with tempfile.TemporaryDirectory() as tmp:
            card = sync_display.build_cards(_campaign(tmp, {"mira.md": sheet}))[0]
        self.assertEqual(card["resources"], [
            {"name": "Wild Shape", "used": 0, "max": 2},
            {"name": "Ki", "used": 4, "max": 5},
        ])

    def test_a_resources_section_it_cannot_read_leaves_the_card_alone(self) -> None:
        for section in (
            "## Resources\n| Item | Qty |\n|---|---|\n| Rope | 1 |\n",      # no Max column
            "## Resources\nTwo uses of Wild Shape, one spent.\n",          # no table
            "## Resources & Contacts\n| Name | Used | Max |\n|---|---|---|\n| Guild | 1 | 2 |\n",
        ):
            with self.subTest(section=section.splitlines()[0]), \
                    tempfile.TemporaryDirectory() as tmp:
                card = sync_display.build_cards(
                    _campaign(tmp, {"mira.md": MIRA + "\n" + section}))[0]
                self.assertNotIn("resources", card)

    def test_inspiration_goes_on_the_card_only_when_the_sheet_records_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cards = sync_display.build_cards(_campaign(tmp, {
                "mira.md": MIRA + "- **Inspiration:** yes\n",
                "theo.md": MIRA.replace("# Mira", "# Theo") + "- **Inspiration:** no\n",
                "ula.md": MIRA.replace("# Mira", "# Ula"),
            }))
        self.assertEqual({c["name"]: c.get("inspiration") for c in cards},
                         {"Mira": True, "Theo": False, "Ula": None})
        self.assertNotIn("inspiration", cards[2])

    def test_what_the_sheet_does_not_record_stays_off_the_card(self) -> None:
        # A fresh sheet: XP not yet earned, no slots, coin or resources; a
        # hand-made one with no Temp HP line, so the display keeps its own.
        sheet = "# Ula\n- **XP:** / 300\n- **HP:** 9 / 9\n**Coin:**\n"
        with tempfile.TemporaryDirectory() as tmp:
            card = sync_display.build_cards(_campaign(tmp, {"ula.md": sheet}))[0]
        self.assertEqual(card, {"name": "Ula", "hp": {"current": 9, "max": 9}})


class _StubDisplay:
    """Stands in for the display on a spare port: answers /ping and records
    every POST."""

    def __init__(self) -> None:
        self.requests: list = []
        seen = self.requests

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(200 if self.path == "/ping" else 404)
                self.end_headers()
                self.wfile.write(b"ok")

            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append({"path": self.path,
                             "headers": {k.lower(): v for k, v in self.headers.items()},
                             "body": json.loads(body or b"null")})
                self.send_response(204)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class SyncCommandTest(unittest.TestCase):
    """The command as the DM runs it, against a stub display."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.runtime = self.root / ".runtime"
        self.runtime.mkdir()
        self.stub = _StubDisplay()
        self.addCleanup(self.stub.close)

    def sheets(self, **files: str) -> None:
        _campaign(str(self.root), {f"{k}.md": v for k, v in files.items()})

    def shown(self, *cards: dict) -> None:
        """The cards the display holds: it keeps them in stats.json."""
        (self.runtime / "stats.json").write_bytes(
            json.dumps({"players": list(cards)}).encode("utf-8"))

    def run_sync(self, *args: str) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("DND_", "CLAUDE_SKILL_DIR"))}
        env.update(DND_CAMPAIGN_ROOT=str(self.root), DND_RUNTIME_DIR=str(self.runtime),
                   DND_DISPLAY_PORT=str(self.stub.port))
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS / "sync_display.py"), "--campaign", "demo", *args],
            env=env, capture_output=True, timeout=60)
        proc.stdout = proc.stdout.decode("utf-8")
        proc.stderr = proc.stderr.decode("utf-8")
        return proc

    def test_a_dry_run_prints_what_is_out_of_step_and_sends_nothing(self) -> None:
        self.sheets(mira=MIRA)
        self.shown({"name": "Mira", "level": 4, "hp": {"current": 12, "max": 27, "temp": 0},
                    "xp": {"current": 2900, "next": 6500},
                    "hit_dice": {"die": "d8", "max": 4, "remaining": 2}})
        proc = self.run_sync("--from-sheet", "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Mira: HP 12/27 → 18/27", proc.stdout)
        self.assertIn("Mira: temp HP 0 → 3", proc.stdout)
        self.assertNotIn("XP", proc.stdout)          # in step: not listed
        self.assertEqual(self.stub.requests, [])

    def test_a_card_in_step_says_so_and_the_push_is_counted(self) -> None:
        self.sheets(mira=MIRA)
        self.shown({"name": "Mira", "level": 4, "hp": {"current": 18, "max": 27, "temp": 3},
                    "xp": {"current": 2900, "next": 6500},
                    "hit_dice": {"die": "d8", "max": 4, "remaining": 2}})
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.stdout.splitlines(),
                         ["Mira: matches the sheet", "Pushed 1 card from the sheets."])
        proc = self.run_sync("--from-sheet", "--dry-run")
        self.assertEqual(proc.stdout.splitlines(),
                         ["Mira: matches the sheet", "Dry run: nothing pushed."])

    def test_the_diff_names_every_value_out_of_step(self) -> None:
        self.sheets(mira=MIRA.replace("2900", "3100") + textwrap.dedent("""\
            - **Inspiration:** yes

            ## Spell Slots (if applicable)
            | Level | Total | Used |
            |-------|-------|------|
            | 1st | 4 | 3 |

            ## Resources
            | Name | Used | Max |
            |------|------|-----|
            | Wild Shape | 1 | 2 |

            ## Equipment & Inventory
            **Coin:** 14 gp
        """))
        self.shown({"name": "Mira", "level": 3, "hp": {"current": 18, "max": 27, "temp": 3},
                    "xp": {"current": 2900, "next": 6500},
                    "hit_dice": {"die": "d8", "max": 4, "remaining": 1},
                    "spell_slots": {"1": {"used": 1, "max": 4}, "2": {"used": 0, "max": 2}},
                    "coin": "10 gp", "inspiration": False,
                    "resources": [{"name": "Wild Shape", "used": 0, "max": 2},
                                  {"name": "Ki", "used": 1, "max": 5}]})
        proc = self.run_sync("--from-sheet", "--dry-run")
        self.assertEqual(proc.stdout.splitlines(), [
            "Mira: level 3 → 4",
            "Mira: XP 2900/6500 → 3100/6500",
            "Mira: hit dice 1/4 d8 → 2/4 d8",
            "Mira: Inspiration no → yes",
            "Mira: level 1 slots used 1/4 → 3/4",
            "Mira: level 2 slots used 0/2 → 0/0",
            "Mira: coin 10 gp → 14 gp",
            "Mira: Wild Shape used 0/2 → 1/2",
            "Mira: Ki used 1/5 → —",
            "Dry run: nothing pushed.",
        ])

    def test_the_sync_pushes_every_card_whole_to_the_displays_port(self) -> None:
        self.sheets(mira=MIRA + "**Coin:** 14 gp\n")
        self.shown({"name": "Mira", "race": "Elf", "hp": {"current": 18, "max": 27, "temp": 3}})
        (self.runtime / ".token").write_bytes(b"s3cret\n")
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.stub.requests), 1)
        sent = self.stub.requests[0]
        self.assertEqual(sent["path"], "/stats")
        self.assertEqual(sent["headers"].get("x-dnd-token"), "s3cret")
        # Absolute values for everything the sheet records, unchanged ones too;
        # no replace_players, so nothing else on the display is touched.
        self.assertEqual(sent["body"], {"players": [{
            "name": "Mira", "level": 4, "hp": {"current": 18, "max": 27, "temp": 3},
            "xp": {"current": 2900, "next": 6500},
            "hit_dice": {"die": "d8", "max": 4, "remaining": 2}, "coin": "14 gp"}]})

    def test_a_slot_level_the_sheet_no_longer_has_leaves_the_card(self) -> None:
        # The display merges spell_slots level by level, so a level missing
        # from the push would stay: it is pushed as no slots (max 0), which
        # the card doesn't draw.
        self.sheets(mira=MIRA + textwrap.dedent("""\
            ## Spell Slots (if applicable)
            | Level | Total | Used |
            |-------|-------|------|
            | 1st | 4 | 1 |
            | 3rd |  |  |
        """))
        self.shown({"name": "Mira", "level": 4, "hp": {"current": 18, "max": 27, "temp": 3},
                    "xp": {"current": 2900, "next": 6500},
                    "hit_dice": {"die": "d8", "max": 4, "remaining": 2},
                    "spell_slots": {"1": {"used": 1, "max": 4}, "3": {"used": 0, "max": 2}}})
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines()[0], "Mira: level 3 slots used 0/2 → 0/0")
        self.assertEqual(self.stub.requests[0]["body"]["players"][0]["spell_slots"],
                         {"1": {"used": 1, "max": 4}, "3": {"used": 0, "max": 0}})

    def test_a_sheet_whose_card_is_not_on_the_display_is_named_not_pushed(self) -> None:
        # Cards merge by exact name: pushing "Theo Varr" next to a card
        # called "Theo" would put a second card in the sidebar.
        self.sheets(mira=MIRA, theo=MIRA.replace("# Mira", "# Theo Varr"))
        self.shown({"name": "Mira"}, {"name": "Theo"})
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([c["name"] for c in self.stub.requests[0]["body"]["players"]], ["Mira"])
        self.assertIn("No card on the display named 'Theo Varr'", proc.stdout)

    def test_a_display_that_is_not_running_is_reported_not_a_traceback(self) -> None:
        self.sheets(mira=MIRA)
        self.shown({"name": "Mira"})
        self.stub.close()                       # nothing listens on its port now
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 1)
        self.assertIn(f"display not reachable on port {self.stub.port}", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_a_dry_run_with_no_display_running_is_reported_too(self) -> None:
        # stats.json outlives the display: diffing against it would report a
        # card the display no longer shows.
        self.sheets(mira=MIRA)
        self.shown({"name": "Mira", "hp": {"current": 12, "max": 27, "temp": 0}})
        self.stub.close()
        proc = self.run_sync("--from-sheet", "--dry-run")
        self.assertEqual(proc.returncode, 1)
        self.assertIn(f"display not reachable on port {self.stub.port}", proc.stderr)
        self.assertEqual(proc.stdout, "")

    def test_the_source_must_be_named(self) -> None:
        # --from-sheet is the only source today; naming it keeps the command
        # readable in the rules and leaves room for others.
        self.sheets(mira=MIRA)
        self.shown({"name": "Mira"})
        proc = self.run_sync()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--from-sheet", proc.stderr)
        self.assertEqual(self.stub.requests, [])

    def test_a_campaign_without_sheets_is_an_error_not_a_quiet_no_op(self) -> None:
        self.shown({"name": "Mira"})
        proc = self.run_sync("--from-sheet")       # "demo" has no characters/ here
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no character sheets", proc.stderr)
        self.assertEqual(self.stub.requests, [])


if __name__ == "__main__":
    unittest.main()
