"""One card can leave the display without wiping the others.

Cards merge by name, so a companion who leaves the party, or a card pushed
under a short or misspelt name, stays in the sidebar for the rest of the
session. The only way out was `--replace-players`, which drops every card and
needs the whole party pushed again, or `--clear`, which also wipes the feed.
`push_stats.py --remove-player "<Name>"` sends `remove_players`, and the
display drops just those cards.

The app runs in-process against a temp runtime dir, set the way a user sets
it (DND_RUNTIME_DIR), and is observed the way a display sees it: through
/stream.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
DISPLAY = REPO / "skills" / "dnd" / "display"
HTML = DISPLAY / "templates" / "index.html"
NODE = shutil.which("node")


@contextlib.contextmanager
def _runtime(rt_dir: Path):
    """Point the display's runtime dir at `rt_dir` for imports made inside.

    runtime_paths resolves the dir once, at import, so it is re-imported here
    and the previous copy is put back afterwards for the other tests.
    """
    saved = sys.modules.pop("runtime_paths", None)
    try:
        with mock.patch.dict(os.environ, {"DND_RUNTIME_DIR": str(rt_dir)}):
            yield
    finally:
        sys.modules.pop("runtime_paths", None)
        if saved is not None:
            sys.modules["runtime_paths"] = saved


def _load_app(rt_dir: Path):
    if str(DISPLAY) not in sys.path:
        sys.path.insert(0, str(DISPLAY))
    with _runtime(rt_dir):
        spec = importlib.util.spec_from_file_location(
            f"_remove_player_app_{id(rt_dir)}", DISPLAY / "dnd-display-app.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod


class _Display:
    """A browser connected to /stream: reads its server-sent events."""

    def __init__(self, client) -> None:
        self._resp = client.get("/stream", buffered=False)
        self._chunks = iter(self._resp.response)

    def next_with(self, key: str) -> dict:
        # Events are queued before they are read, so the keepalive the server
        # sends after 5 idle seconds means nothing else is coming.
        for chunk in self._chunks:
            text = chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
            if not text.startswith("data: "):
                break
            payload = json.loads(text[len("data: "):])
            if key in payload:
                return payload
        raise AssertionError(f"no {key!r} event reached the display")

    def close(self) -> None:
        self._resp.close()


class RemovePlayerRouteTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.app = _load_app(Path(self._tmp.name))
        self.client = self.app.app.test_client()
        self._stats({"players": [{"name": "Aldric", "hp": {"current": 9, "max": 12}},
                                 {"name": "Bram", "hp": {"current": 7, "max": 7}}]})

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _stats(self, body: dict) -> None:
        r = self.client.post("/stats", json=body)
        self.assertIn(r.status_code, (200, 204), r.data)

    def _cards_a_new_display_gets(self) -> list:
        display = _Display(self.client)
        try:
            return [p["name"] for p in display.next_with("stats")["stats"]["players"]]
        finally:
            display.close()

    def test_one_card_leaves_and_the_others_stay(self) -> None:
        self._stats({"remove_players": ["Bram"]})
        self.assertEqual(self._cards_a_new_display_gets(), ["Aldric"])

    def test_an_exact_name_removes_only_that_card(self) -> None:
        # A stray card that differs only in case must go without the real one.
        self._stats({"players": [{"name": "bram"}]})
        self._stats({"remove_players": ["bram"]})
        self.assertEqual(self._cards_a_new_display_gets(), ["Aldric", "Bram"])

    def test_a_card_pushed_with_stray_spaces_can_be_removed(self) -> None:
        self._stats({"players": [{"name": "Corin "}]})
        self._stats({"remove_players": ["Corin"]})
        self.assertEqual(self._cards_a_new_display_gets(), ["Aldric", "Bram"])

    def test_one_name_sent_as_a_string_works_and_other_shapes_are_ignored(self) -> None:
        self._stats({"remove_players": 7})          # nothing to match; no error
        self._stats({"remove_players": "Bram"})     # a raw POST naming one card
        self.assertEqual(self._cards_a_new_display_gets(), ["Aldric"])

    def test_the_name_matches_in_any_case(self) -> None:
        display = _Display(self.client)
        try:
            display.next_with("stats")
            self._stats({"remove_players": ["bram"]})
            update = display.next_with("stats")
        finally:
            display.close()
        self.assertEqual([p["name"] for p in update["stats"]["players"]], ["Aldric"])
        self.assertEqual(update.get("players_removed"), ["Bram"],
                         "the display needs the card's own name to find it")

    def test_a_removal_sent_with_an_autorun_signal_still_reaches_the_display(self) -> None:
        # The route returns early for autorun-only pushes.
        for signal in ({"autorun_waiting": False}, {"autorun_cycle": {"interval": 60}},
                       {"autorun_threshold": 2}):
            with self.subTest(signal=signal):
                self._stats({"players": [{"name": "Bram"}]})
                display = _Display(self.client)
                try:
                    display.next_with("stats")
                    self._stats({**signal, "remove_players": ["Bram"]})
                    update = display.next_with("stats")
                finally:
                    display.close()
                self.assertEqual(update.get("players_removed"), ["Bram"])

    def test_a_connected_display_is_told_which_card_left(self) -> None:
        # Browsers merge incoming cards by name, so a shorter list alone would
        # leave the removed card on screen until a reload.
        display = _Display(self.client)
        try:
            display.next_with("stats")            # the cards it starts with
            self._stats({"remove_players": ["Bram"]})
            update = display.next_with("stats")
        finally:
            display.close()
        self.assertEqual(update.get("players_removed"), ["Bram"])
        self.assertEqual([p["name"] for p in update["stats"]["players"]], ["Aldric"])


#: The display's card-removal code, cut out of the template so node can run it
#: against a stub sidebar (the rest of the page needs a real DOM).
_DROP_SLICE = re.compile(r"(// ── Drop removed cards.*?)\n// ── Stats update", re.S)


def _browser(script: str) -> dict:
    m = _DROP_SLICE.search(HTML.read_text(encoding="utf-8"))
    if not m:
        raise AssertionError("the display has no code that drops a removed card")
    prelude = """
const _playerData = {Aldric: {name: 'Aldric'}, Bram: {name: 'Bram'}};
const _prevHp = {Aldric: 9, Bram: 7};
const shown = ['Aldric', 'Bram'];
const sidebar = {
  querySelector(sel) {
    const name = /data-player-name="([^"]*)"/.exec(sel)[1];
    return shown.includes(name) ? {remove() { shown.splice(shown.indexOf(name), 1); }} : null;
  },
};
const document = {getElementById: id => (id === 'sidebar' ? sidebar : null)};
const CSS = {escape: s => s};
let _selectedChar = 'Bram';      // the phone's input tab
let _openSheetName = 'Bram';     // the character sheet open on screen
let sheetOpen = true;
function closeSheet() { sheetOpen = false; }
"""
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False, encoding="utf-8") as f:
        f.write(prelude + m.group(1) + "\n" + script)
        path = f.name
    try:
        out = subprocess.run([NODE, path], capture_output=True, text=True,
                             encoding="utf-8", timeout=60)
    finally:
        os.unlink(path)
    if out.returncode != 0:
        raise AssertionError(out.stderr[:2000])
    return json.loads(out.stdout.strip().splitlines()[-1])


@unittest.skipUnless(NODE, "node not available")
class DisplayDropsTheCardTest(unittest.TestCase):
    def test_the_named_card_leaves_the_sidebar_and_the_others_stay(self) -> None:
        r = _browser("""
        _dropPlayerCards(['Bram']);
        console.log(JSON.stringify({shown, cached: Object.keys(_playerData)}));
        """)
        self.assertEqual(r["shown"], ["Aldric"])
        self.assertEqual(r["cached"], ["Aldric"], "a cached card would be drawn again on the next update")

    def test_nothing_on_screen_still_points_at_the_removed_card(self) -> None:
        r = _browser("""
        _dropPlayerCards(['Bram']);
        console.log(JSON.stringify({tab: _selectedChar, sheetOpen, hp: Object.keys(_prevHp)}));
        """)
        self.assertEqual(r["tab"], "Everybody", "input would go out under a name that is gone")
        self.assertFalse(r["sheetOpen"])
        self.assertEqual(r["hp"], ["Aldric"], "a card pushed again would flash a stale HP change")

    def test_other_cards_keep_their_tab_and_sheet(self) -> None:
        r = _browser("""
        _dropPlayerCards(['Aldric']);
        console.log(JSON.stringify({tab: _selectedChar, sheetOpen}));
        """)
        self.assertEqual((r["tab"], r["sheetOpen"]), ("Bram", True))


class RemovePlayerFlagTest(unittest.TestCase):
    """push_stats.py runs in-process with the network stubbed: the display
    URL is fixed, and a test must never reach a display running on this machine."""

    def _push_stats(self, *argv: str) -> list:
        sent = []

        def _urlopen(req, *a, **k):
            sent.append(json.loads(req.data.decode("utf-8")))
            return io.BytesIO(b"")

        with tempfile.TemporaryDirectory() as rt, _runtime(Path(rt)), \
                mock.patch.object(sys, "argv", ["push_stats.py", *argv]), \
                mock.patch("urllib.request.urlopen", side_effect=_urlopen):
            runpy.run_path(str(DISPLAY / "push_stats.py"), run_name="__main__")
        return sent

    def test_each_named_card_is_sent_for_removal(self) -> None:
        sent = self._push_stats("--remove-player", "Bram", "--remove-player", "Old Guide")
        self.assertEqual(sent, [{"remove_players": ["Bram", "Old Guide"]}])


class RemovePlayerDocTest(unittest.TestCase):
    """The DM learns the flag where push_stats.py is documented, and uses it
    when a companion leaves (`companion add` pushes a card; nothing removed it)."""

    @classmethod
    def setUpClass(cls) -> None:
        skill = REPO / "skills" / "dnd"
        scripts = (skill / "SKILL-scripts.md").read_text(encoding="utf-8")
        start = scripts.index("## Stats Display Script")
        cls.stats_doc = scripts[start: scripts.index("\n## ", start + 1)]
        companions = (skill / "SKILL-companions.md").read_text(encoding="utf-8")
        start = companions.index("- **`leave <name> [reason]`**")
        cls.leave = companions[start: companions.index("\n- **", start + 1)]

    def test_the_flag_is_documented_with_when_to_use_it(self) -> None:
        self.assertIn('push_stats.py --remove-player "', self.stats_doc)
        self.assertIn("instead of `--replace-players` mid-session", self.stats_doc)

    def test_a_leaving_companion_loses_its_card(self) -> None:
        self.assertIn("--remove-player", self.leave)


if __name__ == "__main__":
    unittest.main()
