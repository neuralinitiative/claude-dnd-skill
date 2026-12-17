"""A narration block that has finished typing must be finished on screen.

WHY
===
The typewriter finalises a block from an idle timer: `flushNewBlock()` adds
the block's badge and its play bar (the ▶ that reads it aloud, and the hook
Auto Narrate uses). Several paths left the newest block unfinished:

  * the idle timer was armed only when a chunk ARRIVED, for twice IDLE_GAP; a
    narration that took longer than that to type was never finalised, so its
    ▶ appeared only when the next message came, or never;
  * at Instant type speed, `instantFlush()` cancelled that timer;
  * an NPC, player or dice block arriving next closed the narration block
    without finalising it;
  * in a hidden tab the browser runs timers about once a second, so typing a
    block one character per tick took minutes.

And `flushNewBlock()` removed the typewriter's cursor element, which is the
block's last paragraph itself, so a body without a final newline lost its last
line.

Rendering a hidden tab's text at once must still keep an open italic span and
scroll the text into view, and finishing a narration and the NPC line after it
together must not make Auto Narrate play both at once.

These tests run the real feed and play-bar code from the template in node,
against a small DOM, a virtual clock and stand-ins for fetch and Web Audio, and
check what a reader would see or hear: the paragraphs of each block, whether it
has its ▶, and how many clips are playing.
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

#: The feed (typewriter and every block renderer) and the TTS section that
#: builds the play bar. Each ends where the next section's banner starts.
_SLICES = {
    "feed": re.compile(r"// TYPEWRITER / TEXT RENDERING\n// ═+\n(.*?)\n// ═+\n// STATS SIDEBAR", re.S),
    "tts": re.compile(r"\n(const _TTS_VOICES_MALE.*?)\n// ═+\n// THEME PICKER", re.S),
}

#: A DOM with only what the feed touches, a virtual clock, and the page's two
#: anchors (#text-scroll > #text-content) plus the meta tag that turns the
#: play bar on. Selectors the feed doesn't use throw, so a change to the
#: template that needs more shows up as a clear failure here.
_DOM = r"""
let __now = 0, __seq = 0;
const __timers = new Map();
globalThis.setTimeout = (fn, ms, ...a) => { const id = ++__seq; __timers.set(id, { at: __now + Math.max(0, +ms || 0), fn, a }); return id; };
globalThis.clearTimeout = id => { __timers.delete(id); };
globalThis.setInterval = () => 0;
globalThis.clearInterval = () => {};
Date.now = () => __now;
function advance(ms) {
  const end = __now + ms;
  for (;;) {
    let next = null;
    for (const [id, t] of __timers) if (t.at <= end && (!next || t.at < next[1].at)) next = [id, t];
    if (!next) break;
    __timers.delete(next[0]);
    __now = next[1].at;
    next[1].fn(...next[1].a);
  }
  __now = end;
}

class TextNode {
  constructor(t) { this.nodeType = 3; this.data = String(t); this.parentNode = null; }
  get textContent() { return this.data; }
  set textContent(v) { this.data = String(v); }
}
function __matches(el, sel) {
  const m = sel.match(/^([a-z0-9]*)((?:[#.][\w-]+)*)((?:\[[\w-]+="[^"]*"\])*)(:last-child)?$/i);
  if (!m) throw new Error('selector not supported by the test DOM: ' + sel);
  if (m[1] && el.tagName !== m[1].toUpperCase()) return false;
  for (const part of m[2].match(/[#.][\w-]+/g) || []) {
    if (part[0] === '#' ? el.id !== part.slice(1) : !el.classList.contains(part.slice(1))) return false;
  }
  for (const a of m[3].match(/\[[\w-]+="[^"]*"\]/g) || []) {
    const [, k, v] = a.match(/\[([\w-]+)="([^"]*)"\]/);
    if (el.getAttribute(k) !== v) return false;
  }
  if (m[4] && (!el.parentNode || el.parentNode.children.slice(-1)[0] !== el)) return false;
  return true;
}
function __select(root, sel) {
  sel = sel.trim();
  if (sel.startsWith(':scope >')) {
    const s = sel.slice(8).trim();
    return root.children.filter(c => __matches(c, s));
  }
  const out = [];
  const walk = n => { for (const c of n.children) { if (__matches(c, sel)) out.push(c); walk(c); } };
  walk(root);
  return out;
}
class Element {
  constructor(tag) {
    this.nodeType = 1; this.tagName = tag.toUpperCase(); this.childNodes = []; this.parentNode = null;
    this.style = {}; this.dataset = {}; this.hidden = false; this.scrollTop = 0; this.scrollHeight = 0;
    this._attrs = {}; this._cls = new Set(); this._html = '';
    const cls = this._cls;
    this.classList = {
      add: (...c) => c.forEach(x => cls.add(x)),
      remove: (...c) => c.forEach(x => cls.delete(x)),
      contains: c => cls.has(c),
      toggle: (c, f) => { const on = f === undefined ? !cls.has(c) : !!f; if (on) cls.add(c); else cls.delete(c); return on; },
    };
  }
  get className() { return [...this._cls].join(' '); }
  set className(v) { this._cls.clear(); String(v).split(/\s+/).filter(Boolean).forEach(c => this._cls.add(c)); }
  get id() { return this._attrs.id || ''; }
  set id(v) { this._attrs.id = String(v); }
  get children() { return this.childNodes.filter(n => n.nodeType === 1); }
  appendChild(n) { if (n.parentNode) n.parentNode.removeChild(n); n.parentNode = this; this.childNodes.push(n); return n; }
  removeChild(n) { const i = this.childNodes.indexOf(n); if (i >= 0) this.childNodes.splice(i, 1); n.parentNode = null; return n; }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  get textContent() { return this.childNodes.map(n => n.textContent).join(''); }
  set textContent(v) { this.childNodes.forEach(n => { n.parentNode = null; }); this.childNodes = []; if (v !== '' && v != null) this.appendChild(new TextNode(v)); }
  // The feed writes markup only into its buttons (icons) and never reads it back.
  get innerHTML() { return this._html; }
  set innerHTML(v) { this.textContent = ''; this._html = String(v); }
  setAttribute(k, v) { this._attrs[k] = String(v); }
  getAttribute(k) { return k in this._attrs ? this._attrs[k] : null; }
  removeAttribute(k) { delete this._attrs[k]; }
  cloneNode(deep) {
    const c = new Element(this.tagName);
    Object.assign(c._attrs, this._attrs); this._cls.forEach(x => c._cls.add(x)); c._html = this._html;
    if (deep) this.childNodes.forEach(n => c.appendChild(n.nodeType === 3 ? new TextNode(n.data) : n.cloneNode(true)));
    return c;
  }
  addEventListener() {}
  removeEventListener() {}
  querySelector(s) { return __select(this, s)[0] || null; }
  querySelectorAll(s) { return __select(this, s); }
}
const __html = new Element('html');
const __listeners = {};
globalThis.window = globalThis;
globalThis.addEventListener = () => {};
globalThis.document = {
  hidden: false, readyState: 'complete', documentElement: __html,
  head: __html.appendChild(new Element('head')), body: __html.appendChild(new Element('body')),
  createElement: t => new Element(t),
  createTextNode: t => new TextNode(t),
  getElementById: id => __select(__html, '#' + id)[0] || null,
  querySelector: s => __select(__html, s)[0] || null,
  querySelectorAll: s => __select(__html, s),
  addEventListener: (t, f) => { (__listeners[t] = __listeners[t] || []).push(f); },
  removeEventListener: () => {},
};
const __store = {};
globalThis.localStorage = { getItem: k => (k in __store ? __store[k] : null), setItem: (k, v) => { __store[k] = String(v); }, removeItem: k => { delete __store[k]; } };

const __meta = document.createElement('meta');
__meta.setAttribute('name', 'tts-available');
__meta.setAttribute('content', '1');
document.head.appendChild(__meta);
const __scroll = document.body.appendChild(document.createElement('div'));
__scroll.id = 'text-scroll';
const __feed = __scroll.appendChild(document.createElement('div'));
__feed.id = 'text-content';
// The scroll box grows with the text, so a scroll to the bottom is visible.
Object.defineProperty(__scroll, 'scrollHeight', { get: () => __feed.textContent.length });
const scrolledToEnd = () => __scroll.scrollTop === __scroll.scrollHeight;

// Audio at the system boundary: /tts answers with a short clip, and the
// Web Audio API records which sources are playing.
const __sources = [];
globalThis.AudioContext = class {
  constructor() { this.state = 'running'; this.destination = {}; }
  resume() { return Promise.resolve(); }
  createBuffer(ch, n) { return { getChannelData: () => new Float32Array(n) }; }
  createBufferSource() {
    const s = { playing: false, connect() {}, start() { s.playing = true; }, stop() { s.playing = false; } };
    __sources.push(s);
    return s;
  }
};
globalThis.fetch = async () => ({ ok: true, status: 200, arrayBuffer: async () => new ArrayBuffer(4800) });
function _authHeaders() { return {}; }   // lives in another section of the page
const playing = () => __sources.filter(s => s.playing).length;
const settle = async () => { for (let i = 0; i < 10; i++) await new Promise(r => setImmediate(r)); };

// What a reader sees: each narration / NPC block, its paragraphs, its ▶.
function feed() {
  return __feed.children
    .filter(b => b.classList.contains('dm-block') || b.classList.contains('npc-block'))
    .map(b => ({
      kind: b.classList.contains('npc-block') ? 'npc' : 'dm',
      ps: b.children.filter(c => c.tagName === 'P').map(p => p.textContent),
      bar: !!b.querySelector(':scope > .tts-bar'),
      badge: !!b.querySelector('.block-badge'),
    }));
}
"""


def _source() -> str:
    src = HTML.read_text(encoding="utf-8")
    parts = []
    for name, rx in _SLICES.items():
        m = rx.search(src)
        if not m:
            raise AssertionError(
                f"the {name} section is no longer where this test slices it; "
                "update _SLICES rather than deleting the test")
        parts.append(m.group(1))
    return "\n".join(parts)


def _run(body: str, before: str = ""):
    """Run `body` after the page's feed code; it prints one JSON line.
    `before` runs ahead of the page code (settings the page reads at load)."""
    if NODE is None:
        raise unittest.SkipTest("node not available")
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False,
                                     encoding="utf-8") as f:
        f.write(_DOM + "\n" + before + "\n" + _source() + "\n" + body)
        path = f.name
    try:
        r = subprocess.run([NODE, path], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
        if r.returncode != 0:
            raise AssertionError(f"node failed: {(r.stderr or '').strip()[:1500]}")
        return json.loads(r.stdout.strip().splitlines()[-1])
    finally:
        pathlib.Path(path).unlink(missing_ok=True)


class NarrationBlockFinishTests(unittest.TestCase):

    def test_a_line_without_a_final_newline_keeps_its_text(self):
        blocks = _run("""
        handleIncomingText('The door creaks open.');
        advance(8000);
        console.log(JSON.stringify(feed()));
        """)
        self.assertEqual([b["ps"] for b in blocks], [["The door creaks open."]])

    def test_a_final_newline_leaves_no_empty_paragraph(self):
        """A heredoc body ends with a newline, which opens an empty paragraph
        for the cursor. The finished block must not keep it as a blank gap."""
        blocks = _run("""
        handleIncomingText('The door creaks open.\\n');
        advance(8000);
        console.log(JSON.stringify(feed()));
        """)
        self.assertEqual([b["ps"] for b in blocks], [["The door creaks open."]])

    def test_a_long_narration_gets_its_play_bar_once_typed(self):
        """Longer than 2 x IDLE_GAP of typing: the timer set on arrival has
        long fired by the time the last character appears."""
        blocks = _run("""
        const LONG = 'The lantern gutters and the corridor narrows toward the old shrine. '.repeat(9).trim();
        handleIncomingText(LONG);
        advance(LONG.length * charDelay + 5000);
        console.log(JSON.stringify(feed()));
        """)
        self.assertEqual(len(blocks), 1)
        self.assertTrue(blocks[0]["ps"][0].endswith("old shrine."), "typing did not finish")
        self.assertTrue(blocks[0]["bar"], "the finished block has no play bar")

    def test_at_instant_type_speed_the_block_gets_its_play_bar(self):
        blocks = _run("""
        charDelay = 0;   // the Type Speed setting's "Instant"
        handleIncomingText('The road bends east.');
        advance(10000);
        console.log(JSON.stringify(feed()));
        """)
        self.assertEqual([(b["ps"], b["bar"]) for b in blocks],
                         [(["The road bends east."], True)])

    def test_narration_followed_by_an_npc_line_keeps_its_play_bar_and_badge(self):
        blocks = _run("""
        handleIncomingText('The road bends east toward the village gate.');
        advance(2000);
        renderNPCBlock('Innkeeper', 'Who goes there?', false);
        advance(10000);
        console.log(JSON.stringify(feed()));
        """)
        self.assertEqual([b["kind"] for b in blocks], ["dm", "npc"])
        self.assertTrue(blocks[0]["bar"], "the narration before the NPC line has no play bar")
        self.assertTrue(blocks[0]["badge"], "the narration before the NPC line has no badge")

    def test_narration_closed_by_an_npc_line_leaves_no_empty_paragraph(self):
        blocks = _run("""
        handleIncomingText('The road bends east.\\n');
        advance(2000);
        renderNPCBlock('Innkeeper', 'Who goes there?', false);
        advance(10000);
        console.log(JSON.stringify(feed()));
        """)
        self.assertEqual(blocks[0]["ps"], ["The road bends east."])

    def test_hiding_the_tab_inside_italics_keeps_the_rest_italic(self):
        r = _run("""
        handleIncomingText('*The wind howls through the pass.*');
        advance(4 * charDelay);          // inside the italic span
        document.hidden = true;
        advance(1000);
        const em = __feed.querySelectorAll('em');
        console.log(JSON.stringify({ em: em.map(e => e.textContent) }));
        """)
        self.assertEqual(r["em"], ["The wind howls through the pass."])

    def test_text_rendered_at_once_is_scrolled_into_view(self):
        """A hidden tab and Instant speed both skip the per-character typing,
        which is what used to keep the newest line in view."""
        for setup in ("document.hidden = true;", "charDelay = 0;"):
            with self.subTest(setup=setup):
                r = _run(setup + """
                const LONG = 'The lantern gutters and the corridor narrows toward the old shrine. '.repeat(9).trim();
                handleIncomingText(LONG);
                advance(1000);
                console.log(JSON.stringify({ end: scrolledToEnd() }));
                """)
                self.assertTrue(r["end"], "the new text was left below the fold")

    def test_auto_narrate_never_plays_two_blocks_at_once(self):
        """Narration and the NPC line after it are both finished in the same
        moment now, so Auto Narrate asks for both. The later one wins; the
        earlier one must not start on top of it when its audio arrives."""
        r = _run("""
        handleIncomingText('The road bends east toward the village gate.');
        advance(2000);
        renderNPCBlock('Innkeeper', 'Who goes there?', false);
        advance(100);
        await settle();
        console.log(JSON.stringify({ playing: playing() }));
        """, before="localStorage.setItem('dnd_tts_auto', '1');")
        self.assertEqual(r["playing"], 1)

    def test_a_hidden_tab_shows_the_whole_narration_at_once(self):
        """A hidden tab's timers run about once a second, one character per
        tick, so typing there is minutes behind. Nobody is watching it type."""
        blocks = _run("""
        document.hidden = true;
        const LONG = 'The lantern gutters and the corridor narrows toward the old shrine. '.repeat(9).trim();
        handleIncomingText(LONG);
        advance(1000);
        console.log(JSON.stringify(feed()));
        """)
        self.assertEqual(len(blocks), 1)
        self.assertTrue(blocks[0]["ps"][0].endswith("old shrine."),
                        "the hidden tab is still typing character by character")


if __name__ == "__main__":
    unittest.main()
