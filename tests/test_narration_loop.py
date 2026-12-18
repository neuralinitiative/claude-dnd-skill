"""The DM's repeated phrases are quoted back at the start of the next turn.

A model shown its own recent replies re-describes the same scene: the same
gesture, the same smell, the same NPC line, reply after reply. A general
"don't repeat yourself" does little, so display/narration_loop.py finds the
exact phrases in the display's log and check_input.py and autorun_wait.py
hand them to the DM as a `[[...]]` directive.

The scripts run in-process against a scratch runtime dir (DND_RUNTIME_DIR),
so nothing reaches a real campaign or a running display.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import runpy
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

DISPLAY = Path(__file__).resolve().parent.parent / "skills" / "dnd" / "display"
if str(DISPLAY) not in sys.path:
    sys.path.insert(0, str(DISPLAY))
_spec = importlib.util.spec_from_file_location("narration_loop_under_test", DISPLAY / "narration_loop.py")
loop = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(loop)

APRON = "The novice stands by the door, nervously twisting the edge of her apron"
INCENSE = "the smell of incense and rot hangs over the chapel like a held breath"


def turn(player: str, *narration: str, npc: str | None = None, camp: str = "c") -> list[dict]:
    out = [{"player": "Aldric", "text": player, "_camp": camp}]
    out += [{"text": t, "_camp": camp} for t in narration]
    if npc:
        out.append({"npc": "Priest", "text": npc, "_camp": camp})
    return out


class PhraseTests(unittest.TestCase):
    def test_a_description_repeated_in_two_of_three_replies_is_quoted(self):
        replies = [f"{APRON}. The priest waits.", "You cross the nave.", f"{APRON}, and you ask again."]
        got = loop.repeated_phrases(replies)
        self.assertEqual(len(got), 1, got)
        self.assertIn("nervously twisting the edge of her apron", got[0])

    def test_once_is_not_a_loop(self):
        self.assertEqual(loop.repeated_phrases([APRON, "You cross the nave.", "The bell rings."]), [])

    def test_any_language(self):
        ru = "Послушница у двери нервно теребит край своего фартука и смотрит в пол"
        self.assertTrue(loop.repeated_phrases([ru, "Вы идёте дальше.", ru]))

    def test_a_shared_proper_name_alone_is_not_a_loop(self):
        name = "the Temple of the Hearth"
        self.assertEqual(loop.repeated_phrases([f"You reach {name}.", "Rain.", f"Back at {name} again."]), [])

    def test_a_run_of_short_words_is_not_a_description(self):
        filler = "and then on the other side of the way"
        self.assertEqual(loop.repeated_phrases([filler, "Rain.", filler]), [])

    def test_only_the_last_three_replies_count(self):
        self.assertEqual(loop.repeated_phrases([APRON, APRON, "a", "b", "c"]), [])


class LogTests(unittest.TestCase):
    def test_replies_split_at_the_players_lines_and_keep_npc_lines(self):
        log = turn("I knock.", "The door opens.", npc="Welcome, child.") + turn("I enter.", "Dust.")
        self.assertEqual(loop.dm_replies(log), ["The door opens. Welcome, child.", "Dust."])

    def test_rolls_and_feed_cards_are_not_narration(self):
        log = turn("I look.", "A hall.") + [{"dice": True, "text": "Aldric rolls 1d20: [14] = 14"},
                                            {"xp_award": {"amount": 50}, "text": "+50 XP"}]
        self.assertEqual(loop.dm_replies(log), ["A hall."])

    def test_another_campaigns_lines_are_skipped(self):
        log = turn("I look.", INCENSE, camp="old") + turn("I look.", "A hall.", camp="c")
        self.assertEqual(loop.dm_replies(log, "c"), ["A hall."])

    def test_the_directive_from_the_log_on_disk(self):
        log = (turn("I pray.", INCENSE) + turn("I wait.", "Nothing stirs.")
               + turn("I pray again.", f"Still {INCENSE}."))
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "text_log.json").write_text(json.dumps(log), encoding="utf-8")
            (Path(td) / ".campaign").write_text("c", encoding="utf-8")
            d = loop.directive(str(Path(td) / "text_log.json"), str(Path(td) / ".campaign"))
        self.assertTrue(d.startswith("[[Your last replies repeated these lines"), d)
        self.assertIn("incense and rot hangs over the chapel", d)
        self.assertTrue(d.endswith("]]") and "\n" not in d, "one line, like the other directives")

    def test_no_log_no_directive(self):
        self.assertEqual(loop.directive("/nonexistent/text_log.json", "/nonexistent/.campaign"), "")


class HandOverTests(unittest.TestCase):
    """Run the real scripts against a scratch runtime dir with a looping log."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = Path(self._tmp.name)
        log = (turn("I pray.", INCENSE) + turn("I wait.", "Nothing stirs.")
               + turn("I pray again.", f"Still {INCENSE}."))
        (self.d / "text_log.json").write_text(json.dumps(log), encoding="utf-8")
        (self.d / ".campaign").write_text("c", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def run_script(self, name: str, on_sleep=None) -> str:
        out = io.StringIO()
        saved = {m: sys.modules.pop(m, None) for m in ("runtime_paths", "narration_loop")}
        try:
            with mock.patch.dict(os.environ, {"DND_RUNTIME_DIR": str(self.d)}), \
                    mock.patch("urllib.request.urlopen", side_effect=OSError("no display")), \
                    mock.patch("subprocess.run"), \
                    mock.patch("time.sleep", side_effect=on_sleep), \
                    contextlib.redirect_stdout(out):
                try:
                    runpy.run_path(str(DISPLAY / name), run_name="__main__")
                except SystemExit:
                    pass
        finally:
            for m, mod in saved.items():
                sys.modules.pop(m, None)
                if mod is not None:
                    sys.modules[m] = mod
        return out.getvalue()

    def test_check_input_quotes_it_with_no_queued_move(self):
        out = self.run_script("check_input.py")
        self.assertTrue(out.startswith("[[Your last replies repeated these lines"), out)

    def test_autorun_wait_quotes_it_before_the_move(self):
        def a_move_arrives(_s):
            (self.d / ".input_queue").write_text("[Aldric]: I open the door.", encoding="utf-8")
        out = self.run_script("autorun_wait.py", a_move_arrives)
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("[[Your last replies repeated"), out)
        self.assertEqual(lines[-1], "[Aldric]: I open the door.")

    def test_a_clean_log_adds_nothing(self):
        (self.d / "text_log.json").write_text(json.dumps(turn("I look.", "A hall.")), encoding="utf-8")
        self.assertEqual(self.run_script("check_input.py"), "")

    def test_a_broken_log_never_costs_the_turn(self):
        (self.d / "text_log.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(self.run_script("check_input.py"), "")


class SkillRuleTest(unittest.TestCase):
    def test_the_dm_is_told_what_the_directive_means(self):
        skill = (DISPLAY.parent / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("[[Your last replies repeated these lines almost word for word: …]]", skill)
        self.assertIn("do not reword them", skill)


if __name__ == "__main__":
    unittest.main()
