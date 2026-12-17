"""The Type Speed a browser picked survives a reload.

WHY
===
Type Speed (Normal / Fast / Instant) lived only in a page variable, so every
reload, reconnect-by-refresh or Chromecast restart put a table that reads at
Instant back to the slow typewriter, and someone had to click through the
steps again mid-scene. The other display settings (theme, text size, skin)
are already remembered per browser; this one now is too.

Driven through node: the Type Speed block of the template runs against a
stand-in for the two browser surfaces it touches (the settings row and
`localStorage`), and the test reads back what the player would see (the
step's label) and the typewriter delay that step sets.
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

#: The Type Speed block, from its banner to the TTS section that follows it.
_SLICE = re.compile(r"(// ── Typing speed toggle.*?)\n// ═+\n// TTS", re.S)

#: A fake page: the settings row and its label, a storage object shared
#: across "loads", and `load()`, which runs the template's block afresh the
#: way a reload would.
_PRELUDE = r"""
const store = {};
let storageBroken = false;
const localStorage = {
  getItem(k) { if (storageBroken) throw new Error('SecurityError'); return k in store ? store[k] : null; },
  setItem(k, v) { if (storageBroken) throw new Error('QuotaExceededError'); store[k] = String(v); },
};
function load() {
  const els = {
    'speed-label': { textContent: 'Normal' },
    'speed-row': { handlers: [], addEventListener(t, f) { this.handlers.push(f); } },
  };
  const document = { getElementById: (id) => els[id] || null };
  const run = new Function('document', 'localStorage',
    'let charDelay = 36;\n' + SPEED_BLOCK + '\nreturn () => charDelay;');
  const delay = run(document, localStorage);
  return {
    label: () => els['speed-label'].textContent,
    delay,
    click: () => els['speed-row'].handlers.forEach(f => f()),
  };
}
"""


def _harness(script: str) -> dict:
    src = HTML.read_text(encoding="utf-8")
    m = _SLICE.search(src)
    if not m:
        raise AssertionError("Type Speed block not found in the template")
    prelude = "const SPEED_BLOCK = " + json.dumps(m.group(1)) + ";\n" + _PRELUDE
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False,
                                     encoding="utf-8") as f:
        f.write(prelude + "\n" + script)
        path = f.name
    try:
        out = subprocess.run([NODE, path], capture_output=True, text=True,
                             encoding="utf-8", timeout=60)
    finally:
        pathlib.Path(path).unlink()
    if out.returncode != 0:
        raise AssertionError(out.stderr[:2000])
    return json.loads(out.stdout.strip().splitlines()[-1])


@unittest.skipUnless(NODE, "node not available")
class TypeSpeedMemoryTests(unittest.TestCase):

    def test_the_chosen_speed_survives_a_reload(self):
        r = _harness("""
        const first = load();
        first.click(); first.click();          // Normal -> Fast -> Instant
        const chosen = first.label();
        const again = load();                  // the page is reloaded
        console.log(JSON.stringify({ chosen, label: again.label(), delay: again.delay() }));
        """)
        self.assertEqual(r["chosen"], "Instant")
        self.assertEqual(r["label"], "Instant")
        self.assertEqual(r["delay"], 0)

    def test_a_storage_error_costs_only_the_memory(self):
        """Blocked site data makes localStorage throw. Reading or writing the
        saved speed must not stop the Type Speed block: the row still cycles,
        and only the memory is lost. (This covers the Type Speed code only;
        other settings read storage too.)
        """
        r = _harness("""
        storageBroken = true;
        const page = load();
        const atLoad = page.label();
        page.click();
        console.log(JSON.stringify({ atLoad, label: page.label(), delay: page.delay() }));
        """)
        self.assertEqual(r["atLoad"], "Normal")
        self.assertEqual(r["label"], "Fast")
        self.assertEqual(r["delay"], 18)


if __name__ == "__main__":
    unittest.main()
