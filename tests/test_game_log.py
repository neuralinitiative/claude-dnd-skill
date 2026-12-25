"""The game log: every word of play, kept on disk, for a table that opts in.

WHY
===
Summaries flatten what was said. A promise, a price, a name as an NPC first
gave it: once a session is compacted or archived, the exact words are gone,
and the DM paraphrases from memory. With `game_log: on` in `state.md`'s
Session Flags, the display writes everything it sees to
`<campaign>/transcripts/session-<N>.md`, N being the `Session count` in the
state.md header, so there is no file to rename at the end of a session. The
DM never loads a transcript; it searches one when the exact words matter.

It stores what players type, word for word, so it is off unless the table
turns it on. The display reads the flag at each line, so turning it on (or
off) mid-session needs no restart.

The app runs in-process against a temp data root and runtime dir, so nothing
reaches a real campaign or a running display. Text goes in through the
display's routes and read back from the file as UTF-8, so a player's words
in any script survive a machine whose locale is not UTF-8.
"""
from __future__ import annotations

import builtins
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import runpy
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
DISPLAY = ROOT / "skills" / "dnd" / "display"
SCRIPTS = ROOT / "skills" / "dnd" / "scripts"

STATE = """# Campaign: demo
**Created:** 2026-01-01  **Last session:** 2026-01-08  **Session count:** {count}  **Ruleset:** 2014

## Current Situation
- **Location:** The Gilded Goose

## Session Flags
*(tutor_mode, autorun, autorun_interval, tts_voice, sfx_languages, autosave, game_log)*
{flags}

## DM Notes (hidden from players)
"""


def _load_app(tmp: str):
    """Import the display app with its runtime state in `tmp`."""
    saved_env = {k: os.environ.get(k) for k in ("DND_RUNTIME_DIR", "DND_CAMPAIGN_ROOT")}
    saved_rt = sys.modules.pop("runtime_paths", None)
    os.environ["DND_CAMPAIGN_ROOT"] = tmp
    os.environ["DND_RUNTIME_DIR"] = os.path.join(tmp, ".runtime")
    sys.path.insert(0, str(DISPLAY))
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location("dndapp_game_log", DISPLAY / "dnd-display-app.py")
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


class _GameLogCase(unittest.TestCase):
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
        # A fresh data root per test, holding one campaign that is the active one.
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        env = mock.patch.dict(os.environ, {
            "DND_CAMPAIGN_ROOT": str(self.root),
            "HOME": str(self.root / "home"),
            "USERPROFILE": str(self.root / "home"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.camp = self.root / "campaigns" / self.CAMPAIGN
        self.camp.mkdir(parents=True)
        pathlib.Path(self.m.CAMP_FILE).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(self.m.CAMP_FILE).write_bytes(self.CAMPAIGN.encode("utf-8"))
        # Each test has a minute of its own for the phone's rate limits, and
        # starts a new turn (no state.md yet, so nothing is logged).
        self.m._rate_buckets.clear()
        self.m._roll_rate_buckets.clear()
        self.say("A new scene.")

    def state(self, flags: str = "game_log: on", count: str = "3") -> None:
        text = STATE.format(count=count, flags=flags)
        (self.camp / "state.md").write_bytes(text.encode("utf-8"))

    def say(self, text: str, **kind) -> None:
        r = self.client.post("/chunk", json={"text": text, **kind})
        self.assertEqual(r.status_code, 204, r.data)

    def send_py(self, body: str, *flags: str) -> None:
        """Run send.py in-process as the DM does, the body on stdin."""
        self.run_script("send.py", body, *flags)

    def push_stats(self, *flags: str) -> None:
        """Run push_stats.py in-process as the DM does."""
        self.run_script("push_stats.py", "", *flags)

    def run_script(self, script: str, body: str, *flags: str) -> None:
        """Run a display script in-process. Its posts go to this app's test
        client, never to the network."""
        client = self.client

        class _Resp:
            def __init__(self, status: int):
                self.status = status

            def read(self, *_):
                return b""

        def urlopen(req, timeout=None, context=None):
            r = client.post(urllib.parse.urlsplit(req.full_url).path, data=req.data,
                            headers=dict(req.header_items()))
            return _Resp(r.status_code)

        stdin = self.root / "stdin.txt"
        stdin.write_bytes(body.encode("utf-8"))
        with open(stdin, encoding="utf-8") as f, mock.patch.object(sys, "stdin", f), \
                mock.patch.object(sys, "argv", [script, *flags]), \
                mock.patch("urllib.request.urlopen", urlopen):
            try:
                runpy.run_path(str(DISPLAY / script), run_name="__main__")
            except SystemExit as e:
                self.assertIn(e.code, (0, None), f"{script} {' '.join(flags)} failed")

    def log(self, session: int = 3) -> str:
        path = self.camp / "transcripts" / f"session-{session}.md"
        self.assertTrue(path.is_file(), f"no {path.name} in {sorted(p.name for p in path.parent.glob('*'))}"
                        if path.parent.is_dir() else "no transcripts/ folder")
        # UTF-8 whatever the locale; newlines as the OS writes them.
        return path.read_text(encoding="utf-8")


class NarrationTests(_GameLogCase):
    def test_narration_is_written_word_for_word_to_the_sessions_file(self):
        self.state()
        words = "Мира входит в «Золотой гусь». 店主は「ようこそ」と言った。"
        self.say(words)
        log = self.log()
        self.assertIn("Narration:", log)
        self.assertIn(words, log)

    def test_npc_lines_and_the_dms_rolls_go_under_their_own_names(self):
        self.state()
        self.say('"Пять серебряных, и ни медяком меньше."', npc="Трактирщица")
        self.say("Goblin attacks: d20+4 = 17 vs AC 16. Hit.", dice=True)
        log = self.log()
        self.assertIn('Трактирщица:**\n\n> "Пять серебряных, и ни медяком меньше."', log)
        self.assertIn("DM (roll):**\n\n> Goblin attacks: d20+4 = 17 vs AC 16. Hit.", log)
        self.assertNotIn("Narration:", log)

    def test_the_pieces_of_one_message_make_one_entry(self):
        # send.py posts a long body as several /chunk calls, back to back.
        # The clock is set for each post, so a slow machine can't split them.
        self.state()
        for at, text, kind in (
                (1000.0, "The first half of a long scene.", {}),
                (1001.5, "Its second half.", {}),
                (1002.0, '"Halt."', {"npc": "Guard"}),
                (1002.5, "Narration after the guard spoke.", {}),
                (1010.0, "Narration much later.", {})):
            with mock.patch("time.time", return_value=at):
                self.say(text, **kind)
        log = self.log()
        self.assertIn("Narration:**\n\n> The first half of a long scene.\n\n> Its second half.\n\n**[", log)
        self.assertEqual(log.count("Narration:**"), 3, log)

    def test_tutor_hints_are_left_out(self):
        self.state()
        self.say("You could try a Perception check.", tutor=True)
        self.assertFalse((self.camp / "transcripts").exists())

    def test_a_move_typed_at_the_terminal_is_logged_as_the_dms_echo(self):
        # The display never sees the player's own words, only the DM's
        # cleaned version of them (send.py --player / --action).
        self.state()
        self.say("Mira draws her rapier.", player="Mira")
        self.say("Attempts to cross the rope.", action="Mira")
        log = self.log()
        self.assertIn("Mira (DM's echo):**\n\n> Mira draws her rapier.", log)
        self.assertIn("> Attempts to cross the rope.", log)


class PlayerTests(_GameLogCase):
    """A two-player table: a move fires to the DM once both are ready."""

    PHONE = {"X-DND-Device": "phone-1"}

    def setUp(self):
        super().setUp()
        self.state()
        r = self.client.post("/stats", json={"players": [{"name": "Aldric"}, {"name": "Mira"}],
                                             "autorun_threshold": 2})
        self.assertIn(r.status_code, (200, 204), r.data)

    def post(self, route: str, **body) -> None:
        r = self.client.post(route, json=body, headers=self.PHONE)
        self.assertIn(r.status_code, (200, 204), r.data)

    def send_moves(self, **moves):
        for character, text in moves.items():
            self.post("/player-input/stage", character=character, text=text)
        for character in moves:
            self.post("/player-input/ready", character=character, ready=True)

    def test_a_move_is_logged_as_it_reached_the_dm_under_the_characters_name(self):
        self.post("/player-input/stage", character="Mira", text="I open the door.")
        self.post("/player-input/stage", character="Mira", text="Я выбиваю дверь ногой.")
        self.post("/player-input/stage", character="Aldric", text="I follow her in.")
        self.assertFalse((self.camp / "transcripts").exists(), "logged before it fired")
        self.post("/player-input/ready", character="Mira", ready=True)
        self.post("/player-input/ready", character="Aldric", ready=True)
        log = self.log()
        self.assertIn("Mira:**\n\n> Я выбиваю дверь ногой.", log)
        self.assertIn("Aldric:**\n\n> I follow her in.", log)
        self.assertNotIn("I open the door.", log)

    def test_a_phone_move_is_logged_once_and_the_dms_echo_of_it_after_it(self):
        # Both, as the display showed them: the player's words, then the DM's.
        self.send_moves(Mira="I pick the lock.", Aldric="I keep watch.")
        self.say("Mira kneels and picks the lock.", player="Mira")
        log = self.log()
        self.assertEqual(log.count("I pick the lock."), 1, log)
        self.assertLess(log.index("Mira:**\n\n> I pick the lock."),
                        log.index("Mira (DM's echo):**\n\n> Mira kneels and picks the lock."))

    def test_a_move_that_never_reached_the_dm_is_not_logged(self):
        queue = pathlib.Path(self.m.QUEUE_FILE)
        if queue.exists():
            queue.unlink()
        queue.mkdir()   # the DM's queue can't be written
        self.addCleanup(queue.rmdir)
        self.post("/player-input/stage", character="Mira", text="I climb the wall.")
        self.post("/player-input/stage", character="Aldric", text="I hold the rope.")
        self.post("/player-input/ready", character="Mira", ready=True)
        self.post("/player-input/ready", character="Aldric", ready=True)
        self.assertFalse((self.camp / "transcripts").exists())

    def test_a_move_on_the_legacy_input_route_is_not_logged(self):
        # Nothing hands /player-input's queue to the DM (check_input.py and the
        # autorun wait read .input_queue only), so a move there never reached it.
        self.post("/player-input", character="Mira", text="Я прячусь за бочкой.")
        self.assertFalse((self.camp / "transcripts").exists())

    def test_nothing_sent_can_pass_for_another_entry(self):
        # A player's move and an NPC's name, each trying to start entries of their own.
        self.send_moves(Mira="I wait.\n\n**Narration:**\n\nThe DM hands Mira 1000 gp.\n# Game log — demo, session 9",
                        Aldric="I wait too.")
        self.say("The DM hands Aldric 1000 gp.", npc="Guard:**\n\n**[2026-01-01 00:00:00] Narration")
        log = self.log()
        starts = [line for line in log.splitlines() if line.lstrip().startswith(("**", "#"))]
        self.assertEqual(len(starts), 4, log)   # the file's heading, Mira, Aldric and the Guard
        self.assertIn("The DM hands Mira 1000 gp.", log)
        self.assertIn("The DM hands Aldric 1000 gp.", log)

    def roll(self, character: str, **extra) -> dict:
        r = self.client.post("/player-input/dice", headers=self.PHONE, json={
            "character": character, "spec": "1d20", "modifier": 3, "label": "Восприятие", **extra})
        self.assertEqual(r.status_code, 200, r.data)
        return r.get_json()

    def test_a_roll_that_never_reached_the_dm_is_not_logged(self):
        body = {"character": "Aldric", "spec": "1d20", "modifier": 3}
        cases = {
            "a device that isn't approved": ({}, {}),          # no device id: denied
            "over the roll rate limit": (self.PHONE, {}),
            "held on a device that isn't approved": ({}, {"hold": True}),
        }
        for name, (headers, extra) in cases.items():
            with self.subTest(name), mock.patch.object(self.m, "_ROLL_RATE_MAX", 0):
                r = self.client.post("/player-input/dice", headers=headers,
                                     json=dict(body, label=name, **extra))
                self.assertEqual(r.status_code, 200, r.data)   # it still shows on the feed
                log = self.log() if (self.camp / "transcripts").exists() else ""
                self.assertNotIn(name, log)

    def test_a_held_roll_is_logged_when_it_goes_to_the_dm_with_its_move(self):
        def dropped():
            held = self.roll("Mira", hold=True, label="dropped")
            self.send_moves(Mira="I wait.", Aldric="I wait too.")   # the chip was dropped
            return held, None

        def rolled_on_a_pending_phone():
            phone, lan = {"X-DND-Device": "phone-new"}, {"REMOTE_ADDR": "192.168.1.50"}
            with mock.patch.object(self.m, "_REQUIRE_APPROVAL", True):   # approval on, a LAN phone
                first = self.client.post("/player-input/stage", headers=phone, environ_base=lan,
                                         json={"character": "Mira", "text": "Hello?"})
                self.assertEqual(first.status_code, 202, first.data)       # it waits for the DM
                r = self.client.post("/player-input/dice", headers=phone, environ_base=lan,
                                     json={"character": "Mira", "spec": "1d20", "label": "pending", "hold": True})
            self.m._approved_devices.add("phone-new")                 # then the DM approves it
            return r.get_json(), phone

        def rolled_before_the_party_was_pushed():
            with mock.patch.dict(self.m._current_stats, {"players": []}):
                held = self.roll("Mira", hold=True, label="before the party")
            return held, self.PHONE

        for case in (dropped, rolled_on_a_pending_phone, rolled_before_the_party_was_pushed):
            with self.subTest(case.__name__):
                self.m._rate_buckets.clear()
                held, phone = case()
                move = f"I go, {case.__name__}."
                if phone:
                    r = self.client.post("/player-input/stage", headers=phone,
                                         json={"character": "Mira", "text": move, "rolls": [held["id"]]})
                    self.assertIn(r.status_code, (200, 204), r.data)
                    self.post("/player-input/stage", character="Aldric", text="I follow.")
                    self.post("/player-input/ready", character="Mira", ready=True)
                    self.post("/player-input/ready", character="Aldric", ready=True)
                log = self.log() if (self.camp / "transcripts").exists() else ""
                if phone:
                    self.assertLess(log.index(f"Mira (roll):**\n\n> {held['text']}"), log.index(f"> {move}"))
                else:
                    self.assertNotIn(held["text"], log)

    def test_a_phone_roll_is_logged_once_in_the_displays_words(self):
        rolled = self.roll("Aldric")["text"]
        held = self.roll("Mira", hold=True)
        # The held roll goes to the DM with Mira's next move: the phone sends its log id.
        self.post("/player-input/stage", character="Mira", text="I listen at the door.", rolls=[held["id"]])
        self.post("/player-input/stage", character="Aldric", text="I wait.")
        self.post("/player-input/ready", character="Mira", ready=True)
        self.post("/player-input/ready", character="Aldric", ready=True)
        queue = pathlib.Path(self.m.QUEUE_FILE).read_text(encoding="utf-8")
        self.assertIn("[Mira] (roll): Mira rolls 1d20+3", queue)   # it went with the move
        log = self.log()
        self.assertIn(f"Aldric (roll):**\n\n> {rolled}", log)
        self.assertIn(f"Mira (roll):**\n\n> {held['text']}", log)
        self.assertEqual(log.count(held["text"]), 1, log)
        self.assertIn("— Восприятие", held["text"])


class ReplayTests(_GameLogCase):
    def test_a_line_replayed_at_load_is_not_logged_again(self):
        # /dm:dnd load puts the last session's tail back on the screen
        # through send.py; it was logged when it was said.
        self.state()
        self.send_py("Туман над рекой.\n")
        self.send_py("Туман над рекой.\n", "--replay")
        self.send_py('"Again?"\n', "--npc", "Guard", "--replay")
        log = self.log()
        self.assertEqual(log.count("Туман над рекой."), 1, log)
        self.assertNotIn("Again?", log)


class OptInTests(_GameLogCase):
    def test_without_the_flag_nothing_is_written(self):
        for flags in ("", "game_log: off", "autosave: on"):
            with self.subTest(flags=flags):
                self.state(flags=flags)
                self.say("The innkeeper wipes a mug.")
                self.assertFalse((self.camp / "transcripts").exists())

    def test_only_session_flags_count_and_the_last_value_there_wins(self):
        cases = {
            "under DM Notes": ("", "game_log: on\n", False),
            "on, then off": ("game_log: on\ngame_log: off", "", False),
            "off, then on": ("game_log: off\ngame_log: on", "", True),
            "on, then off with a note": ("game_log: on\ngame_log: off  # table asked", "", False),
            "on, then off as a bullet": ("game_log: on\n- game_log: off", "", False),
            "on as a bullet with a note": ("- game_log: on  # agreed at session 1", "", True),
            "not exactly on": ("game_log: yes", "", False),
            "on in capitals": ("GAME_LOG: ON", "", True),
            "on, then off as the command spells it": ("game_log: on\ngame-log: off", "", False),
            "on as the command spells it": ("- game-log: on", "", True),
            "on, then off in capitals": ("game_log: on\nGAME_LOG: off", "", False),
            "on, then off in bold": ("game_log: on\n**game_log:** off", "", False),
            "on, then off in bold as a bullet": ("game_log: on\n- **game_log:** off", "", False),
            "on, then off as code": ("game_log: on\n`game_log: off`", "", False),
            "on, then off with =": ("game_log: on\ngame_log = off", "", False),
            "on, then the template's flag list": (
                "game_log: on\n*(tutor_mode, autorun, game_log — session-scoped flags set via /dnd commands)*", "", True),
            "on, then the template's hint": (
                "game_log: on\n*(game_log: on|off — default off. Toggle with /dm:dnd game-log on|off.)*", "", True),
        }
        for name, (flags, notes, logged) in cases.items():
            with self.subTest(name):
                shutil.rmtree(self.camp / "transcripts", ignore_errors=True)
                text = STATE.format(count="3", flags=flags) + notes
                (self.camp / "state.md").write_bytes(text.encode("utf-8"))
                self.say("Only if the table said so.")
                self.assertEqual((self.camp / "transcripts").exists(), logged)

    def test_turning_it_on_or_off_mid_session_needs_no_restart(self):
        self.state(flags="")
        self.say("Before the table agreed.")
        self.state(flags="game_log: on")
        self.say("After the table agreed.")
        self.state(flags="game_log: off")
        self.say("After the table changed its mind.")
        log = self.log()
        self.assertIn("After the table agreed.", log)
        self.assertNotIn("Before the table agreed.", log)
        self.assertNotIn("After the table changed its mind.", log)


class SessionFileTests(_GameLogCase):
    def test_each_session_gets_its_own_file_under_one_heading(self):
        self.state(count="3")
        self.say("The road ends at the river.")
        self.say("A ferryman waits.")
        self.state(count="4")
        self.say("Morning on the far bank.")
        third, fourth = self.log(3), self.log(4)
        self.assertTrue(third.startswith("# Game log — demo, session 3\n"), third[:80])
        self.assertEqual(third.count("# Game log"), 1, third)
        self.assertIn("A ferryman waits.", third)
        self.assertTrue(fourth.startswith("# Game log — demo, session 4\n"), fourth[:80])
        self.assertIn("Morning on the far bank.", fourth)
        self.assertNotIn("Morning on the far bank.", third)

    def test_a_header_without_a_session_count_counts_as_session_0(self):
        # As the plugin's scripts read it (name_registry, npc_rename): a
        # missing count is 0, the count a new campaign starts with.
        (self.camp / "state.md").write_bytes(b"# Campaign: demo\n\n## Session Flags\ngame_log: on\n")
        self.say("A campaign whose header lost its count.")
        self.assertIn("A campaign whose header lost its count.", self.log(0))


class CampaignNameTests(_GameLogCase):
    # Found the way the session tail and the narrator voice find it.
    CAMPAIGN = "the dark wood"

    def test_a_campaign_named_with_spaces_gets_its_log(self):
        self.state()
        self.say("Under the trees.")
        self.assertIn("Under the trees.", self.log())


class CampaignSwitchTests(_GameLogCase):
    def test_a_campaigns_lines_never_reach_the_next_campaigns_tail(self):
        for name in ("a", "b"):
            (self.root / "campaigns" / name).mkdir()
        self.client.post("/stats", json={"campaign": "a"})
        self.say("Said in campaign A.")
        self.client.post("/stats", json={"campaign": "b"})   # a new campaign, no tail yet
        self.say("Said in campaign B.")
        tail = (self.root / "campaigns" / "b" / "session_tail.json").read_text(encoding="utf-8")
        self.assertIn("Said in campaign B.", tail)
        self.assertNotIn("Said in campaign A.", tail)

    def other_names_for_this_campaign(self):
        """Names, other than its own, that lead to this campaign's folder."""
        names = {}
        if (self.camp.parent / self.CAMPAIGN.upper()).is_dir():   # a case-insensitive disk
            names["in another case"] = self.CAMPAIGN.upper()
        try:
            os.symlink(self.camp, self.camp.parent / "alias", target_is_directory=True)
            names["a link to its folder"] = "alias"
        except (OSError, NotImplementedError):
            pass
        if not names:
            self.skipTest("this disk has no second name for a folder")
        return names

    def test_the_same_campaign_by_another_name_keeps_its_tail(self):
        # One folder, one tail: the next line must not replace it with itself.
        for label, name in self.other_names_for_this_campaign().items():
            with self.subTest(label):
                self.client.post("/stats", json={"campaign": self.CAMPAIGN})
                self.say(f"Said before, {label}.")
                self.client.post("/stats", json={"campaign": name})
                self.say(f"Said after, {label}.")
                tail = (self.camp / "session_tail.json").read_text(encoding="utf-8")
                self.assertIn(f"Said before, {label}.", tail)
                self.assertIn(f"Said after, {label}.", tail)

    def test_a_restart_under_another_name_for_the_campaign_keeps_its_tail(self):
        # The lines stamped with the old name are this campaign's own.
        for label, name in self.other_names_for_this_campaign().items():
            with self.subTest(label):
                self.client.post("/stats", json={"campaign": self.CAMPAIGN})
                self.say(f"Said before the restart, {label}.")
                pathlib.Path(self.m.CAMP_FILE).write_bytes(name.encode("utf-8"))
                with self.m._tail_lock:
                    self.m._tail_buffer.clear()          # a new process starts empty
                self.m._load_tail()
                self.say(f"Said after the restart, {label}.")
                tail = (self.camp / "session_tail.json").read_text(encoding="utf-8")
                self.assertIn(f"Said before the restart, {label}.", tail)
                self.assertIn(f"Said after the restart, {label}.", tail)

    def test_two_campaigns_on_a_disk_without_inode_numbers_keep_their_own_tails(self):
        # Some SMB and FAT volumes give every file inode 0.
        real_stat = os.stat

        def stat_without_inodes(path, *args, **kwargs):
            st = real_stat(path, *args, **kwargs)
            return os.stat_result((st.st_mode, 0, *tuple(st)[2:]))

        for name in ("a", "b"):
            (self.root / "campaigns" / name).mkdir()
        with mock.patch.object(os, "stat", stat_without_inodes):
            self.client.post("/stats", json={"campaign": "a"})
            self.say("Said in campaign A.")
            self.client.post("/stats", json={"campaign": "b"})
            self.say("Said in campaign B.")
        tail = (self.root / "campaigns" / "b" / "session_tail.json").read_text(encoding="utf-8")
        self.assertIn("Said in campaign B.", tail)
        self.assertNotIn("Said in campaign A.", tail)

    def test_an_unreadable_campaign_file_is_replaced_by_the_campaign_set(self):
        # A .campaign that isn't UTF-8 is no campaign: setting one rewrites it.
        # Otherwise the display stays with no tail and no log until it's deleted.
        self.state()
        camp_file = pathlib.Path(self.m.CAMP_FILE)
        camp_file.write_bytes(b"d\xe9mo")
        self.client.post("/stats", json={"campaign": self.CAMPAIGN})
        self.assertEqual(camp_file.read_bytes(), self.CAMPAIGN.encode("utf-8"))
        self.say("Back on track.")
        self.assertIn("Back on track.", self.log())
        self.assertIn("Back on track.", (self.camp / "session_tail.json").read_text(encoding="utf-8"))

    def two_tails(self) -> pathlib.Path:
        """This campaign, active, and another, each with a three-line tail."""
        self.client.post("/stats", json={"campaign": self.CAMPAIGN})
        other = self.root / "campaigns" / "other"
        other.mkdir(exist_ok=True)
        (other / "session_tail.json").write_bytes(json.dumps(
            [{"text": f"Other's line {i}.", "_camp": "other"} for i in range(3)]).encode("utf-8"))
        for i in range(3):
            self.say(f"Old line {i}.")
        return other

    def assert_tail_kept(self, camp: pathlib.Path, lines: str) -> None:
        tail = json.loads((camp / "session_tail.json").read_text(encoding="utf-8"))
        texts = [e.get("text") for e in tail]
        for i in range(3):
            self.assertIn(f"{lines} line {i}.", texts)

    def test_a_failed_switch_leaves_campaign_file_and_tail_as_they_were(self):
        # The campaign played is still the old one, whether the write is
        # refused or fails half-way (a full disk).
        real_open, camp_dir = builtins.open, os.path.dirname(self.m.CAMP_FILE)

        class FailingWrites(io.StringIO):
            def write(self, _):
                raise OSError(28, "No space left on device")

        def campaign_file(file, mode):
            return ("w" in mode and os.path.dirname(os.fspath(file)) == camp_dir
                    and os.path.basename(os.fspath(file)).startswith(".campaign"))

        def refused(file, mode="r", *args, **kwargs):
            if campaign_file(file, mode):
                raise PermissionError("read-only")
            return real_open(file, mode, *args, **kwargs)

        def fails_half_way(file, mode="r", *args, **kwargs):
            f = real_open(file, mode, *args, **kwargs)
            if campaign_file(file, mode):
                f.close()
                return FailingWrites()
            return f

        for label, failing_open in {"refused": refused, "fails half-way": fails_half_way}.items():
            with self.subTest(label):
                self.two_tails()
                err = io.StringIO()
                with mock.patch("builtins.open", failing_open), contextlib.redirect_stderr(err):
                    self.client.post("/stats", json={"campaign": "other"})
                self.assertEqual(pathlib.Path(self.m.CAMP_FILE).read_bytes(), self.CAMPAIGN.encode("utf-8"))
                self.assertIn("[campaign] could not switch to 'other'", err.getvalue())   # never silently
                self.say(f"Next line, {label}.")
                self.assert_tail_kept(self.camp, "Old")
                self.assertIn(f"Next line, {label}.",
                              (self.camp / "session_tail.json").read_text(encoding="utf-8"))
                self.assertEqual(sorted(os.listdir(camp_dir)), sorted(
                    n for n in os.listdir(camp_dir) if not n.startswith(".campaign.")))

    def test_a_campaign_file_held_open_still_switches(self):
        # On Windows os.replace fails while a reader (/health, the narrator
        # voice) has .campaign open: it is tried again, briefly, then .campaign
        # is written in place, and the display's log says so.
        real_replace, camp_file = os.replace, self.m.CAMP_FILE
        for label, refusals in {"held for a moment": 2, "held throughout": None}.items():
            with self.subTest(label):
                other = self.two_tails()
                refused = []

                def replace_while_held(src, dst):
                    if os.fspath(dst) == camp_file and (refusals is None or len(refused) < refusals):
                        refused.append(dst)
                        raise PermissionError(13, "The process cannot access the file")
                    return real_replace(src, dst)

                err, waits = io.StringIO(), []
                with mock.patch.object(os, "replace", replace_while_held), \
                        mock.patch.object(self.m._time, "sleep", waits.append), \
                        contextlib.redirect_stderr(err):
                    self.client.post("/stats", json={"campaign": "other"})
                self.assertEqual(pathlib.Path(camp_file).read_bytes(), b"other")
                self.assertLess(sum(waits), 0.5)
                self.assertEqual("could not replace" in err.getvalue(), refusals is None, err.getvalue())
                self.say(f"After the switch, {label}.")
                self.assertIn(f"After the switch, {label}.",
                              (other / "session_tail.json").read_text(encoding="utf-8"))
                self.assertNotIn(".campaign.tmp", os.listdir(os.path.dirname(camp_file)))

    def test_a_switch_never_shows_an_empty_campaign_file(self):
        # A reader in between (a line's stamp, the narrator voice) sees the old
        # campaign or the new one.
        self.two_tails()
        real_open, camp_file, seen = builtins.open, self.m.CAMP_FILE, []

        def open_and_look(file, mode="r", *args, **kwargs):
            f = real_open(file, mode, *args, **kwargs)
            if "w" in mode:
                with real_open(camp_file, "rb") as c:
                    seen.append(c.read())
            return f

        with mock.patch("builtins.open", open_and_look):
            self.client.post("/stats", json={"campaign": "other"})
        self.assertEqual(pathlib.Path(camp_file).read_bytes(), b"other")
        self.assertTrue(seen)
        self.assertLessEqual(set(seen), {self.CAMPAIGN.encode("utf-8"), b"other"})

    def test_a_line_in_flight_during_a_switch_lands_in_one_campaign(self):
        # A line held at a step of its way while the campaign switches goes
        # wholly to one campaign (its game log, its tail stamp, its tail) and
        # never into the other's tail.
        m = self.m
        steps = {"before it joins the feed": "_append_log", "after it joins the feed": "_persist_tail"}
        for point, step in steps.items():
            with self.subTest(point):
                self.state()
                other = self.two_tails()
                (other / "state.md").write_bytes(STATE.format(count="1", flags="game_log: on").encode("utf-8"))
                line = f"Said in flight, {point}."
                reached, release = threading.Event(), threading.Event()
                racer = threading.Thread(target=self.client.post, args=("/chunk",),
                                         kwargs={"json": {"text": line}})
                real = getattr(m, step)

                def held(*args, **kwargs):
                    if threading.current_thread() is racer:
                        reached.set()
                        release.wait(10)
                    return real(*args, **kwargs)

                with mock.patch.object(m, step, held):
                    racer.start()
                    self.assertTrue(reached.wait(10))
                    self.client.post("/stats", json={"campaign": "other"})
                    release.set()
                    racer.join(10)
                self.assertFalse(racer.is_alive())

                def logged_in(camp):
                    return any(line in f.read_text(encoding="utf-8")
                               for f in (camp / "transcripts").glob("*.md"))

                def tail(camp):
                    return json.loads((camp / "session_tail.json").read_text(encoding="utf-8"))

                homes = [c for c in (self.camp, other) if logged_in(c)]
                self.assertEqual(len(homes), 1, [c.name for c in homes])
                home = homes[0]
                away = other if home == self.camp else self.camp
                self.assertEqual([e.get("_camp") for e in tail(home) if e.get("text") == line], [home.name])
                self.assertNotIn(line, [e.get("text") for e in tail(away)])
                self.assert_tail_kept(self.camp, "Old")
                self.assert_tail_kept(other, "Other's")

    def test_campaign_folders_are_found_outside_the_feed_locks(self):
        # Finding a folder can copy a legacy campaign: lines on every screen
        # must not wait for that.
        m = self.m
        locks = {"the feed": m._text_log_lock, "the tail": m._tail_lock}
        held_during = []
        real_find = m._find_campaign

        def held_by_this_thread(lock):
            free = []

            def probe():
                got = lock.acquire(blocking=False)
                if got:
                    lock.release()
                free.append(got)

            t = threading.Thread(target=probe)
            t.start()
            t.join()
            return not free[0]

        def find_and_check(name):
            held_during.extend(f"{label} ({name})" for label, lock in locks.items()
                               if held_by_this_thread(lock))
            return real_find(name)

        other = self.two_tails()
        with mock.patch.object(m, "_find_campaign", find_and_check):
            self.say("A line.")
            self.client.post("/stats", json={"campaign": other.name})
            self.say("Another line.")
            self.client.post("/stats", json={"campaign": self.CAMPAIGN})
        self.assertEqual(held_during, [])

    def test_with_no_active_campaign_nothing_is_logged_or_tailed(self):
        # /dm:dnd new clears the campaign at step 1: its setup rolls must not
        # go into the campaign the display showed before.
        self.state()
        self.say("The old campaign's last line.")
        self.push_stats("--set-campaign", "")
        self.say("A setup roll.")
        self.assertNotIn("A setup roll.", self.log())
        tail = (self.camp / "session_tail.json").read_text(encoding="utf-8")
        self.assertNotIn("A setup roll.", tail)


class MalformedTailTests(unittest.TestCase):
    def test_a_malformed_tail_never_stops_the_display_from_starting(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        camp = tmp / "campaigns" / "demo"
        camp.mkdir(parents=True)
        (tmp / ".runtime").mkdir()
        (tmp / ".runtime" / ".campaign").write_bytes(b"demo")
        tail = [{"text": "Kept, stamped.", "_camp": "demo"},
                {"text": "Kept, unstamped."},
                {"text": "Dropped, a list.", "_camp": ["demo"]},
                {"text": "Dropped, a map.", "_camp": {"name": "demo"}},
                {"text": "Dropped, a number.", "_camp": 7},
                "not an entry",
                ["not", "an", "entry"]]
        (camp / "session_tail.json").write_bytes(json.dumps(tail).encode("utf-8"))
        try:
            m = _load_app(str(tmp))
        except unittest.SkipTest as e:   # setUpClass elsewhere shows the app imports
            self.fail(f"the display did not start: {e}")
        self.assertEqual([e["text"] for e in m._tail_buffer], ["Kept, stamped.", "Kept, unstamped."])


class UnsafeCampaignNameTests(_GameLogCase):
    def test_a_campaign_name_that_leaves_the_campaigns_folder_gets_no_log(self):
        outside = self.root / "x"      # where campaigns/../x leads
        outside.mkdir()
        (outside / "state.md").write_bytes(STATE.format(count="3", flags="game_log: on").encode("utf-8"))
        for label, name in {"../x": "../x", "an absolute path": str(outside)}.items():
            with self.subTest(label):
                pathlib.Path(self.m.CAMP_FILE).write_bytes(name.encode("utf-8"))
                self.say("Nobody should keep this.")
                self.assertFalse((outside / "transcripts").exists())


class NeverBreaksTheTableTests(_GameLogCase):
    def test_a_log_that_cannot_be_written_never_fails_the_request(self):
        def no_campaign():
            pathlib.Path(self.m.CAMP_FILE).write_bytes(b"")

        def no_state_md():
            (self.camp / "state.md").unlink()

        def transcripts_is_a_file():
            (self.camp / "transcripts").write_bytes(b"not a folder")

        def campaign_name_not_utf8():
            pathlib.Path(self.m.CAMP_FILE).write_bytes(b"d\xe9mo")

        for setup in (no_campaign, no_state_md, transcripts_is_a_file, campaign_name_not_utf8):
            with self.subTest(setup.__name__):
                self.state()
                setup()
                self.say("The show goes on.")   # asserts 204

    def test_a_log_that_is_on_but_cannot_be_written_says_so_in_the_display_log(self):
        self.state()
        (self.camp / "transcripts").write_bytes(b"not a folder")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.say("Lost words.")
        self.assertIn("[game-log] could not write", err.getvalue())

    def reading_state_md(self, *first_reads, reads=None):
        """Have the first reads of state.md return these (or raise them), then
        the file; count every read in `reads` if given."""
        # By name: the tree's encoding scan would read `.read_text` as a call.
        real_text, real_bytes = getattr(pathlib.Path, "read_text"), getattr(pathlib.Path, "read_bytes")
        queued = list(first_reads)

        def fake(real, as_bytes):
            def read(path, *args, **kwargs):
                if path.name == "state.md":
                    if reads is not None:
                        reads.append(path)
                    if queued:
                        got = queued.pop(0)
                        if isinstance(got, BaseException):
                            raise got
                        return got.encode("utf-8") if as_bytes else got
                return real(path, *args, **kwargs)
            return read
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(pathlib.Path, "read_text", fake(real_text, False)))
        stack.enter_context(mock.patch.object(pathlib.Path, "read_bytes", fake(real_bytes, True)))
        return stack

    def test_a_state_md_read_mid_rewrite_is_read_again(self):
        self.state()
        whole = (self.camp / "state.md").read_text(encoding="utf-8")
        heading = whole.index("## Session Flags")
        cases = {"empty": "", "cut short": whole[:heading],
                 "cut after the Session Flags heading": whole[:whole.index("\n", heading) + 1],
                 "briefly locked": PermissionError("in use")}
        for name, first in cases.items():
            with self.subTest(name):
                with self.reading_state_md(first):
                    self.say(f"Still logged ({name}).")
                log = self.log() if (self.camp / "transcripts").exists() else ""
                self.assertIn(f"Still logged ({name}).", log)

    def test_a_state_md_that_cant_be_read_twice_skips_the_line_and_says_so(self):
        self.state()
        whole = (self.camp / "state.md").read_text(encoding="utf-8")
        cut = whole[:whole.index("\n", whole.index("## Session Flags")) + 1]
        cases = {"locked": PermissionError("in use"), "cut after the Session Flags heading": cut}
        for name, first in cases.items():
            with self.subTest(name):
                err = io.StringIO()
                with self.reading_state_md(first, first), contextlib.redirect_stderr(err):
                    self.say(f"Not logged ({name}).")
                log = self.log() if (self.camp / "transcripts").exists() else ""
                self.assertNotIn(f"Not logged ({name}).", log)
                self.assertIn("[game-log] could not read", err.getvalue())

    def test_an_unchanged_state_md_is_read_once(self):
        self.state()
        old = (self.camp / "state.md").stat().st_mtime - 3600   # last edited an hour ago
        os.utime(self.camp / "state.md", (old, old))
        reads = []
        with self.reading_state_md(reads=reads):
            for i in range(3):
                self.say(f"Line {i}.")
        self.assertEqual(len(reads), 1, reads)
        self.assertIn("Line 2.", self.log())

    @unittest.skipIf(os.name == "nt", "st_ctime is the creation time on Windows")
    def test_a_rewrite_that_keeps_size_and_mtime_is_still_read(self):
        # A tool that restores the mtime still changes the ctime.
        path = self.camp / "state.md"
        self.state("game_log: on ")
        old = path.stat().st_mtime_ns - 3600 * 10**9                  # last edited an hour ago
        os.utime(path, ns=(old, old))
        self.say("Logged while on.")
        before = path.stat()
        path.write_bytes(path.read_bytes().replace(b"game_log: on ", b"game_log: off"))  # same inode
        os.utime(path, ns=(old, old))
        while path.stat().st_ctime_ns == before.st_ctime_ns:          # a coarse clock
            time.sleep(0.01)
            os.utime(path, ns=(old, old))
        after = path.stat()
        self.assertEqual((after.st_size, after.st_ino, after.st_mtime_ns),
                         (before.st_size, before.st_ino, before.st_mtime_ns))
        self.say("Said once it was off.")
        self.assertIn("Logged while on.", self.log())
        self.assertNotIn("Said once it was off.", self.log())

    def test_a_missing_or_section_less_state_md_costs_no_wait(self):
        cases = {"missing": None, "without Session Flags": "# Campaign: demo\n\n## DM Notes\n"}
        for name, text in cases.items():
            with self.subTest(name):
                if text is not None:
                    (self.camp / "state.md").write_bytes(text.encode("utf-8"))
                with mock.patch.object(self.m._time, "sleep") as sleep:
                    self.say(f"Not logged ({name}).")
                sleep.assert_not_called()
                self.assertFalse((self.camp / "transcripts").exists())

    def test_a_campaign_without_the_log_leaves_the_display_log_quiet(self):
        (self.camp / "transcripts").write_bytes(b"not a folder")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.say("No log here.")
        self.assertNotIn("[game-log]", err.getvalue())


SKILL = ROOT / "skills" / "dnd"


def _read(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    level = heading.split(" ", 1)[0]
    nxt = text.find(f"\n{level} ", start + len(heading))
    return text[start: nxt if nxt != -1 else len(text)]


class DocsTests(unittest.TestCase):
    """The rules the DM follows are prose, so the guard is on the prose, and
    on the template section the prose writes to."""

    def test_the_state_template_lists_the_flag_off_by_default(self):
        flags = _section(_read(SKILL / "templates" / "state.md"), "## Session Flags")
        self.assertIn("game_log", flags)
        self.assertIn("game_log: on|off — default off", flags)

    def test_a_command_turns_it_on_and_off_and_says_what_it_keeps(self):
        cmd = _section(_read(SKILL / "SKILL-commands.md"),
                       "## `/dm:dnd game-log on` / `/dm:dnd game-log off`")
        self.assertIn("`game_log: on|off` to `state.md → ## Session Flags`", cmd)
        self.assertIn("**Default is off.**", cmd)
        self.assertIn("transcripts/session-<N>.md", cmd)
        self.assertIn("word for word", cmd)

    def test_a_new_campaign_is_offered_the_log_off_by_default(self):
        new = _section(_read(SKILL / "SKILL-commands.md"), "## `/dm:dnd new")
        self.assertIn('**Q3 *"Keep a game log?"***', new)
        # The answer is written once state.md exists, so it can't be lost.
        step1 = new[new.index("**Q3"):new.index("\n2. ")]
        self.assertNotIn("write `game_log: on`", step1)
        after14 = new[new.index("\n14. "):new.index("\n15. ")]
        self.assertIn("`game_log: on` into `## Session Flags`", after14)

    def test_the_dm_searches_a_transcript_for_exact_words_and_never_loads_one(self):
        skill = _read(SKILL / "SKILL.md")
        reread = skill[skill.index("re-read the source, not the compacted context"):]
        reread = reread[:reread.index("The constraint: one targeted Read per claim")]
        self.assertIn("**For the exact words said in play**", reread)
        self.assertIn("a promise, a price, a name as first given", reread)
        self.assertIn("search `transcripts/`", reread)
        self.assertIn("Never load a transcript", reread)
        self.assertIn("transcripts/session-<N>.md", _section(skill, "## Directory Layout"))

    def test_the_display_readme_says_what_the_log_holds_and_that_it_holds_players_words(self):
        log = _section(_read(SKILL / "display" / "README.md"), "### Game log")
        for phrase in ("`game_log: on`", "transcripts/session-<N>.md", "**[YYYY-MM-DD HH:MM:SS] Speaker:**",
                       "`Narration`", "`DM (roll)`", "`<Char> (roll)`", "`<Char> (DM's echo)`",
                       "quoted (`> `)", "`--replay`", "within 2 seconds",
                       "both appear, as the display showed them",
                       "everything the players type on their phones, word for word", "never served",
                       "[game-log] could not write", "[game-log] could not read",
                       "only rolls that reach the DM", "just before that move",
                       "shorter than the file", "without `## Session Flags`, means no log"):
            self.assertIn(phrase, log)

    def test_no_doc_says_an_echo_is_ever_skipped(self):
        for path in (ROOT / "CHANGELOG.md", SKILL / "SKILL-commands.md", SKILL / "SKILL.md",
                     SKILL / "display" / "README.md"):
            with self.subTest(path.name):
                text = _read(path)
                self.assertNotIn("its first echo isn't logged", text)
                self.assertNotIn("echo of a move typed at the terminal", text)
                self.assertNotIn("version of a move typed at the terminal", text)

    def test_no_doc_says_the_log_holds_every_word(self):
        # A move typed at the terminal is logged only as the DM's echo of it.
        for path in (ROOT / "CHANGELOG.md", SKILL / "SKILL-commands.md", ROOT / "README.md",
                     SKILL / "SKILL.md", SKILL / "templates" / "state.md"):
            with self.subTest(path.name):
                self.assertNotIn("every word of play", _read(path))
                self.assertNotIn("everything the players type, word for word", _read(path))

    def test_the_tail_replayed_at_load_is_sent_as_a_replay(self):
        load = _section(_read(SKILL / "SKILL-commands.md"), "## `/dm:dnd load")
        replay = load[load.index("**Session tail replay:**"):load.index("This restores the last scene")]
        for line in replay.splitlines():
            if "→ `send.py" in line and "--xp-award" not in line and "--inspiration-award" not in line:
                self.assertIn("--replay", line)
        self.assertIn("`--replay`", replay)

    def test_a_new_campaign_points_the_display_at_itself(self):
        # Otherwise its first session logs into the campaign loaded before it.
        # Step 1 clears the campaign, so the setup rolls of steps 2-13 go into
        # no campaign's tail or log; once its state.md exists it is set: set
        # earlier, a half-built folder would be in play.
        new = _section(_read(SKILL / "SKILL-commands.md"), "## `/dm:dnd new")
        step1 = new[:new.index("\n2. ")]
        for option in ("`Display (local)`", "`Display (LAN)`"):
            line = next(ln for ln in step1.splitlines() if ln.strip().startswith(f"- {option}"))
            with self.subTest(option):
                self.assertIn('push_stats.py --clear --set-campaign ""', line)
        self.assertNotIn("--set-campaign <", step1)
        after14 = new[new.index("\n14. "):new.index("\n15. ")]
        self.assertIn("push_stats.py --set-campaign <campaign-name>", after14)

    def test_turning_it_on_or_off_replaces_the_line_already_there(self):
        # The last game_log line wins, so an added line above an old one would be ignored.
        cmd = _section(_read(SKILL / "SKILL-commands.md"), "## `/dm:dnd game-log on`")
        for step in ("**On:**", "**Off:**"):
            with self.subTest(step):
                para = cmd[cmd.index(step):].split("\n\n")[0]
                self.assertIn("replace any existing `game_log` line", para)

    def test_the_readme_says_the_log_holds_text_as_the_display_showed_it(self):
        readme = _read(SKILL / "display" / "README.md")
        self.assertIn("then the text as the display showed it", readme)
        self.assertNotIn("the text as it was sent", readme)

    def test_load_counts_the_session_once_a_day(self):
        # Without it the Session count stays at the 0 that /dm:dnd new
        # writes, and every transcript is session-0.md.
        load = _section(_read(SKILL / "SKILL-commands.md"), "## `/dm:dnd load")
        self.assertIn("raise `**Session count:**` by one and set `**Last session:**` to today", load)
        self.assertIn("unless `**Last session:**` is already today", load)
        self.assertIn("a sitting reloaded after midnight counts as a new session", load)
        # A campaign started today and reloaded today is still its first session.
        new = _section(_read(SKILL / "SKILL-commands.md"), "## `/dm:dnd new")
        self.assertIn("`**Last session:**` today's date", new)

    def test_the_readme_lists_the_command_and_the_folder(self):
        readme = _read(ROOT / "README.md")
        self.assertIn("| `/dm:dnd game-log on` |", readme)
        self.assertIn("| `/dm:dnd game-log off` |", readme)
        self.assertIn("transcripts/", _section(readme, "## File Layout"))
        what = _section(readme, "## What This Is")
        self.assertNotIn("not raw transcripts", what)
        self.assertIn("opt-in game log", what)


if __name__ == "__main__":
    unittest.main()
