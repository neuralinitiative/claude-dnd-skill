"""The save-time tail check and its backstop look where the display writes.

WHY
===
The display writes the replay tail to `<data root>/campaigns/<name>/
session_tail.json` (paths.find_campaign). `verify_tail.sh` and
`write_canonical_tail.py` built the path by hand: with DND_CAMPAIGN_ROOT set
they dropped the `campaigns/` folder and used `<root>/<name>/`. So on such a
setup the check at `/dm:dnd save` and `/dm:dnd end` always said MISSING, and
the backstop either refused ("campaign dir not found") or wrote a tail the
display never reads. The default root worked, because its fallback already
ended in `campaigns`.

Both scripts run as their CLI, with the data root and HOME in a temp folder.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
DISPLAY = ROOT / "skills" / "dnd" / "display"
VERIFY = DISPLAY / "verify_tail.sh"
WRITE = DISPLAY / "write_canonical_tail.py"
BASH = shutil.which("bash")

TAIL = [{"text": "The gate of the old mill swings open.", "_camp": "demo"},
        {"player": "Mira", "text": "Mira steps inside.", "_camp": "demo"}]


@unittest.skipIf(sys.platform == "win32" or not BASH, "needs a POSIX bash")
class VerifyTailTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _verify(self, env: dict) -> subprocess.CompletedProcess:
        return subprocess.run([BASH, str(VERIFY), "demo"], env=env, capture_output=True,
                              text=True, encoding="utf-8", timeout=60)

    def _env(self, **extra) -> dict:
        env = {k: v for k, v in os.environ.items() if k != "DND_CAMPAIGN_ROOT"}
        env["HOME"] = str(self.tmp / "home")
        env.update(extra)
        return env

    def test_a_custom_root_finds_the_tail_the_display_wrote(self):
        root = self.tmp / "data"
        camp = root / "campaigns" / "demo"
        camp.mkdir(parents=True)
        (camp / "session_tail.json").write_text(json.dumps(TAIL), encoding="utf-8")
        out = self._verify(self._env(DND_CAMPAIGN_ROOT=str(root)))
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("HEALTHY", out.stdout)

    def test_a_root_written_with_a_tilde_is_expanded_as_paths_py_does(self):
        # A settings.json env block passes "~/data" through unexpanded.
        camp = self.tmp / "home" / "data" / "campaigns" / "demo"
        camp.mkdir(parents=True)
        (camp / "session_tail.json").write_text(json.dumps(TAIL), encoding="utf-8")
        out = self._verify(self._env(DND_CAMPAIGN_ROOT="~/data "))
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("HEALTHY", out.stdout)

    def test_the_backstop_tail_passes_the_check(self):
        root = self.tmp / "data"
        (root / "campaigns" / "demo").mkdir(parents=True)
        env = self._env(DND_CAMPAIGN_ROOT=str(root))
        wrote = subprocess.run([sys.executable, str(WRITE), "--campaign", "demo",
                                "--json", json.dumps(TAIL)], env=env, capture_output=True,
                               text=True, encoding="utf-8", timeout=60)
        self.assertEqual(wrote.returncode, 0, wrote.stdout + wrote.stderr)
        out = self._verify(env)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("HEALTHY (2 entries)", out.stdout)

    def test_the_default_root_still_finds_it(self):
        camp = self.tmp / "home" / ".claude" / "dnd" / "campaigns" / "demo"
        camp.mkdir(parents=True)
        (camp / "session_tail.json").write_text(json.dumps(TAIL), encoding="utf-8")
        out = self._verify(self._env())
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("HEALTHY", out.stdout)



class WriteCanonicalTailTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _write(self, **extra) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if k != "DND_CAMPAIGN_ROOT"}
        env["HOME"] = env["USERPROFILE"] = str(self.tmp / "home")
        env.update(extra)
        return subprocess.run([sys.executable, str(WRITE), "--campaign", "demo",
                               "--json", json.dumps(TAIL)],
                              env=env, capture_output=True, text=True,
                              encoding="utf-8", timeout=60)

    def _written(self, camp: pathlib.Path) -> list:
        return json.loads((camp / "session_tail.json").read_text(encoding="utf-8"))

    def test_a_custom_root_gets_the_tail_where_the_display_reads_it(self):
        root = self.tmp / "data"
        camp = root / "campaigns" / "demo"
        camp.mkdir(parents=True)
        out = self._write(DND_CAMPAIGN_ROOT=str(root))
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual([e["text"] for e in self._written(camp)], [e["text"] for e in TAIL])

    def test_a_root_written_with_a_tilde_and_a_space_is_read_as_paths_py_does(self):
        camp = self.tmp / "home" / "data" / "campaigns" / "demo"
        camp.mkdir(parents=True)
        out = self._write(DND_CAMPAIGN_ROOT="~/data ")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual([e["text"] for e in self._written(camp)], [e["text"] for e in TAIL])

    def test_the_default_root_still_gets_it(self):
        camp = self.tmp / "home" / ".claude" / "dnd" / "campaigns" / "demo"
        camp.mkdir(parents=True)
        out = self._write()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual([e["text"] for e in self._written(camp)], [e["text"] for e in TAIL])



class TailDocsTests(unittest.TestCase):
    """The DM reads and writes the tail in the campaign folder paths.py names."""

    DIR = '"$(python3 "${CLAUDE_SKILL_DIR}/scripts/paths.py" campaign-dir "<name>")'

    def test_the_tail_steps_name_the_resolved_campaign_folder(self):
        doc = (ROOT / "skills" / "dnd" / "SKILL-commands.md").read_text(encoding="utf-8")
        for name in ("session_tail.json", "session-tail.md"):
            self.assertNotIn(f"~/.claude/dnd/campaigns/<name>/{name}", doc)
        # Quoted, because a data root such as iCloud's has a space in it.
        for sentence in (
            f"The campaign-side path is the authoritative one — `{self.DIR}/session_tail.json\"`",
            f"`dnd-display-app.py` continuously writes `{self.DIR}/session_tail.json\"`",
            f"Also write `{self.DIR}/session-tail.md\"`",
            f"write a canonical replacement to `{self.DIR}/session_tail.json\"`",
        ):
            with self.subTest(sentence=sentence[:40]):
                self.assertIn(sentence, doc)


if __name__ == "__main__":
    unittest.main()
