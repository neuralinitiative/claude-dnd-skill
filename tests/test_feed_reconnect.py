"""The display feed must survive a reconnect.

WHY
===
Every (re)connect to `/stream` starts with a `replay_batch` of recent history,
and the page reconnects on its own whenever the stream errors (a server
restart, a dropped network, a phone waking up). Three things went wrong:

  * the page APPENDED the replay to the feed it already showed, so every
    reconnect added another copy of the transcript;
  * with Auto Narrate on, every replayed block asked `/tts` for its audio at
    once, a burst that also eats the rate limit player input shares;
  * `/stream` set its own `Transfer-Encoding: chunked`, and the server adds
    one, so the response carried the header twice.

A phone that sleeps can also come back with a stream that still looks open but
receives nothing, and no error ever fires. The page now reopens the stream when
it becomes visible after a long absence, when it is restored from the
back/forward cache, and when the network comes back.
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
DISPLAY = ROOT / "skills" / "dnd" / "display"
HTML = DISPLAY / "templates" / "index.html"
NODE = shutil.which("node")

#: The feed (typewriter and every block renderer), the TTS section that builds
#: the play bar and Auto Narrate, and the SSE connection. Each ends where the
#: next section starts.
_SLICES = {
    "feed": re.compile(r"// TYPEWRITER / TEXT RENDERING\n// ═+\n(.*?)\n// ═+\n// STATS SIDEBAR", re.S),
    "tts": re.compile(r"\n(const _TTS_VOICES_MALE.*?)\n// ═+\n// THEME PICKER", re.S),
    "stream": re.compile(r"// SSE CONNECTION\n// ═+\n(.*?)\n// ── Input-only mode", re.S),
}

#: A DOM with only what the feed touches, a virtual clock, a fake EventSource
#: for /stream, fetch and Web Audio at the network and audio boundary, and the
#: page's anchors (#text-scroll > #text-content, the meta tag that turns the
#: play bar on). Selectors the feed doesn't use throw, so a template change
#: that needs more shows up as a clear failure here.
_DOM = r"""
let __now = 1.8e12, __seq = 0;   // a real-looking epoch: 0 reads as "never" in page code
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
const __listeners = {}, __winListeners = {};
globalThis.window = globalThis;
globalThis.location = { search: '' };
globalThis.addEventListener = (t, f) => { (__winListeners[t] = __winListeners[t] || []).push(f); };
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
// Page events: the tab hidden or shown, restored from the back/forward cache,
// the network back.
function setHidden(h) { document.hidden = h; (__listeners.visibilitychange || []).forEach(f => f({ type: 'visibilitychange' })); }
function fireWindow(type, props) { (__winListeners[type] || []).forEach(f => f(Object.assign({ type }, props))); }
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
const ttsRequests = [];
globalThis.fetch = async (url) => {
  if (url === '/tts') ttsRequests.push(url);
  return { ok: true, status: 200, arrayBuffer: async () => new ArrayBuffer(4800) };
};
function _authHeaders() { return {}; }   // lives in another section of the page
const settle = async () => { for (let i = 0; i < 10; i++) await new Promise(r => setImmediate(r)); };

// The server side of /stream: each EventSource the page opens is recorded;
// send() delivers one SSE message on the newest, drop() makes it fail.
const __streams = [];
globalThis.EventSource = class {
  constructor(url) { this.url = url; this.closed = false; __streams.push(this); }
  close() { this.closed = true; }
};
const stream = () => __streams[__streams.length - 1];
const send = payload => stream().onmessage({ data: JSON.stringify(payload) });
const openStreams = () => __streams.filter(s => !s.closed).length;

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
    """Run `body` after the page's code (which opens the stream at load); it
    prints one JSON line. `before` runs ahead of the page code."""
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


#: What the server's replay holds: two narration lines, an NPC and a player.
_HISTORY = json.dumps([
    {"text": "The rain has not stopped since noon."},
    {"text": "A lantern swings above the inn door."},
    {"text": "Who goes there?", "npc": "Innkeeper"},
    {"text": "I knock twice.", "player": "Mira"},
])


def _load_app():
    spec = importlib.util.spec_from_file_location(
        "_feed_reconnect_app_under_test", DISPLAY / "dnd-display-app.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_feed_reconnect_app_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


class StreamHeaderTests(unittest.TestCase):
    """Checked on the wire, through a real server: the duplicate comes from
    the app's header plus the one Werkzeug's server adds itself."""

    def test_the_stream_says_chunked_once(self):
        from werkzeug.serving import make_server
        app = _load_app().app
        srv = make_server("127.0.0.1", 0, app, threaded=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with socket.create_connection(("127.0.0.1", srv.server_port), timeout=10) as s:
                s.sendall(b"GET /stream HTTP/1.1\r\nHost: localhost\r\n\r\n")
                head = b""
                while b"\r\n\r\n" not in head:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    head += chunk
        finally:
            srv.shutdown()
        lines = head.split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")
        self.assertTrue(lines[0].startswith("HTTP/1.1 200"), lines[0])
        te = [ln for ln in lines[1:] if ln.lower().startswith("transfer-encoding:")]
        self.assertEqual(len(te), 1, f"Transfer-Encoding headers: {te}")



class ReconnectTests(unittest.TestCase):

    def test_a_reconnect_shows_the_transcript_once(self):
        r = _run("""
        const history = %s;
        send({ replay_batch: history });
        stream().onerror();                 // the connection drops
        advance(5000);                      // the page reconnects by itself
        send({ replay_batch: history });    // and the server replays again
        console.log(JSON.stringify({
          streams: __streams.length,
          lanterns: (__feed.textContent.match(/lantern swings/g) || []).length,
          blocks: feed().length,
        }));
        """ % _HISTORY)
        self.assertEqual(r["streams"], 2, "the page did not reconnect")
        self.assertEqual(r["lanterns"], 1, "the replay was added below the old transcript")
        self.assertEqual(r["blocks"], 3)

    def test_a_replay_mid_typing_does_not_type_on_below_it(self):
        """The server's replay already holds the narration that was typing;
        the rest of the old reveal must not carry on underneath."""
        r = _run("""
        const LONG = 'Rain drums on the roof. '.repeat(12) + 'The last line ends here.';
        handleIncomingText(LONG);
        advance(1000);                      // a few words in
        stream().onerror();
        advance(5000);
        send({ replay_batch: [{ text: LONG }] });
        advance(LONG.length * charDelay + 5000);
        console.log(JSON.stringify({
          endings: (__feed.textContent.match(/The last line ends here/g) || []).length,
          kinds: __feed.children.map(c => c.className),
        }));
        """)
        self.assertEqual(r["endings"], 1, "the old reveal kept typing below the replay")
        # Exactly what a fresh page shows for that replay: the block, then
        # the replay's closing divider. Nothing left over from before.
        self.assertEqual(r["kinds"], ["dm-block", "divider"])

    def test_narration_right_after_a_replay_types_at_normal_speed(self):
        """The wipe stops the old reveal; its next tick, already scheduled,
        must not start a second typing loop on the new text."""
        r = _run("""
        handleIncomingText('Rain drums on the roof. '.repeat(12));
        advance(1000);
        stream().onerror();
        advance(5000);
        send({ replay_batch: [{ text: 'Rain drums on the roof.' }] });
        handleIncomingText('x'.repeat(60));   // the old loop's next tick is still pending
        advance(charDelay * 10);
        const typed = feed().map(b => b.ps.join('')).join('').split('x').length - 1;
        console.log(JSON.stringify({ typed }));
        """)
        self.assertLessEqual(r["typed"], 11, "two typing loops ran at once")

    def test_a_block_held_back_during_typing_is_not_shown_again_after_a_replay(self):
        """An NPC line that arrives mid-reveal waits for the typewriter. The
        replay already contains it, so the held copy must not land too."""
        r = _run("""
        const LONG = 'Rain drums on the roof. '.repeat(12);
        handleIncomingText(LONG);
        advance(500);
        renderNPCBlock('Innkeeper', 'Who goes there?', false);   // held: still typing
        stream().onerror();
        advance(3000);
        send({ replay_batch: [{ text: LONG }, { text: 'Who goes there?', npc: 'Innkeeper' }] });
        advance(15000);
        console.log(JSON.stringify({ npc: feed().filter(b => b.kind === 'npc').length }));
        """)
        self.assertEqual(r["npc"], 1)

    def test_a_reader_who_had_scrolled_up_lands_on_the_rebuilt_transcript(self):
        """The old feed and its scroll position are gone; leaving the view at
        a clamped spot in the new one, behind a 'New' pill, helps no one."""
        r = _run("""
        const history = %s;
        send({ replay_batch: history });
        userScrolledUp = true;              // the reader scrolled back
        stream().onerror();
        advance(5000);
        // the story went on while the stream was down
        send({ replay_batch: history.concat([{ text: 'The innkeeper unbars the door.' }]) });
        console.log(JSON.stringify({ end: scrolledToEnd() }));
        """ % _HISTORY)
        self.assertTrue(r["end"])

    def test_auto_narrate_reads_live_narration_but_not_the_replay(self):
        """With Auto Narrate on, each replayed block used to ask /tts for its
        audio at once, on every reconnect."""
        r = _run("""
        send({ replay_batch: %s });
        advance(1000);
        await settle();
        const afterReplay = ttsRequests.length;
        handleIncomingText('The door creaks open.\\n');
        advance(10000);
        await settle();
        console.log(JSON.stringify({ afterReplay, afterLive: ttsRequests.length }));
        """ % _HISTORY, before="localStorage.setItem('dnd_tts_auto', '1');")
        self.assertEqual(r["afterReplay"], 0, "the replay asked /tts for audio")
        self.assertEqual(r["afterLive"], 1, "live narration was not narrated")


class ResumeTests(unittest.TestCase):
    """A sleeping phone's stream can look open and receive nothing, with no
    error event, so the page has to reopen it itself."""

    def test_a_tab_shown_after_a_long_absence_reopens_the_stream(self):
        r = _run("""
        setHidden(true);  advance(5000);  setHidden(false);   // a glance away
        const afterShort = __streams.length;
        setHidden(true);  advance(60000); setHidden(false);   // the phone slept
        console.log(JSON.stringify({ afterShort, total: __streams.length, open: openStreams() }));
        """)
        self.assertEqual(r["afterShort"], 1, "a short absence reopened the stream")
        self.assertEqual(r["total"], 2, "the stream was not reopened after a long absence")
        self.assertEqual(r["open"], 1, "the old stream was left open")

    def test_a_page_restored_from_the_back_forward_cache_reopens_the_stream(self):
        r = _run("""
        fireWindow('pageshow', { persisted: false });   // a normal load
        const afterLoad = __streams.length;
        fireWindow('pageshow', { persisted: true });    // restored from the cache
        console.log(JSON.stringify({ afterLoad, total: __streams.length, open: openStreams() }));
        """)
        self.assertEqual(r["afterLoad"], 1)
        self.assertEqual(r["total"], 2)
        self.assertEqual(r["open"], 1)

    def test_the_network_coming_back_reopens_the_stream(self):
        r = _run("""
        fireWindow('online');
        console.log(JSON.stringify({ total: __streams.length, open: openStreams() }));
        """)
        self.assertEqual((r["total"], r["open"]), (2, 1))

    def test_one_wake_that_fires_several_events_reconnects_once(self):
        """A phone wake fires visibilitychange and online together; a page
        restored from the back/forward cache fires visibilitychange and
        pageshow. Each reconnect costs a full replay."""
        r = _run("""
        setHidden(true); advance(60000); setHidden(false); fireWindow('online');
        const wake = __streams.length;
        advance(60000);
        setHidden(true); advance(60000); setHidden(false); fireWindow('pageshow', { persisted: true });
        console.log(JSON.stringify({ wake, restore: __streams.length - wake }));
        """)
        self.assertEqual((r["wake"], r["restore"]), (2, 1))

    def test_a_wake_during_an_error_backoff_leaves_one_stream_open(self):
        """On wake the dead stream often errors at the same moment the page
        reopens it. Two open streams would each deliver every line twice."""
        r = _run("""
        stream().onerror();        // the dead stream fails: a retry is scheduled
        fireWindow('online');      // and the page reopens it at once
        advance(10000);            // the scheduled retry comes due
        console.log(JSON.stringify({ open: openStreams() }));
        """)
        self.assertEqual(r["open"], 1)


if __name__ == "__main__":
    unittest.main()
