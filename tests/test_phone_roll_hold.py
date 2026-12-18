"""A roll made on the phone can wait for the player's next message.

WHY
===
A roll from the phone's dice pad goes to the DM's queue, and under autorun it
wakes the DM. A player who rolls first and then types what the roll was for
got a DM turn in between asking about the roll; some players also roll just to
see. With "Send with my next message" ticked (the default), the phone keeps
the roll, shows it as a chip by the Move box, and sends it with that player's
next move, in the move's own request, as the roll's log id (the display
writes the DM's line from its own log); unticked, the roll goes at once. A
roll the DM asked for (a dice request) always goes at once: the DM is waiting.

Driven through node: the dice pad and the Move box's send code of the
template run against a stand-in for the browser surfaces they touch (the
elements, `localStorage`, `fetch` to the display), and the test reads back
what the phone posts and the chips the player sees.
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

#: The held-roll block and the Move box's send, ready and withdraw, which
#: follow it; and the dice pad, the template's last function.
_SLICES = {
    "HOLD_AND_STAGE": re.compile(r"(// ── Held rolls.*?)\n// ── Skip a character", re.S),
    "DICE_PAD": re.compile(r"(function _initDicePad\(\) \{.*?\n\})\n</script>", re.S),
}

#: A fake page: elements made on demand by id, the browser's storage shared
#: across "loads" (sessionStorage per tab), a display that answers rolls and
#: moves, and a clock the dice reel's spin runs on without real waiting.
#: `load()` runs the template's code afresh, the way a reload would;
#: `load({ tab: 'b' })` in another tab of the same browser.
_PRELUDE = r"""
const store = {};
let storageBroken = false;
const localStorage = {
  getItem(k) { if (storageBroken) throw new Error('SecurityError'); return k in store ? store[k] : null; },
  setItem(k, v) { if (storageBroken) throw new Error('QuotaExceededError'); store[k] = String(v); },
  removeItem(k) { delete store[k]; },
};
const tabStores = {};
const displayLog = {};   // the display's log: roll id → {text, character}
function sessionStorageOf(tab) {
  const s = tabStores[tab] || (tabStores[tab] = {});
  return {
    getItem(k) { if (storageBroken) throw new Error('SecurityError'); return k in s ? s[k] : null; },
    setItem(k, v) { if (storageBroken) throw new Error('QuotaExceededError'); s[k] = String(v); },
  };
}
class El {
  constructor(tag) {
    this.tagName = tag.toUpperCase(); this.children = []; this.parentNode = null;
    this.value = ''; this.checked = false; this.disabled = false; this.title = '';
    this.style = {}; this.dataset = {}; this._text = ''; this._attrs = {}; this._on = {};
    const c = new Set(); this._cls = c;
    this.classList = { add: (...x) => x.forEach(y => c.add(y)), remove: (...x) => x.forEach(y => c.delete(y)),
                       contains: x => c.has(x) };
  }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
  set textContent(v) { this._text = String(v); this.children = []; }
  get innerHTML() { return this._text; }
  set innerHTML(v) { this._text = String(v); this.children = []; }
  get offsetWidth() { return 0; }
  appendChild(c) { c.parentNode = this; this.children.push(c); return c; }
  remove() { const p = this.parentNode; if (p) p.children = p.children.filter(x => x !== this); this.parentNode = null; }
  setAttribute(k, v) { this._attrs[k] = String(v); }
  getAttribute(k) { return k in this._attrs ? this._attrs[k] : null; }
  removeAttribute(k) { delete this._attrs[k]; }
  hasAttribute(k) { return k in this._attrs; }
  addEventListener(t, f) { (this._on[t] = this._on[t] || []).push(f); }
  fire(t) { return Promise.all((this._on[t] || []).map(f => f({ type: t, preventDefault() {}, stopPropagation() {} }))); }
  querySelector() { return null; }
  querySelectorAll() { return []; }
}
function load(markup = {}) {
  const sessionStorage = sessionStorageOf(markup.tab || 'a');
  const els = {};
  const byId = id => els[id] || (els[id] = new El(id === 'dp-hold' ? 'input' : 'div'));
  // The markup's starting state, e.g. the box ticked as the template ships it.
  byId('dp-hold').checked = markup.holdChecked !== false;
  const document = {
    getElementById: byId,
    createElement: tag => new El(tag),
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  const posts = [];
  const staged = {};   // the display's staged moves: the roll ids sent with each
  let face = 0;
  const fetch = async (url, opts) => {
    const body = JSON.parse(opts.body);
    posts.push({ url, body });
    if (url === '/player-input/dice') {
      face += 1;
      const label = body.label ? ` — ${body.label}` : '';
      const text = `${body.character} rolls ${body.spec}: [${face}] = ${face}${label}`;
      displayLog[100 + face] = { text, character: body.character };
      return { ok: true, status: 200, json: async () => ({
        character: body.character, spec: body.spec, modifier: body.modifier, advantage: body.advantage,
        rolls: [face], kept: [face], both: null, subtotal: face, total: face, text,
        request_id: body.request_id || null, id: 100 + face }) };
    }
    if (url === '/player-input/stage') {
      // A roll held under another name isn't taken: it goes back to the phone.
      const other = id => body.character !== 'Everybody' && displayLog[id].character !== body.character;
      staged[body.character] = (body.rolls || []).filter(id => !other(id));
      const rolls = (body.rolls || []).filter(other).map(id => ({ id, text: displayLog[id].text }));
      if (rolls.length) return { ok: true, status: 200, json: async () => ({ rolls }) };
    }
    if (url === '/player-input/unstage') {
      const rolls = (staged[body.character] || []).map(id => ({ id, text: displayLog[id].text }));
      delete staged[body.character];
      return { ok: true, status: 200, json: async () => ({ rolls }) };
    }
    return { ok: true, status: 204, json: async () => ({}) };
  };
  let now = 0;
  const performance = { now: () => now };
  const setTimeout = (fn, ms) => { now += ms; Promise.resolve().then(fn); return 0; };
  const window = {};
  const inputText = new El('textarea');
  const run = new Function(
    'document', 'localStorage', 'sessionStorage', 'fetch', 'location', 'navigator', 'performance', 'setTimeout',
    'window', '_authHeaders', '_setActiveTab', '_inputText', '_stageBtn', '_setPhoneStatus',
    '_toggleReady', '_selectedChar', '_deviceId',
    HOLD_AND_STAGE + '\n' + DICE_PAD + '\n_initDicePad();\nreturn { stage: _stageAction, unstage: _unstageAction };');
  const page = run(document, localStorage, sessionStorage, fetch, { search: '?char=Aldric' }, {}, performance,
    setTimeout, window, () => ({}), () => {}, inputText, new El('button'), () => {}, async () => {},
    markup.char || 'Aldric', 'phone-1');
  const chips = () => byId('held-rolls').children;
  return {
    posts: () => posts.map(p => ({ url: p.url, body: p.body })),
    roll: (label = 'Stealth') => { byId('dp-label').value = label; return byId('dp-roll').fire('click'); },
    move: text => { inputText.value = text; return page.stage(); },
    withdraw: character => page.unstage(character),
    chips: () => chips().map(c => c._text),
    removeChip: i => chips()[i].children.find(e => e.tagName === 'BUTTON').fire('click'),
    holdTicked: () => byId('dp-hold').checked,
    setHold: on => { byId('dp-hold').checked = on; return byId('dp-hold').fire('change'); },
    dmRequests: req => window._onDiceRequest(req),
  };
}
const out = v => console.log(JSON.stringify(v));
"""


def _phone(script: str) -> dict:
    src = HTML.read_text(encoding="utf-8")
    prelude = ""
    for name, rx in _SLICES.items():
        m = rx.search(src)
        if not m:
            raise AssertionError(f"{name} not found in the template")
        prelude += f"const {name} = {json.dumps(m.group(1))};\n"
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False,
                                     encoding="utf-8") as f:
        f.write(prelude + _PRELUDE + "\n" + script)
        path = f.name
    try:
        r = subprocess.run([NODE, path], capture_output=True, text=True,
                           encoding="utf-8", timeout=60)
    finally:
        pathlib.Path(path).unlink()
    if r.returncode != 0:
        raise AssertionError(r.stderr[:2000])
    return json.loads(r.stdout.strip().splitlines()[-1])


@unittest.skipUnless(NODE, "node not available")
class PhoneRollHoldTests(unittest.TestCase):

    def test_a_held_roll_goes_with_the_next_move_in_one_request(self):
        r = _phone("""
        const page = load();
        await page.roll('Stealth');
        const rolled = { posts: page.posts(), chips: page.chips() };
        await page.move('I sneak past the guard.');
        out({ rolled, posts: page.posts(), chips: page.chips() });
        """)
        rolled = r["rolled"]
        self.assertEqual([p["url"] for p in rolled["posts"]], ["/player-input/dice"])
        self.assertIs(rolled["posts"][0]["body"]["hold"], True, "the display must not queue it")
        self.assertEqual(rolled["chips"], ["d20 = 1 Stealth"])
        moves = [p["body"] for p in r["posts"] if p["url"] == "/player-input/stage"]
        self.assertEqual(moves, [{"character": "Aldric", "text": "I sneak past the guard.",
                                  "rolls": [101]}], "the roll's log id, not its text")
        self.assertEqual(r["chips"], [], "the roll went with the move")


    def test_a_roll_goes_at_once_unticked_or_asked_for(self):
        # A roll the DM asked for goes at once ticked or not: the DM is waiting.
        r = _phone("""
        const unticked = load();
        await unticked.setHold(false);
        await unticked.roll();
        await unticked.move('I wait.');
        const asked = load({ tab: 'b' });
        await asked.setHold(true);
        asked.dmRequests({ request_id: 'r1', characters: ['Aldric'], spec: '1d20' });
        await asked.roll('Perception');
        out({ unticked: unticked.posts(), uChips: unticked.chips(),
              asked: asked.posts(), aChips: asked.chips() });
        """)
        dice = [p["body"] for p in r["unticked"] if p["url"] == "/player-input/dice"]
        self.assertIs(dice[0]["hold"], False, "the display queues it at once")
        moves = [p["body"] for p in r["unticked"] if p["url"] == "/player-input/stage"]
        self.assertEqual(moves[0]["rolls"], [])
        asked = [p["body"] for p in r["asked"] if p["url"] == "/player-input/dice"]
        self.assertEqual((asked[0]["request_id"], asked[0]["hold"]), ("r1", False))
        self.assertEqual(r["uChips"] + r["aChips"], [])

    def test_the_box_is_remembered_per_browser(self):
        r = _phone("""
        const first = load();
        await first.setHold(false);
        const again = load();                  // the page is reloaded
        const afterUntick = again.holdTicked();
        await again.setHold(true);
        out({ afterUntick, afterTick: load().holdTicked() });
        """)
        self.assertFalse(r["afterUntick"])
        self.assertTrue(r["afterTick"])

    def test_a_storage_error_costs_only_the_memory(self):
        # Blocked site data makes localStorage throw; the box still works.
        r = _phone("""
        storageBroken = true;
        const page = load();
        const atLoad = page.holdTicked();
        await page.setHold(false);
        await page.roll();
        await page.setHold(true);
        await page.roll();
        out({ atLoad, hold: page.posts()[0].body.hold, chips: page.chips() });
        """)
        self.assertTrue(r["atLoad"])
        self.assertIs(r["hold"], False)
        self.assertEqual(r["chips"], ["d20 = 2 Stealth"])

    def test_a_held_roll_can_be_taken_back(self):
        # A roll made just to see, or by mistake: the chip's x drops it.
        r = _phone("""
        const page = load();
        await page.roll('Stealth');
        await page.roll('Athletics');
        await page.removeChip(0);
        const left = page.chips();
        await page.move('I climb the wall.');
        out({ left, posts: page.posts() });
        """)
        self.assertEqual(r["left"], ["d20 = 2 Athletics"])
        moves = [p["body"] for p in r["posts"] if p["url"] == "/player-input/stage"]
        self.assertEqual(moves[0]["rolls"], [102])

    def test_only_the_newest_five_are_kept(self):
        # A sixth roll drops the oldest, so the latest always goes with the move.
        r = _phone("""
        const page = load();
        for (let n = 0; n < 6; n++) await page.roll('Stealth');
        const chips = page.chips();
        await page.move('I keep trying.');
        out({ chips, posts: page.posts() });
        """)
        self.assertEqual(r["chips"], [f"d20 = {n} Stealth" for n in range(2, 7)])
        moves = [p["body"] for p in r["posts"] if p["url"] == "/player-input/stage"]
        self.assertEqual(moves[0]["rolls"], [100 + n for n in range(2, 7)])

    def test_a_withdrawn_move_gives_its_rolls_back(self):
        # With other players still to send, the player taps their staged
        # move's x to edit it: its rolls come back as chips.
        r = _phone("""
        const page = load();
        await page.roll('Stealth');
        await page.move('I sneak.');
        const sent = page.chips();
        await page.withdraw('Aldric');
        const back = page.chips();
        await page.move('I sneak left.');
        out({ sent, back, posts: page.posts() });
        """)
        self.assertEqual(r["sent"], [])
        self.assertEqual(r["back"], ["d20 = 1 Stealth"], "the same chip as before")
        moves = [p["body"] for p in r["posts"] if p["url"] == "/player-input/stage"]
        self.assertEqual(moves[1]["rolls"], [101])

    def test_held_rolls_survive_a_reload_of_their_tab(self):
        # A phone that sleeps can come back reloaded: the chips are still
        # there. Another tab doesn't get them, or both would send them.
        r = _phone("""
        await load().roll('Stealth');
        const elsewhere = load({ tab: 'b' }).chips();
        const again = load();                  // the first tab is reloaded
        const chips = again.chips();
        await again.move('I sneak.');
        out({ elsewhere, chips, posts: again.posts(), afterSending: load().chips() });
        """)
        self.assertEqual(r["elsewhere"], [])
        self.assertEqual(r["chips"], ["d20 = 1 Stealth"])
        moves = [p["body"] for p in r["posts"] if p["url"] == "/player-input/stage"]
        self.assertEqual(moves[0]["rolls"], [101])
        self.assertEqual(r["afterSending"], [])

    def test_a_roll_the_display_hands_back_stays_a_chip(self):
        # Sent with a move under another character's tab, the roll doesn't
        # go with it: the display hands it back, and its chip stays.
        r = _phone("""
        const page = load({ char: 'Mira' });
        await page.roll('Stealth');
        await page.move('I keep watch.');
        out({ chips: page.chips(), posts: page.posts() });
        """)
        moves = [p["body"] for p in r["posts"] if p["url"] == "/player-input/stage"]
        self.assertEqual(moves[0]["rolls"], [101])
        self.assertEqual(r["chips"], ["d20 = 1 Stealth"])

    def test_rolls_a_tab_held_as_text_are_let_go(self):
        # A tab that held rolls before they went as log ids reloads into
        # this page: the display takes no roll's text, so those chips would
        # go with nothing.
        r = _phone("""
        tabStores.a = { 'dnd-held-rolls': JSON.stringify(
          [{ text: 'Aldric rolls 1d20: [9] = 9 — Stealth', shown: 'd20 = 9 Stealth' }]) };
        const page = load();
        const chips = page.chips();
        await page.move('I sneak.');
        out({ chips, posts: page.posts() });
        """)
        self.assertEqual(r["chips"], [])
        moves = [p["body"] for p in r["posts"] if p["url"] == "/player-input/stage"]
        self.assertEqual(moves[0]["rolls"], [])


if __name__ == "__main__":
    unittest.main()
