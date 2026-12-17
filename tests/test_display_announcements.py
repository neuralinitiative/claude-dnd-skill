"""calendar.py posts the new date to the display; tracker.py posts nothing.

Both scripts sent one-line announcements with
`subprocess.Popen(..., capture_output=True, timeout=3)`. Popen accepts neither
keyword, so every call raised TypeError before send.py started, and a bare
`except Exception` swallowed it: nothing ever reached the display.

calendar.py's date line now goes out. tracker.py's announcements are removed
instead: the DM tracks enemies with tracker.py too, so they would post an
enemy's conditions and concentration to the players' feed, and its effect
lines would repeat what the DM already posts with `send.py --effect-start` /
`--effect-end`. Its condition push to the sidebar (push_stats.py) stays.

The scripts find send.py through `paths.display_dir()`, which follows
CLAUDE_SKILL_DIR. Each test points it at a skill folder of its own whose
display/ holds stand-ins for send.py and push_stats.py: they log their
arguments and stdin and never open a socket. setUp checks that the scripts
resolve to the stand-ins before any test runs one, so no test here can post
to a running display.
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "skills" / "dnd" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import paths  # noqa: E402

CAMP = "announce"
MONTHS = "Frostfall,Deepwinter,Thawmonth,Seedtime,Bloomtide,Highsun,Harvestmoon,Duskfall"

# A stand-in for a display script: logs one JSON line, then behaves as told.
STUB = """\
import json, os, sys, time
body = sys.stdin.buffer.read().decode("utf-8") if {read_stdin} else ""
log = os.path.join(os.path.dirname(os.path.abspath(__file__)), "calls.jsonl")
with open(log, "a", encoding="utf-8") as f:
    f.write(json.dumps({{"script": os.path.basename(__file__),
                         "argv": sys.argv[1:], "stdin": body}}) + "\\n")
time.sleep({sleep})
sys.exit({exit_code})
"""


class AnnouncementTests(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = pathlib.Path(tmp.name)
        (base / "data" / "campaigns" / CAMP).mkdir(parents=True)
        self.display = base / "skill" / "display"
        self.display.mkdir(parents=True)
        self.stub_display()
        self.env = dict(os.environ, DND_CAMPAIGN_ROOT=str(base / "data"),
                        CLAUDE_SKILL_DIR=str(base / "skill"))
        # Guard: if the scripts did not resolve send.py to the stand-in, a
        # working announcement would post to whatever display is running.
        with mock.patch.dict(os.environ, {"CLAUDE_SKILL_DIR": self.env["CLAUDE_SKILL_DIR"]}):
            resolved = paths.display_dir()
        self.assertEqual(resolved, self.display.resolve(),
                         "scripts would reach the real display; not running them")

    def stub_display(self, sleep=0, exit_code=0):
        for name, read_stdin in (("send.py", True), ("push_stats.py", False)):
            (self.display / name).write_text(
                STUB.format(read_stdin=read_stdin, sleep=sleep, exit_code=exit_code),
                encoding="utf-8")

    def run_script(self, script, *args):
        r = subprocess.run([sys.executable, str(SCRIPTS / script), "-c", CAMP, *args],
                           capture_output=True, encoding="utf-8", env=self.env,
                           stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def calls(self, script):
        """What the stand-in `script` was given, in order: (argv, stdin) per call."""
        log = self.display / "calls.jsonl"
        if not log.exists():
            return []
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        return [(c["argv"], c["stdin"]) for c in calls if c["script"] == script]

    def sent(self):
        return self.calls("send.py")

    def init_calendar(self):
        self.run_script("calendar.py", "init", "--date", "15 Harvestmoon 1247",
                        "--time", "morning", "--months", MONTHS)

    def test_calendar_advance_announces_the_new_date(self):
        self.init_calendar()
        out = self.run_script("calendar.py", "advance", "2", "days")
        date = out.split("→", 1)[1].strip()
        self.assertIn("17 Harvestmoon 1247", date)
        self.assertEqual(self.sent(), [(["--dice"], f"📅 {date}")])

    def test_tracker_posts_nothing_to_the_feed(self):
        out = "".join(self.run_script("tracker.py", *cmd) for cmd in (
            ("effect", "start", "Grukk", "Invisibility", "1h", "conc"),
            ("effect", "end", "Grukk", "Invisibility"),
            ("effect", "start", "Grukk", "Mage Armor", "8h"),
            ("effect", "advance", "8h"),
            ("condition", "add", "Grukk", "poisoned"),
            ("condition", "remove", "Grukk", "poisoned"),
            ("condition", "add", "Grukk", "exhausted"),
            ("condition", "clear", "Grukk"),
            ("concentrate", "Grukk", "Bless"),
            ("concentrate", "Grukk", "break"),
            ("saves", "Grukk", "stable"),
        ))
        self.assertEqual(self.sent(), [])
        # The terminal still gets the expiry warning (the headless fallback),
        # and the sidebar still gets the condition list.
        self.assertIn("Mage Armor EXPIRED", out)
        self.assertIn(["--player", "Grukk", "--conditions", "poisoned"],
                      [argv for argv, _ in self.calls("push_stats.py")])

    def test_a_failed_send_does_not_fail_the_command(self):
        self.init_calendar()
        self.stub_display(exit_code=3)  # what send.py exits with when a post fails
        out = self.run_script("calendar.py", "advance", "1", "hours")
        self.assertIn("Harvestmoon", out)
        self.assertEqual(len(self.sent()), 1)

    def test_a_hung_display_holds_the_command_for_seconds_not_forever(self):
        self.init_calendar()
        self.stub_display(sleep=30)
        start = time.monotonic()
        out = self.run_script("calendar.py", "advance", "1", "hours")
        self.assertLess(time.monotonic() - start, 15)
        self.assertIn("Harvestmoon", out)
        self.assertEqual(len(self.sent()), 1)


if __name__ == "__main__":
    unittest.main()
