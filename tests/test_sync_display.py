"""The display's cards are checked against the character sheets.

WHY
===
Every number on a card has two copies: the sheet and the display. They are
written by separate calls, and the display's are deltas (`--slot-use`,
`--inventory-add`, `--hp`) that nothing ever reconciles. One missed delta, or a
context compaction that loses track of which went out, and the two disagree:
HP, XP, slots, coin, class-feature uses. Either can be the stale one; after a
compaction it is often the sheet, so pushing the sheet over the card would put
a wounded caster back at full HP.

`scripts/sync_display.py --from-sheet` reads each sheet with
`session_recap.parse_character_sheet()`, fills in what a card doesn't have
yet, lists each value card and sheet hold differently without pushing it, and
pushes the sheet's value for the fields `--take` names.

The script runs as the DM runs it, as a process, against a display on a spare
port set through DND_DISPLAY_PORT, never a real one: a stub that records what
is posted, or the real display app, whose cards show what the table would see.
"""
from __future__ import annotations

import http.server
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from unittest import mock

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

    @staticmethod
    def _slots_row(label: str, total: str = "4", used: str = "1") -> dict:
        sheet = MIRA + ("\n## Spell Slots\n| Level | Total | Used |\n|---|---|---|\n"
                        f"| {label} | {total} | {used} |\n")
        with tempfile.TemporaryDirectory() as tmp:
            return sync_display.build_cards(_campaign(tmp, {"mira.md": sheet}))[0]

    def test_a_slot_rows_label_is_read_as_its_level(self) -> None:
        for label in ("1st", "1st level", "1st Level", "1st-level", "Level 1", "Lvl 1", "1",
                      "First", "First level"):
            with self.subTest(label=label):
                card = self._slots_row(label)
                self.assertEqual(card["spell_slots"], {"1": {"used": 1, "max": 4}})
                self.assertNotIn("spell_slot_labels_unread", card)

    def test_pact_slots_are_their_own_kind(self) -> None:
        for label, level in (("Pact", None), ("Pact Magic", None), ("Warlock", None),
                             ("Pact (3rd)", "3"), ("Pact Magic, 3rd level", "3"),
                             ("Warlock 3rd", "3"), ("Pact slots (level 3)", "3")):
            with self.subTest(label=label):
                slot = {"used": 1, "max": 2, "label": label, **({"level": level} if level else {})}
                self.assertEqual(self._slots_row(label, "2")["spell_slots"], {"pact": slot})

    def test_a_label_it_cannot_read_is_named_and_its_row_skipped(self) -> None:
        for label in ("Cantrips", "10th", "Mystic Arcanum", "0", "1st/2nd"):
            with self.subTest(label=label):
                card = self._slots_row(label)
                self.assertNotIn("spell_slots", card)
                self.assertEqual(card["spell_slot_labels_unread"], [label])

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

    def test_a_count_written_as_n_of_m_is_n_of_a_maximum_of_m(self) -> None:
        # "2/3" in a Left cell is two uses left of three, not a full counter.
        for table in ("| Name | Left | Max |\n|---|---|---|\n| Ki | 2/3 | 3 |\n| Rage | 1/2 | |\n",
                      "| Name | Left |\n|---|---|\n| Ki | 2/3 |\n| Rage | 1 / 2 |\n",
                      "| Name | Used |\n|---|---|\n| Ki | 1/3 |\n| Rage | 1/2 |\n"):
            with self.subTest(table=table.splitlines()[0]), tempfile.TemporaryDirectory() as tmp:
                card = sync_display.build_cards(
                    _campaign(tmp, {"mira.md": MIRA + "\n## Resources\n" + table}))[0]
                self.assertEqual(card["resources"], [{"name": "Ki", "used": 1, "max": 3},
                                                     {"name": "Rage", "used": 1, "max": 2}])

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
    """Stands in for the display on a spare port: answers GET /stats with
    `cards` (or with `body`, as sent) and records every POST."""

    def __init__(self) -> None:
        self.requests: list = []
        self.cards: list = []
        self.body: bytes | None = None
        seen, stub = self.requests, self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                if self.path != "/stats" or stub.cards is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = stub.body if stub.body is not None else \
                    json.dumps({"players": stub.cards}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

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
        """The cards the display holds."""
        self.stub.cards = list(cards)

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

    def test_a_card_in_step_says_so_and_nothing_is_pushed(self) -> None:
        self.sheets(mira=MIRA)
        self.shown({"name": "Mira", "level": 4, "hp": {"current": 18, "max": 27, "temp": 3},
                    "xp": {"current": 2900, "next": 6500},
                    "hit_dice": {"die": "d8", "max": 4, "remaining": 2}})
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines(),
                         ["Mira: matches the sheet", "No differences: every card matches its sheet."])
        self.assertEqual(self.stub.requests, [])

    def test_every_value_out_of_step_is_listed_and_none_is_pushed(self) -> None:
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
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), [
            "Mira:level — card 3, sheet 4",
            "Mira:xp — card 2900/6500, sheet 3100/6500",
            "Mira:hit-dice — card 1/4 d8, sheet 2/4 d8",
            "Mira:inspiration — card no, sheet yes",
            "Mira:slots-1 — card 1/4 used, sheet 3/4 used",
            "Mira:slots-2 — card 0/2 used, sheet none",
            "Mira:coin — card 10 gp, sheet 14 gp",
            "Mira:Wild Shape — card 0/2 used, sheet 1/2 used",
            "Mira:Ki — card 1/5 used, sheet none",
            "9 differences not pushed. Settle each from what happened in play: "
            "--take NAME:FIELD, as listed, pushes the sheet's value; where the card "
            "is right, fix the sheet.",
        ])
        self.assertEqual(self.stub.requests, [])

    def test_a_push_goes_to_the_displays_port_with_its_token(self) -> None:
        self.sheets(mira=MIRA + "**Coin:** 14 gp\n")
        self.shown({"name": "Mira", "race": "Elf", "level": 4,
                    "hp": {"current": 18, "max": 27, "temp": 3},
                    "xp": {"current": 2900, "next": 6500},
                    "hit_dice": {"die": "d8", "max": 4, "remaining": 2}})
        (self.runtime / ".token").write_bytes(b"s3cret\n")
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.stub.requests), 1)
        sent = self.stub.requests[0]
        self.assertEqual(sent["path"], "/stats")
        self.assertEqual(sent["headers"].get("x-dnd-token"), "s3cret")
        # Only what the card lacked; no replace_players, so nothing else on
        # the display is touched.
        self.assertEqual(sent["body"], {"players": [{"name": "Mira", "coin": "14 gp"}]})

    def test_a_sheet_whose_card_is_not_on_the_display_is_named_not_pushed(self) -> None:
        # Cards merge by exact name: pushing "Theo Varr" next to a card
        # called "Theo" would put a second card in the sidebar.
        self.sheets(mira=MIRA, theo=MIRA.replace("# Mira", "# Theo Varr"))
        self.shown({"name": "Mira"}, {"name": "Theo", "hp": {"current": 9, "max": 27, "temp": 0},
                                      "coin": "3 gp"})
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([c["name"] for c in self.stub.requests[0]["body"]["players"]], ["Mira"])
        self.assertIn("No card on the display named 'Theo Varr'", proc.stdout)
        # The card under another name shows its values, to settle against
        # the sheet before it is replaced.
        self.assertIn("Card 'Theo' has no sheet by that name: hp 9/27, temp-hp 0, coin 3 gp",
                      proc.stdout.splitlines())
        # Not every card is in step: one sheet has none.
        self.assertNotIn("every card matches", proc.stdout)

    def test_a_display_that_is_not_running_is_reported_not_a_traceback(self) -> None:
        self.sheets(mira=MIRA)
        self.shown({"name": "Mira", "hp": {"current": 12, "max": 27, "temp": 0}})
        self.stub.close()                       # nothing listens on its port now
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 1)
        self.assertIn(f"display not reachable on port {self.stub.port}", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(proc.stdout, "")

    def test_cards_it_cannot_read_are_an_error_not_a_match(self) -> None:
        self.sheets(mira=MIRA)
        for body, why in ((b"<html>Internal Server Error</html>", "can't read the cards"),
                          (b'{"players": "Mira"}', "can't read the cards"),
                          (None, "doesn't answer GET /stats")):
            with self.subTest(body=body):
                if body is None:
                    self.stub.cards = None          # a display from before GET /stats
                else:
                    self.stub.body = body
                proc = self.run_sync("--from-sheet")
                self.assertEqual(proc.returncode, 1)
                self.assertIn(why, proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertNotIn("matches", proc.stdout)
                self.assertEqual(self.stub.requests, [])
                self.stub.body = None

    def test_a_lone_card_under_another_name_shows_its_values(self) -> None:
        # One PC, whose card has a shorter name: the DM settles that card's
        # values against the sheet before replacing it, so they are printed.
        self.sheets(mira=MIRA.replace("# Mira", "# Mira Vale"))
        self.shown({"name": "Mira", "hp": {"current": 9, "max": 27, "temp": 0}, "coin": "3 gp"})
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Card 'Mira' has no sheet by that name: hp 9/27, temp-hp 0, coin 3 gp",
                      proc.stdout.splitlines())
        self.assertEqual(self.stub.requests, [])

    def test_no_card_for_any_sheet_is_an_error_not_a_match(self) -> None:
        self.sheets(mira=MIRA, theo=MIRA.replace("# Mira", "# Theo Varr"))
        for shown in ([{"name": "Ula"}], []):
            with self.subTest(shown=shown):
                self.shown(*shown)
                proc = self.run_sync("--from-sheet")
                self.assertEqual(proc.returncode, 1)
                self.assertIn("no card on the display has a sheet's name", proc.stderr)
                self.assertIn("Sheets: Mira, Theo Varr", proc.stderr)
                self.assertNotIn("matches", proc.stdout)
                self.assertEqual(self.stub.requests, [])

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


#: A wizard's sheet last written at full strength: after a fight it is the
#: stale copy, and the card the right one.
FULL_SHEET = textwrap.dedent("""\
    # Mira
    ## Identity
    - **Race:** Elf | **Class:** Wizard | **Level:** 5 | **Background:** Sage
    - **Alignment:** NG | **XP:** 6500 / 14000

    ## Combat Stats
    - **HP:** 27 / 27 | **Temp HP:** 0
    - **Hit Dice:** 5d6 (remaining: 5)

    ## Spell Slots (if applicable)
    | Level | Total | Used |
    |-------|-------|------|
    | 1st | 4 | 0 |
    | 2nd | 3 | 0 |
    | 3rd | 2 | 0 |
""")

#: The same wizard as the display shows her mid-session: wounded, with temp HP
#: from a spell and slots spent.
WOUNDED_CARD = {
    "name": "Mira", "level": 5, "hp": {"current": 9, "max": 27, "temp": 5},
    "xp": {"current": 6500, "next": 14000},
    "hit_dice": {"die": "d6", "max": 5, "remaining": 3},
    "spell_slots": {"1": {"used": 3, "max": 4}, "2": {"used": 2, "max": 3},
                    "3": {"used": 0, "max": 2}},
    "conditions": ["poisoned"],
}


class StaleSheetTest(unittest.TestCase):
    """After a compaction the sheet is the copy most likely to be stale. The
    sync runs against the real display app on a spare port: what the card
    shows afterwards is what the table sees."""

    def setUp(self) -> None:
        sys.path.insert(0, str(REPO / "tests"))
        from chrome_harness import AppServer, load_display_app

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.runtime = self.root / ".runtime"
        env = mock.patch.dict(os.environ, {"DND_CAMPAIGN_ROOT": str(self.root),
                                           "DND_RUNTIME_DIR": str(self.runtime)})
        env.start()
        self.addCleanup(env.stop)
        self.app = load_display_app(self.runtime)
        self.server = AppServer(self.app.app)
        self.addCleanup(self.server.close)
        self.port = self.server.base.rsplit(":", 1)[1]

    def show(self, *cards: dict) -> None:
        r = self.app.app.test_client().post("/stats", json={"replace_players": True,
                                                            "players": list(cards)})
        self.assertIn(r.status_code, (200, 204), r.data)

    def card(self, name: str) -> dict:
        """The card as the display holds it."""
        data = json.loads((self.runtime / "stats.json").read_text(encoding="utf-8"))
        return next(p for p in data["players"] if p["name"] == name)

    def run_sync(self, *args: str, runtime: pathlib.Path | None = None) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("DND_", "CLAUDE_SKILL_DIR"))}
        env.update(DND_CAMPAIGN_ROOT=str(self.root), DND_RUNTIME_DIR=str(runtime or self.runtime),
                   DND_DISPLAY_PORT=self.port)
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS / "sync_display.py"), "--campaign", "demo", *args],
            env=env, capture_output=True, timeout=60)
        proc.stdout = proc.stdout.decode("utf-8")
        proc.stderr = proc.stderr.decode("utf-8")
        return proc

    def test_a_stale_sheet_leaves_a_wounded_casters_card_alone(self) -> None:
        _campaign(str(self.root), {"mira.md": FULL_SHEET})
        self.show(WOUNDED_CARD)
        before = self.card("Mira")
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.card("Mira"), before)
        # Each difference is listed with both values, under the name that
        # takes it from the sheet.
        for line in ("Mira:hp — card 9/27, sheet 27/27",
                     "Mira:temp-hp — card 5, sheet 0",
                     "Mira:hit-dice — card 3/5 d6, sheet 5/5 d6",
                     "Mira:slots-1 — card 3/4 used, sheet 0/4 used",
                     "Mira:slots-2 — card 2/3 used, sheet 0/3 used"):
            self.assertIn(line, proc.stdout.splitlines())
        self.assertNotIn("slots-3", proc.stdout)      # the same on both

    def test_taking_a_field_from_the_sheet_pushes_that_field_only(self) -> None:
        _campaign(str(self.root), {"mira.md": FULL_SHEET})
        self.show(WOUNDED_CARD)
        before = self.card("Mira")
        proc = self.run_sync("--from-sheet", "--take", "Mira:hp")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        after = self.card("Mira")
        self.assertEqual(after["hp"], {"current": 27, "max": 27, "temp": 5})
        self.assertEqual({k: v for k, v in after.items() if k != "hp"},
                         {k: v for k, v in before.items() if k != "hp"})
        self.assertIn("Mira:hp — card 9/27 → sheet 27/27, pushed", proc.stdout.splitlines())
        # The others are still listed, still not pushed.
        self.assertIn("Mira:temp-hp — card 5, sheet 0", proc.stdout.splitlines())

    def test_the_templates_temp_hp_line_never_zeroes_live_temp_hp(self) -> None:
        # A sheet made from the template says `**Temp HP:** 0` until someone
        # edits it; temp HP from a spell lives on the card meanwhile.
        template = (REPO / "skills" / "dnd" / "templates" / "character-sheet.md").read_text(
            encoding="utf-8")
        self.assertIn("**Temp HP:** 0", template)
        sheet = template.replace("# <Name>", "# Mira").replace(
            "**HP:** current / max", "**HP:** 20 / 27")
        _campaign(str(self.root), {"mira.md": sheet})
        self.show({"name": "Mira", "hp": {"current": 12, "max": 27, "temp": 7}})
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.card("Mira")["hp"], {"current": 12, "max": 27, "temp": 7})
        self.assertIn("Mira:temp-hp — card 7, sheet 0", proc.stdout.splitlines())
        # Taking HP from the sheet leaves temp HP alone.
        proc = self.run_sync("--from-sheet", "--take", "Mira:hp")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.card("Mira")["hp"], {"current": 20, "max": 27, "temp": 7})
        self.assertIn("Mira:temp-hp — card 7, sheet 0", proc.stdout.splitlines())

    def test_what_the_card_does_not_have_yet_is_filled_in_from_the_sheet(self) -> None:
        _campaign(str(self.root), {"mira.md": FULL_SHEET + textwrap.dedent("""\

            ## Resources
            | Name | Used | Max |
            |------|------|-----|
            | Arcane Recovery | 0 | 1 |

            **Coin:** 14 gp
        """)})
        # A card pushed by deltas only: HP, and one slot level.
        self.show({"name": "Mira", "hp": {"current": 9, "max": 27},
                   "spell_slots": {"1": {"used": 3, "max": 4}}})
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.card("Mira"), {
            "name": "Mira", "level": 5, "hp": {"current": 9, "max": 27, "temp": 0},
            "xp": {"current": 6500, "next": 14000},
            "hit_dice": {"die": "d6", "max": 5, "remaining": 5},
            "spell_slots": {"1": {"used": 3, "max": 4}, "2": {"used": 0, "max": 3},
                            "3": {"used": 0, "max": 2}},
            "coin": "14 gp", "resources": [{"name": "Arcane Recovery", "used": 0, "max": 1}]})
        lines = proc.stdout.splitlines()
        for line in ("Mira:level — filled in from the sheet: 5",
                     "Mira:slots-2 — filled in from the sheet: 0/3 used",
                     "Mira:coin — filled in from the sheet: 14 gp",
                     "Mira:Arcane Recovery — filled in from the sheet: 0/1 used",
                     "Mira:hp — card 9/27, sheet 27/27",
                     "Mira:slots-1 — card 3/4 used, sheet 0/4 used"):
            self.assertIn(line, lines)

    def test_a_slot_level_or_counter_the_sheet_does_not_have_is_a_difference(self) -> None:
        _campaign(str(self.root), {"mira.md": FULL_SHEET.replace("| 3rd | 2 | 0 |", "| 3rd | | |")
                                   + "\n## Resources\n| Name | Used | Max |\n|---|---|---|\n"
                                     "| Arcane Recovery | 0 | 1 |\n"})
        resources = [{"name": "Ki", "used": 1, "max": 5},
                     {"name": "Arcane Recovery", "used": 0, "max": 1}]
        self.show({**WOUNDED_CARD, "resources": resources})
        proc = self.run_sync("--from-sheet")
        self.assertEqual(self.card("Mira")["spell_slots"]["3"], {"used": 0, "max": 2})
        self.assertEqual(self.card("Mira")["resources"], resources)
        self.assertIn("Mira:slots-3 — card 0/2 used, sheet none", proc.stdout.splitlines())
        self.assertIn("Mira:Ki — card 1/5 used, sheet none", proc.stdout.splitlines())
        # Taken from the sheet, they leave the card: the display merges slots
        # level by level, so the level goes as no slots (max 0), which the
        # card doesn't draw.
        proc = self.run_sync("--from-sheet", "--take", "Mira:slots-3", "Mira:Ki")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.card("Mira")["spell_slots"]["3"], {"used": 0, "max": 0})
        self.assertEqual(self.card("Mira")["resources"],
                         [{"name": "Arcane Recovery", "used": 0, "max": 1}])
        # Settled: the next run has nothing left to say about them.
        proc = self.run_sync("--from-sheet")
        self.assertNotIn("slots-3", proc.stdout)
        self.assertNotIn("Ki", proc.stdout)

    def test_a_take_that_names_no_difference_pushes_nothing(self) -> None:
        # A typo must not pass for a settled difference, and the run it was
        # meant for pushes nothing until it is fixed.
        _campaign(str(self.root), {"mira.md": FULL_SHEET + "**Coin:** 14 gp\n"})
        self.show(WOUNDED_CARD)
        before = self.card("Mira")
        for take in (["Mira:hpp"], ["Mira:hp", "Theo:hp"], ["hp"], ["Mira:xp"]):
            with self.subTest(take=take):
                proc = self.run_sync("--from-sheet", "--take", *take)
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(self.card("Mira"), before)
                self.assertIn("nothing pushed", proc.stderr)
                self.assertIn(take[-1], proc.stderr)
        self.assertIn("Mira:hp, Mira:temp-hp, Mira:hit-dice, Mira:slots-1, Mira:slots-2",
                      proc.stderr)

    def test_a_slot_cell_it_cannot_read_leaves_that_level_as_the_card_has_it(self) -> None:
        sheet = (FULL_SHEET.replace("| 2nd | 3 | 0 |", "| 2nd | 3 | two |")
                 .replace("| 3rd | 2 | 0 |", "| 3rd | 2 (+1) | 0 |"))
        _campaign(str(self.root), {"mira.md": sheet})
        self.show(WOUNDED_CARD)
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.card("Mira")["spell_slots"], WOUNDED_CARD["spell_slots"])
        lines = proc.stdout.splitlines()
        self.assertIn('Mira:slots-2 — the sheet\'s Used cell "two" can\'t be read; '
                      "the card keeps 2/3 used", lines)
        self.assertIn('Mira:slots-3 — the sheet\'s Total cell "2 (+1)" can\'t be read; '
                      "the card keeps 0/2 used", lines)
        self.assertIn("Mira:slots-1 — card 3/4 used, sheet 0/4 used", lines)
        # Not a difference to settle: there is no sheet value to take.
        proc = self.run_sync("--from-sheet", "--take", "Mira:slots-2")
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(self.card("Mira")["spell_slots"], WOUNDED_CARD["spell_slots"])

    def test_a_blank_left_cell_is_unknown_never_full(self) -> None:
        _campaign(str(self.root), {"mira.md": FULL_SHEET + textwrap.dedent("""\

            ## Resources
            | Name | Left | Max |
            |------|------|-----|
            | Arcane Recovery | | 1 |
            | Portent | 1/2 | |
        """)})
        resources = [{"name": "Arcane Recovery", "used": 1, "max": 1},
                     {"name": "Portent", "used": 0, "max": 2}]
        self.show({**WOUNDED_CARD, "resources": resources})
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.card("Mira")["resources"], resources)
        lines = proc.stdout.splitlines()
        self.assertIn("Mira:Arcane Recovery — the sheet's Left cell is blank; "
                      "the card keeps 1/1 used", lines)
        self.assertIn("Mira:Portent — card 0/2 used, sheet 1/2 used", lines)

    def test_a_counter_named_in_another_case_is_the_cards_counter(self) -> None:
        _campaign(str(self.root), {"mira.md": FULL_SHEET + "\n## Resources\n| Name | Used | Max |\n"
                                   "|---|---|---|\n| Arcane Recovery | 0 | 1 |\n"})
        self.show({**WOUNDED_CARD, "resources": [{"name": "arcane recovery", "used": 1, "max": 1}]})
        before = self.card("Mira")
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.card("Mira"), before)
        # Listed under the sheet's name for it.
        self.assertIn("Mira:Arcane Recovery — card 1/1 used, sheet 0/1 used", proc.stdout.splitlines())
        self.assertNotIn("filled in", proc.stdout)
        self.assertNotIn("sheet none", proc.stdout)
        # Taken, the card has the sheet's counter, once.
        proc = self.run_sync("--from-sheet", "--take", "Mira:arcane recovery")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.card("Mira")["resources"],
                         [{"name": "Arcane Recovery", "used": 0, "max": 1}])

    def test_hit_dice_without_a_die_are_the_cards_hit_dice(self) -> None:
        _campaign(str(self.root), {"mira.md": FULL_SHEET})
        self.show({**WOUNDED_CARD, "hit_dice": {"max": 5, "remaining": 3}})
        before = self.card("Mira")
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.card("Mira"), before)
        self.assertIn("Mira:hit-dice — card 3/5, sheet 5/5 d6", proc.stdout.splitlines())
        self.assertNotIn("filled in", proc.stdout)

    def test_coin_is_compared_by_amount_and_an_untouched_zero_fills_nothing(self) -> None:
        for on_card, line, says in (
                (None, "**Currency:** 0gp 0sp 0cp", None),
                ("0 gp", "**Currency:** 0gp 0sp 0cp", None),
                ("14 gp 5 sp", "**Coin:** 14gp, 5sp", None),
                ("12 gp", "**Currency:** 0gp 0sp 0cp", "Mira:coin — card 12 gp, sheet 0gp 0sp 0cp")):
            with self.subTest(card=on_card, sheet=line):
                shutil.rmtree(self.root / "campaigns", ignore_errors=True)
                _campaign(str(self.root), {"mira.md": FULL_SHEET + line + "\n"})
                card = dict(WOUNDED_CARD, **({"coin": on_card} if on_card else {}))
                self.show(card)
                proc = self.run_sync("--from-sheet")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self.card("Mira"), card)
                coin_lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("Mira:coin")]
                self.assertEqual(coin_lines, [says] if says else [])

    def test_pact_slots_are_checked_where_the_card_shows_them(self) -> None:
        # A warlock's card holds pact slots under their level, as
        # `--slot-use 3` spends them, or under "pact".
        warlock = FULL_SHEET.split("## Spell Slots")[0] + (
            "## Spell Slots\n| Level | Total | Used |\n|---|---|---|\n| {label} | 2 | 0 |\n")
        for label, on_card in (("Pact (3rd)", "3"), ("Pact", "3"), ("Pact Magic", "pact")):
            with self.subTest(label=label, card=on_card):
                shutil.rmtree(self.root / "campaigns", ignore_errors=True)
                _campaign(str(self.root), {"mira.md": warlock.format(label=label)})
                self.show({**WOUNDED_CARD, "spell_slots": {on_card: {"used": 1, "max": 2}}})
                before = self.card("Mira")
                proc = self.run_sync("--from-sheet")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self.card("Mira"), before)
                slot_lines = [ln for ln in proc.stdout.splitlines() if ":slots-" in ln]
                self.assertEqual(slot_lines, [f"Mira:slots-{on_card} — card 1/2 used, sheet 0/2 used"])
                proc = self.run_sync("--from-sheet", "--take", f"Mira:slots-{on_card}")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self.card("Mira")["spell_slots"], {on_card: {"used": 0, "max": 2}})

    def test_pact_slots_with_a_level_fill_in_at_that_level(self) -> None:
        _campaign(str(self.root), {"mira.md": FULL_SHEET.split("## Spell Slots")[0] + (
            "## Spell Slots\n| Level | Total | Used |\n|---|---|---|\n| Pact (3rd) | 2 | 1 |\n")})
        self.show({k: v for k, v in WOUNDED_CARD.items() if k != "spell_slots"})
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Mira:slots-3 — filled in from the sheet: 1/2 used", proc.stdout.splitlines())
        self.assertEqual(self.card("Mira")["spell_slots"], {"3": {"used": 1, "max": 2}})

    def test_a_pact_row_without_a_level_never_fills_a_row_no_slot_use_can_spend(self) -> None:
        # `--slot-use` takes a level number: a row under "pact" would stay full.
        _campaign(str(self.root), {"mira.md": FULL_SHEET.split("## Spell Slots")[0] + (
            "## Spell Slots\n| Level | Total | Used |\n|---|---|---|\n| Pact Magic | 2 | 0 |\n")})
        card = {k: v for k, v in WOUNDED_CARD.items() if k != "spell_slots"}
        self.show(card)
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.card("Mira"), card)
        self.assertNotIn("filled in", proc.stdout)
        self.assertIn('Mira: the sheet\'s Spell Slots row "Pact Magic" names no slot level; skipped',
                      proc.stdout.splitlines())

    def test_a_pact_row_that_could_be_more_than_one_card_level_is_not_checked(self) -> None:
        _campaign(str(self.root), {"mira.md": FULL_SHEET.split("## Spell Slots")[0] + (
            "## Spell Slots\n| Level | Total | Used |\n|---|---|---|\n| Pact | 2 | 0 |\n")})
        self.show(WOUNDED_CARD)
        before = self.card("Mira")
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.card("Mira"), before)
        self.assertNotIn("sheet none", proc.stdout)
        self.assertNotIn("filled in", proc.stdout)
        self.assertIn("Mira:slots-1 — the sheet's Pact row names no slot level, and the card "
                      "has more than one it could be; the card keeps 3/4 used", proc.stdout.splitlines())

    def test_a_slot_row_label_it_cannot_read_is_named_and_nothing_is_filled_or_removed(self) -> None:
        _campaign(str(self.root), {"mira.md": FULL_SHEET.replace("| 2nd | 3 | 0 |", "| Cantrips | 3 | 0 |")
                                   .replace("| 3rd | 2 | 0 |", "| 3rd level | 2 | 0 |")})
        self.show(WOUNDED_CARD)
        before = self.card("Mira")
        proc = self.run_sync("--from-sheet")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.card("Mira"), before)
        lines = proc.stdout.splitlines()
        self.assertIn('Mira: the sheet\'s Spell Slots row "Cantrips" names no slot level; skipped', lines)
        self.assertIn("Mira:slots-1 — card 3/4 used, sheet 0/4 used", lines)
        # It could be the row for the card's 2nd level: that level isn't
        # called missing, and taking it can't remove it.
        self.assertNotIn("slots-2", proc.stdout)
        self.assertNotIn("slots-3", proc.stdout)        # "3rd level" is the 3rd, same on both
        self.assertEqual(self.run_sync("--from-sheet", "--take", "Mira:slots-2").returncode, 2)
        self.assertEqual(self.card("Mira"), before)

    def test_the_cards_come_from_the_display_it_pushes_to(self) -> None:
        # The runtime folder's stats.json can be another display's (a second
        # one on its own port): filling from it would write this sheet's
        # numbers over a card that has them already.
        _campaign(str(self.root), {"mira.md": FULL_SHEET})
        self.show(WOUNDED_CARD)
        before = self.card("Mira")
        other = self.root / "other-display"
        other.mkdir()
        (other / "stats.json").write_bytes(json.dumps({"players": [{"name": "Mira"}]}).encode("utf-8"))
        proc = self.run_sync("--from-sheet", runtime=other)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.card("Mira"), before)
        self.assertIn("Mira:hp — card 9/27, sheet 27/27", proc.stdout.splitlines())


class DisplayStatsRouteTest(unittest.TestCase):
    """The display answers GET /stats with the cards it holds, so the sync
    reads them from the display it pushes to."""

    def setUp(self) -> None:
        sys.path.insert(0, str(REPO / "tests"))
        from chrome_harness import load_display_app

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.app = load_display_app(pathlib.Path(tmp.name) / ".runtime")
        self.client = self.app.app.test_client()

    def test_the_display_answers_with_the_cards_it_holds(self) -> None:
        self.client.post("/stats", json={"replace_players": True, "players": [WOUNDED_CARD]})
        r = self.client.get("/stats")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["players"], [WOUNDED_CARD])

    def test_on_the_lan_it_takes_the_token(self) -> None:
        # The same rule as every other route that shows a sheet's numbers.
        with mock.patch.object(self.app, "_lan_token", "s3cret"):
            self.assertEqual(self.client.get("/stats").status_code, 403)
            r = self.client.get("/stats", headers={"X-DND-Token": "s3cret"})
            self.assertEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main()
