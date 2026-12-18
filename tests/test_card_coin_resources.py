"""Coin and class-feature uses show on the party sidebar's cards.

WHY
===
A card had no place for coin or for counters such as Wild Shape, Ki or
superiority dice, so the DM kept them in inventory strings or feature text,
where nothing could reconcile them with the sheet. The card now takes a `coin`
string and a `resources` list ({name, used, max}), the same fields
`sync_display.py --from-sheet` builds from the sheet's `**Coin:**` line and
`## Resources` table. Coin shows with AC, speed and hit dice; each resource
shows with Second Wind as uses left of the maximum, dimmed when none are left.

These tests run the real display app on a spare local port and drive headless
Chrome through tests/chrome_harness.py: cards go in through POST /stats and
reach the page over /stream, the way the DM's pushes do, and the checks read
the rendered card. They skip when no Chrome or Chromium is installed, and for
now on Windows.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from chrome_harness import (CHROME, WEB_FONTS, AppServer, Chrome,  # noqa: E402
                            load_display_app, untried_on_windows)


#: The card as the page shows it: its quick stats and feature lines.
_CARD = """((name) => {
  const card = document.querySelector(`.sb-player[data-player-name="${CSS.escape(name)}"]`);
  if (!card) return null;
  const qs = card.querySelector('.sb-quick-stats');
  return {
    quick: qs ? qs.innerText.split('\\n') : [],
    features: [...card.querySelectorAll('.sb-features > span')].map(s => ({
      text: s.textContent, colour: getComputedStyle(s).color})),
  };
})"""


@unittest.skipUnless(CHROME, "Chrome or Chromium not available")
@untried_on_windows
class CoinAndResourcesOnTheCardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.browser = Chrome()
        cls.chrome = cls.browser.page
        cls.chrome.block_urls(WEB_FONTS)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.close()

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        # The page posts settings on load: keep every write in the temp dir.
        env = mock.patch.dict(os.environ, {"DND_CAMPAIGN_ROOT": str(root),
                                           "DND_RUNTIME_DIR": str(root / ".runtime")})
        env.start()
        self.addCleanup(env.stop)
        self.app = load_display_app(root / ".runtime")
        self.client = self.app.app.test_client()
        self.server = AppServer(self.app.app)

    def tearDown(self) -> None:
        self.chrome.navigate("about:blank")     # drops the page's /stream connection
        self.server.close()

    def push(self, body: dict) -> None:
        r = self.client.post("/stats", json=body)
        self.assertIn(r.status_code, (200, 204), r.data)

    def open_display(self) -> None:
        self.chrome.navigate(self.server.base + "/")
        self.chrome.wait_for("document.getElementById('sidebar')"
                             " && document.getElementById('sidebar').classList.contains('has-data')")

    def card(self, name: str) -> dict:
        return self.chrome.js(f"{_CARD}({json.dumps(name)})")

    def test_coin_shows_with_the_quick_stats(self) -> None:
        self.push({"players": [{"name": "Mira", "ac": 14, "speed": 30, "coin": "14 gp 5 sp"}]})
        self.open_display()
        self.assertEqual(self.card("Mira")["quick"], ["AC 14", "Spd 30", "Coin 14 gp 5 sp"])

    def test_coin_and_resource_names_show_as_text_never_as_markup(self) -> None:
        self.push({"players": [{"name": "Mira", "coin": "<img src=x onerror=alert(1)> 3 gp",
                                "resources": [{"name": "<b>Ki</b>", "used": 0, "max": 2}]}]})
        self.open_display()
        card = self.card("Mira")
        self.assertEqual(card["quick"], ["Coin <img src=x onerror=alert(1)> 3 gp"])
        self.assertEqual([f["text"] for f in card["features"]], ["<b>Ki</b> 2/2"])
        self.assertEqual(self.chrome.js("document.querySelectorAll('#sidebar img[src=x], #sidebar b').length"), 0)

    def test_a_card_without_coin_or_resources_shows_neither(self) -> None:
        self.push({"players": [{"name": "Mira", "ac": 14, "resources": []}]})
        self.open_display()
        card = self.card("Mira")
        self.assertEqual(card["quick"], ["AC 14"])
        self.assertEqual(card["features"], [])

    def test_each_resource_shows_its_uses_left_of_the_maximum_beside_second_wind(self) -> None:
        self.push({"players": [{"name": "Mira", "second_wind": True, "resources": [
            {"name": "Wild Shape", "used": 1, "max": 2},
            {"name": "Ki", "used": 5, "max": 5},
        ]}]})
        self.open_display()
        features = self.card("Mira")["features"]
        self.assertEqual([f["text"] for f in features], ["2nd Wind ✓", "Wild Shape 1/2", "Ki 0/5"])
        # Spent shows like a spent Second Wind: dimmed.
        self.assertEqual(features[1]["colour"], features[0]["colour"])
        self.push({"players": [{"name": "Mira", "second_wind": False}]})
        self.chrome.wait_for("document.querySelector('.sb-features').textContent.includes('✗')")
        features = self.card("Mira")["features"]
        self.assertEqual(features[2]["colour"], features[0]["colour"])
        self.assertNotEqual(features[1]["colour"], features[0]["colour"])


if __name__ == "__main__":
    unittest.main()
