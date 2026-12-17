"""DM narration that names a model or says "professional" reaches the display.

WHY
===
The display drops lines it takes for Claude CLI chrome. Its model/plan rule
searched the whole line for Sonnet, Haiku, Opus, Professional or "Claude Code",
so ordinary narration -- "She is a professional", "an octopus", "recites a
sonnet" -- vanished without a trace. A real DM line was lost this way.

The control is the chrome the rule exists for: the CLI's banner and its
model/plan rows must still be dropped, or the fix has simply switched the
filter off.

Everything goes through the public path: narration is POSTed to /chunk the way
send.py sends it, and read back from the replay a browser gets on /stream.
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
DISPLAY = ROOT / "skills" / "dnd" / "display"
MARKER = "The fire settles into embers."


def _load_app(tmp: str):
    """Import the display app with its runtime state in `tmp`."""
    saved_env = {k: os.environ.get(k) for k in ("DND_RUNTIME_DIR", "DND_CAMPAIGN_ROOT")}
    saved_rt = sys.modules.pop("runtime_paths", None)
    os.environ["DND_CAMPAIGN_ROOT"] = tmp
    os.environ["DND_RUNTIME_DIR"] = os.path.join(tmp, ".runtime")
    sys.path.insert(0, str(DISPLAY))
    sys.path.insert(0, str(ROOT / "skills" / "dnd" / "scripts"))
    try:
        spec = importlib.util.spec_from_file_location("dndapp_chrome", DISPLAY / "dnd-display-app.py")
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


class NarrationReachesTheDisplay(unittest.TestCase):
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
        self.assertEqual(self.client.post("/clear").status_code, 204)

    def _narrate(self, text: str) -> None:
        r = self.client.post("/chunk", data=json.dumps({"text": text}),
                             content_type="application/json")
        self.assertIn(r.status_code, (200, 204), r.data)

    def _replayed(self) -> str:
        """The narration a browser that connects now is shown."""
        self._narrate(MARKER)          # so the replay is never empty
        resp = self.client.get("/stream")
        try:
            for raw in resp.response:
                line = raw.decode("utf-8") if isinstance(raw, bytes) else raw
                if not line.startswith("data: "):
                    continue
                event = json.loads(line[len("data: "):])
                if "replay_batch" in event:
                    return "\n".join(e.get("text", "") for e in event["replay_batch"])
        finally:
            resp.close()
        self.fail("/stream sent no replay")

    def test_narration_calling_someone_a_professional_is_shown(self):
        line = "She is a professional, and it shows."
        self._narrate(line)
        self.assertIn(line, self._replayed())

    # As the Claude CLI prints them: the banner beside its block logo, the
    # boxed welcome panel, model and plan rows, raw model ids.
    CLI_HEADER_ROWS = (
        "Sonnet 4.6",
        "Sonnet 4.5 · Claude Max",
        "Opus 4 · Claude Max",
        "Opus 4.1 (1M context) · Claude Pro",
        "Sonnet 4.6 │ Professional",
        "Claude 3.5 Sonnet",
        "Claude Code v2.0.14",
        "claude-opus-4-1-20250805",
        "claude-3-5-sonnet-20241022",
        "Model: claude-sonnet-4-5-20250929",
        "Model: Default (Opus 4.5)",
        "claude-sonnet-4-5-20250929[1m]",
        "claude-opus-4-1@20250805",
        "us.anthropic.claude-sonnet-4-5-20250929-v1:0 · API Usage Billing",
        "anthropic/claude-sonnet-4.5",
        " ▐▛███▜▌   Claude Code v2.0.14",
        "▝▜█████▛▘  Sonnet 4.5 · Claude Max",
        "╭─── Claude Code v2.0.50 ─────────────╮",
        "│   Opus 4.5 · API Usage Billing   │",
        "│   Opus 4.5 · Claude Max     │ Run /init to create a CLAUDE.md file │",
        "│ ✻ Welcome to Claude Code!                         │",
    )

    def test_list_rows_and_titles_that_start_with_a_plan_or_model_word_are_shown(self):
        lines = (
            "Professional · 2 gp/day",
            "Professional | 5 gp",
            "Professional",
            "Claude Max",
            "Haiku 3 · Winter",
            "Haiku 3",
            "Sonnet 2 · Of the Tide",
            "Welcome to Claude Code, traveller: the tavern is that way.",
        )
        for line in lines:
            self._narrate(line)
        shown = self._replayed().splitlines()
        for line in lines:
            self.assertIn(line, shown)

    def test_cli_model_and_plan_rows_are_still_dropped(self):
        self._narrate("\n".join(self.CLI_HEADER_ROWS))
        self.assertEqual(self._replayed(), MARKER)

    def test_a_word_that_contains_a_model_name_is_shown(self):
        line = "An octopus clings to the hull."
        self._narrate(line)
        self.assertIn(line, self._replayed())

    def test_a_sentence_that_uses_a_model_name_as_a_word_is_shown(self):
        line = "The bard recites a sonnet about the drowned king."
        self._narrate(line)
        self.assertIn(line, self._replayed())

    def test_a_sentence_that_starts_like_a_model_row_is_shown(self):
        line = "Sonnet 18 is the only poem he knows by heart."
        self._narrate(line)
        self.assertIn(line, self._replayed())

    def test_prose_naming_models_and_plans_is_shown(self):
        lines = (
            "Opus, the innkeeper's cat, sleeps by the fire.",
            "Her magnum opus hangs above the bar.",
            "A haiku is carved into the lintel.",
            "The professional killers of the Claude Max guild wait outside.",
            "Sonnet",
        )
        for line in lines:
            self._narrate(line)
        shown = self._replayed()
        for line in lines:
            self.assertIn(line, shown)


if __name__ == "__main__":
    unittest.main()
