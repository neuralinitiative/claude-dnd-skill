"""The world clock's icon must follow a descriptive time, not only a bare word.

WHY
===
`updateWorldClock()` looked the whole `time` string up in `TIME_ICONS`, so only
an exact key matched. A DM who pushes a descriptive time such as
`"dawn, ~6am"` or `"night (late)"` got the default sun at dawn and at night,
while the sky canvas behind it, which matches words inside the string, drew the
right sky. The icon now keys on the first word.

Driven through node against the real template slice, so the check is on what
the clock shows, not on how the lookup is written.
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
HTML = ROOT / "skills" / "dnd" / "display" / "templates" / "index.html"
NODE = shutil.which("node")

#: The world-clock block, up to the ruleset badge that follows it.
_SLICE = re.compile(r"(const _wcEl\b.*?)\n// Ruleset badge", re.S)

_STUBS = """
const _els = {};
globalThis.document = {
  getElementById: id => (_els[id] = _els[id] || {
    textContent: '', classList: { add() {}, remove() {} },
  }),
};
// The sky canvas lives elsewhere in the page; the clock only hands it the state.
globalThis.skyRenderer = { setState() {} };
"""


def _icons(times: list[str]) -> list[str]:
    if NODE is None:
        raise unittest.SkipTest("node not available")
    m = _SLICE.search(HTML.read_text(encoding="utf-8"))
    if not m:
        raise AssertionError(
            "the world-clock block is no longer where this test slices it; "
            "update _SLICE rather than deleting the test")
    body = """
const out = [];
for (const t of %s) {
  updateWorldClock({ time: t, date: '1 Hammer', weather: '' });
  out.push(document.getElementById('wc-icon').textContent);
}
console.log(JSON.stringify(out));
""" % json.dumps(times)
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False,
                                     encoding="utf-8") as f:
        f.write(_STUBS + m.group(1) + "\n" + body)
        path = f.name
    try:
        r = subprocess.run([NODE, path], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30)
        if r.returncode != 0:
            raise AssertionError(f"node failed: {(r.stderr or '').strip()[:800]}")
        return json.loads(r.stdout.strip().splitlines()[-1])
    finally:
        pathlib.Path(path).unlink(missing_ok=True)


DAWN, SUN, DUSK, MOON = "\U0001F305", "☀", "\U0001F306", "\U0001F319"


class WorldClockIconTests(unittest.TestCase):

    def test_a_descriptive_time_gets_the_icon_of_its_first_word(self):
        self.assertEqual(
            _icons(["dawn, ~6am", "evening (after supper)", "night ~11pm"]),
            [DAWN, DUSK, MOON])

    def test_late_alone_is_night_but_late_afternoon_keeps_the_sun(self):
        """`late` is in the table for a bare "late"; as a modifier it must not
        turn an afternoon into night."""
        self.assertEqual(_icons(["late afternoon", "late morning", "late"]),
                         [SUN, SUN, MOON])

    def test_any_punctuation_or_spacing_around_the_word_is_ignored(self):
        self.assertEqual(_icons(["dawn; mist over the river", "dusk.", " night"]),
                         [DAWN, DUSK, MOON])

    def test_the_time_of_day_word_need_not_come_first(self):
        self.assertEqual(_icons(["early evening", "just before dawn", "6am, dawn"]),
                         [DUSK, DAWN, DAWN])


if __name__ == "__main__":
    unittest.main()
