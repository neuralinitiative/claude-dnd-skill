"""autorun_wait.py confirms a pickup to the display in localhost mode too.

When the wait picks up a queued player action it POSTs /queue/consumed, which
clears the display's "Queued" indicator and shows the player that the DM has
their move. Only LAN mode writes a `.token` file; in localhost mode the server
checks no token. The script used to read `.token` unconditionally inside a
`try/except: pass`, so in localhost mode the POST was silently skipped.

The script runs as `__main__`, in-process, against a scratch runtime dir. The
display URL is fixed at port 5001, so the network (urlopen) and the
push_stats.py child process are stubbed: a test must never reach a display
that may be running on this machine.
"""
from __future__ import annotations

import contextlib
import io
import os
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
AUTORUN = REPO / "skills" / "dnd" / "display" / "autorun_wait.py"


class _FakeDisplay:
    """Records every HTTP request the script sends instead of sending it."""

    def __init__(self) -> None:
        self.requests: list = []

    def urlopen(self, req, *args, **kwargs):
        self.requests.append(req)
        return io.BytesIO(b"")

    def posts_to(self, path: str) -> list:
        return [r for r in self.requests
                if r.get_method() == "POST" and r.full_url.endswith(path)]


def _run_autorun(rt_dir: Path, display: _FakeDisplay) -> str:
    out = io.StringIO()
    with mock.patch.dict(os.environ, {"DND_RUNTIME_DIR": str(rt_dir)}), \
            mock.patch("subprocess.run"), \
            mock.patch("urllib.request.urlopen", side_effect=display.urlopen), \
            contextlib.redirect_stdout(out):
        runpy.run_path(str(AUTORUN), run_name="__main__")
    return out.getvalue()


class ConsumedConfirmationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.rt = Path(self._tmp.name)
        (self.rt / ".input_queue").write_text("[Aldric]: I open the door.", encoding="utf-8")
        self.display = _FakeDisplay()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_localhost_mode_confirms_pickup_without_a_token(self) -> None:
        out = _run_autorun(self.rt, self.display)
        self.assertEqual(out, "[Aldric]: I open the door.")
        posts = self.display.posts_to("/queue/consumed")
        self.assertEqual(len(posts), 1, "the pickup was never confirmed to the display")
        self.assertFalse(posts[0].has_header("X-dnd-token"),
                         "localhost mode has no token, so none should be sent")

    def test_lan_mode_still_sends_its_token(self) -> None:
        (self.rt / ".token").write_text("lan-secret\n", encoding="utf-8")
        _run_autorun(self.rt, self.display)
        posts = self.display.posts_to("/queue/consumed")
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].get_header("X-dnd-token"), "lan-secret")


if __name__ == "__main__":
    unittest.main()
