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

import http.client
import importlib.util
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
DISPLAY = ROOT / "skills" / "dnd" / "display"
HTML = DISPLAY / "templates" / "index.html"
NODE = shutil.which("node")

#: The feed (typewriter and every block renderer), the TTS section that builds
#: the play bar and Auto Narrate, and the SSE connection. Each ends where the
#: next section starts. The effect card's renderer lives with the sidebar's
#: effect pills.
_SLICES = {
    "feed": re.compile(r"// TYPEWRITER / TEXT RENDERING\n// ═+\n(.*?)\n// ═+\n// STATS SIDEBAR", re.S),
    "effect card": re.compile(r"\n(function renderEffectExpiredBlock\(.*?\n\})\n", re.S),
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
  addEventListener(t, f) { (this._on = this._on || {}); (this._on[t] = this._on[t] || []).push(f); }
  removeEventListener() {}
  click() { ((this._on || {}).click || []).forEach(f => f({ type: 'click', stopPropagation() {}, preventDefault() {} })); }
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
    // stop() fires onended too, a moment later, as Web Audio does.
    const s = { playing: false, connect() {}, start() { s.playing = true; },
                stop() { s.playing = false; Promise.resolve().then(() => s.onended && s.onended()); } };
    __sources.push(s);
    return s;
  }
};
const ttsRequests = [], ttsTexts = [];
globalThis.fetch = async (url, opts) => {
  if (url === '/tts') { ttsRequests.push(url); ttsTexts.push(JSON.parse(opts.body).text); }
  return { ok: true, status: 200, arrayBuffer: async () => new ArrayBuffer(4800) };
};
// The clip that is playing reaches its end.
function endClip() {
  const s = __sources.filter(x => x.playing).pop();
  if (s) { s.playing = false; if (s.onended) s.onended(); }
}
function _authHeaders() { return {}; }   // lives in another section of the page
const settle = async () => { for (let i = 0; i < 10; i++) await new Promise(r => setImmediate(r)); };

// The server side of /stream: each EventSource the page opens is recorded;
// send() delivers one SSE message on the newest, drop() makes it fail.
// As the app does, a replay carries the server's clock (`now`) and each line
// the time it was logged (`ts`); a line a test gives no time was logged a
// minute before.
const __streams = [];
globalThis.EventSource = class {
  constructor(url) { this.url = url; this.closed = false; __streams.push(this); }
  close() { this.closed = true; }
};
const stream = () => __streams[__streams.length - 1];
const send = payload => {
  if (payload.replay_batch) {
    const now = payload.now === undefined ? Date.now() : payload.now;
    const timed = i => (i && i.ts === undefined ? Object.assign({ ts: now - 60000 }, i) : i);
    payload = Object.assign({}, payload, { now, replay_batch: payload.replay_batch.map(timed) });
  }
  stream().onmessage({ data: JSON.stringify(payload) });
};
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
    {"text": "The rain has not stopped since noon.", "id": 1},
    {"text": "A lantern swings above the inn door.", "id": 2},
    {"text": "Who goes there?", "npc": "Innkeeper", "id": 3},
    {"text": "I knock twice.", "player": "Mira", "id": 4},
])

_AUTO_NARRATE = "localStorage.setItem('dnd_tts_auto', '1');"


def _load_app():
    spec = importlib.util.spec_from_file_location(
        "_feed_reconnect_app_under_test", DISPLAY / "dnd-display-app.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_feed_reconnect_app_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod



class _Display:
    """The app on a real local server, with its runtime folder and campaign
    root in a temp folder: a /chunk writes the log there. `log` seeds the log
    file the app loads at start, as after a restart."""

    def __init__(self, log=None):
        self.log = log
        self._conns = []

    def __enter__(self):
        from werkzeug.serving import make_server
        self._tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self._tmp.name)
        (root / ".runtime").mkdir()
        if self.log is not None:
            (root / ".runtime" / "text_log.json").write_text(json.dumps(self.log), encoding="utf-8")
        self._env = mock.patch.dict(os.environ, {
            "DND_CAMPAIGN_ROOT": str(root), "DND_RUNTIME_DIR": str(root / ".runtime")})
        self._env.start()
        # runtime_paths fixes the folder when first imported, so import it
        # afresh under the temp env, then put the suite's copies back.
        names = ("runtime_paths", "paths")
        saved = {n: sys.modules.pop(n) for n in names if n in sys.modules}
        try:
            mod = _load_app()
        finally:
            for n in names:
                sys.modules.pop(n, None)
            sys.modules.update(saved)
        if not pathlib.Path(mod.LOG_FILE).is_relative_to(root):
            self._env.stop()
            raise AssertionError(f"the app would write its log outside the test folder: {mod.LOG_FILE}")
        self._srv = make_server("127.0.0.1", 0, mod.app, threaded=True)
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        for c in self._conns:
            c.close()
        self._srv.shutdown()
        self._env.stop()
        self._tmp.cleanup()

    def _conn(self):
        c = http.client.HTTPConnection("127.0.0.1", self._srv.server_port, timeout=10)
        self._conns.append(c)
        return c

    def post(self, path, body):
        c = self._conn()
        c.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
        r = c.getresponse()
        r.read()
        assert r.status < 300, (path, r.status)

    def get(self, path):
        c = self._conn()
        c.request("GET", path)
        r = c.getresponse()
        body = r.read()
        assert r.status == 200, (path, r.status)
        return json.loads(body)

    def chunk(self, **body):
        """What send.py posts for one line."""
        self.post("/chunk", body)

    def stream(self):
        """Open /stream as a page does; returns a function that gives its next
        message."""
        c = self._conn()
        c.request("GET", "/stream")
        r = c.getresponse()

        def next_message():
            while True:
                line = r.readline()
                if not line:
                    raise AssertionError("the stream ended")
                if line.startswith(b"data: "):
                    return json.loads(line[6:])
                if line.startswith(b": keepalive"):   # 5 s with nothing to send
                    raise AssertionError("no message came")
        return next_message

    def replay(self):
        """The replay a page that connects now receives."""
        nxt = self.stream()
        assert "scene" in nxt()          # the server sends the scene first
        return nxt().get("replay_batch", [])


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



class ReplayIdTests(unittest.TestCase):
    """A page that had part of the story can tell, from the replay, which
    lines it missed: every logged line carries an id that only grows."""

    def test_every_replayed_line_carries_an_id_that_grows(self):
        with _Display() as d:
            d.chunk(text="The rain has not stopped since noon.")
            d.chunk(text="Who goes there?", npc="Innkeeper")
            d.chunk(text="I knock twice.", player="Mira")
            ids = [e.get("id") for e in d.replay()]
        self.assertEqual(len(ids), 3)
        self.assertTrue(all(isinstance(i, int) for i in ids), ids)
        self.assertEqual(ids, sorted(set(ids)), "ids do not grow")

    def test_awards_and_phone_rolls_carry_ids_too(self):
        with _Display() as d:
            d.chunk(text="Mira", inspiration_award="Mira")
            d.chunk(text="50 XP each", xp_award={"summary": "50 XP each"})
            d.chunk(text="Mira", milestone_award="Mira", label="Milestone")
            d.post("/player-input/dice", {"character": "Mira", "spec": "1d20"})
            ids = [e.get("id") for e in d.replay()]
        self.assertEqual(len(ids), 4)
        self.assertTrue(all(isinstance(i, int) for i in ids), ids)
        self.assertEqual(ids, sorted(set(ids)))

    def test_a_live_line_carries_the_id_the_replay_gives_it(self):
        """The page learns the newest id it showed from the live lines."""
        with _Display() as d:
            d.chunk(text="The rain has not stopped since noon.")
            live = d.stream()
            while "replay_batch" not in live():
                pass
            d.chunk(text="The innkeeper unbars the door.")
            msg = live()
            while "text" not in msg:
                msg = live()
            replayed = d.replay()[-1]
        self.assertEqual(msg["text"], "The innkeeper unbars the door.")
        self.assertEqual(msg.get("id"), replayed["id"])

    def test_ids_keep_growing_after_a_restart_with_the_clock_set_back(self):
        """A page left open across a server restart still holds the old ids;
        a new line must never get a smaller one, or the page takes it for a
        line it already had."""
        ahead = 4102444800000   # 2100-01-01 in epoch ms: logged before the clock went back
        with _Display(log=[{"text": "The rain has not stopped since noon.", "id": ahead}]) as d:
            d.chunk(text="The innkeeper unbars the door.")
            ids = [e.get("id") for e in d.replay()]
        self.assertEqual(ids[0], ahead)
        self.assertGreater(ids[1], ahead)

    def test_live_lines_go_out_in_id_order(self):
        """The page keeps the newest id it received as a watermark, so a line
        sent after a newer one would count as one it already had."""
        n = 24
        with _Display() as d:
            live = d.stream()
            while "replay_batch" not in live():
                pass
            posts = [threading.Thread(target=d.chunk, kwargs={"text": f"Line {i}."}) for i in range(n)]
            for t in posts:
                t.start()
            for t in posts:
                t.join()
            ids = []
            while len(ids) < n:
                msg = live()
                if "text" in msg:
                    ids.append(msg["id"])
        self.assertEqual(ids, sorted(ids))

    def test_a_page_connecting_to_an_empty_log_still_gets_a_replay(self):
        """An empty replay tells the page it has the whole log, so lines it
        misses after that count as missed; and it clears a feed left over
        from before a /clear the page slept through."""
        with _Display() as d:
            nxt = d.stream()
            self.assertIn("scene", nxt())
            self.assertEqual(nxt().get("replay_batch"), [])

    def test_the_replay_carries_the_server_clock_and_each_line_its_time(self):
        """The page reads only missed lines from the last ten minutes, timed
        on the server's clock. The id cannot time them: after a restart with
        the clock set back it goes on from the log, ahead of the clock."""
        ahead = 4102444800000   # 2100-01-01 in epoch ms
        with _Display(log=[{"text": "The rain has not stopped since noon.", "id": ahead}]) as d:
            start = time.time() * 1000
            d.chunk(text="The innkeeper unbars the door.")
            nxt = d.stream()
            self.assertIn("scene", nxt())
            msg = nxt()
            end = time.time() * 1000
        line = msg["replay_batch"][-1]
        self.assertGreater(line["id"], ahead)
        self.assertTrue(start - 1 <= line.get("ts", 0) <= end + 1, line)
        self.assertTrue(line["ts"] <= msg.get("now", 0) <= end + 1, msg.get("now"))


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


class CatchUpTests(unittest.TestCase):
    """With Auto Narrate on, a phone that slept through part of a scene gets
    that narration only from the replay. It reads the replayed narration
    newer than the newest line it had, and nothing older."""

    def test_after_a_reconnect_auto_narrate_reads_what_came_while_the_stream_was_down(self):
        r = _run("""
        const history = %s;
        send({ replay_batch: history });                    // a fresh page reads none of it
        send({ text: 'The door creaks open.\\n', id: 5 });  // live
        advance(10000); await settle(); endClip();
        stream().onerror(); advance(5000);                  // the phone slept; the page reconnects
        send({ replay_batch: history.concat([
          { text: 'The door creaks open.', id: 5 },
          { text: 'The innkeeper steps into the rain.', id: 6 },
        ]) });
        advance(1000); await settle();
        console.log(JSON.stringify({ read: ttsTexts }));
        """ % _HISTORY, before=_AUTO_NARRATE)
        self.assertEqual(len(r["read"]), 2, r["read"])
        self.assertIn("The door creaks open.", r["read"][0])
        self.assertEqual(r["read"][1], "The innkeeper steps into the rain.")

    def test_a_page_opened_on_an_empty_log_reads_what_it_missed(self):
        r = _run("""
        send({ replay_batch: [] });          // a new campaign: nothing logged yet
        const shown = __feed.children.length;
        stream().onerror(); advance(5000);
        send({ replay_batch: [{ text: 'The innkeeper steps into the rain.', id: 1 }] });
        advance(1000); await settle();
        console.log(JSON.stringify({ shown, read: ttsTexts }));
        """, before=_AUTO_NARRATE)
        self.assertEqual(r["shown"], 0, "an empty replay left something in the feed")
        self.assertEqual(r["read"], ["The innkeeper steps into the rain."])

    def test_missed_blocks_are_read_one_after_another(self):
        """One clip at a time, each asked for when the one before ends: a
        new clip cuts off the one playing, so asking for all at once played
        only the last."""
        r = _run("""
        const history = %s;
        send({ replay_batch: history });
        stream().onerror(); advance(5000);
        send({ replay_batch: history.concat([
          { text: 'The innkeeper steps into the rain.', id: 5 },
          { text: 'Back so soon?', npc: 'Innkeeper', id: 6 },
          { text: 'I knock again.', player: 'Mira', id: 7 },
          { text: 'A bolt slides back.', id: 8 },
        ]) });
        const asked = [];
        for (let i = 0; i < 4; i++) {
          advance(1000); await settle();
          asked.push(ttsTexts.length);
          endClip();
        }
        console.log(JSON.stringify({ asked, read: ttsTexts }));
        """ % _HISTORY, before=_AUTO_NARRATE)
        self.assertEqual(r["asked"], [1, 2, 3, 3], "clips were not asked for one at a time")
        self.assertEqual(r["read"][0], "The innkeeper steps into the rain.")
        self.assertIn("Back so soon?", r["read"][1])
        self.assertEqual(r["read"][2], "A bolt slides back.")

    def test_the_browser_voice_reads_missed_blocks_in_order_too(self):
        """With no server voice (/tts answers 503), the page speaks with the
        browser's own voice; the catch-up goes on from each spoken block."""
        r = _run("""
        const history = %s;
        send({ replay_batch: history });
        stream().onerror(); advance(5000);
        send({ replay_batch: history.concat([
          { text: 'The innkeeper steps into the rain.', id: 5 },
          { text: 'Back so soon?', npc: 'Innkeeper', id: 6 },
        ]) });
        advance(1000); await settle();
        const first = __spoken.map(u => u.text);
        __spoken[__spoken.length - 1].onend();   // the browser finishes speaking it
        advance(1000); await settle();
        console.log(JSON.stringify({ first, all: __spoken.map(u => u.text) }));
        """ % _HISTORY, before=_AUTO_NARRATE + """
        const __spoken = [];
        globalThis.speechSynthesis = { speaking: false, pending: false, getVoices: () => [],
                                       cancel() {}, speak(u) { __spoken.push(u); } };
        globalThis.SpeechSynthesisUtterance = class { constructor(t) { this.text = t; } };
        globalThis.fetch = async () => ({ ok: false, status: 503, arrayBuffer: async () => new ArrayBuffer(0) });
        """)
        self.assertEqual(r["first"], ["The innkeeper steps into the rain."])
        self.assertEqual(len(r["all"]), 2, r["all"])
        self.assertIn("Back so soon?", r["all"][1])

    def test_a_block_that_fails_to_play_does_not_stop_the_catch_up(self):
        """No browser voice to fall back on, and /tts fails once (a 502)."""
        r = _run("""
        const history = %s;
        send({ replay_batch: history });
        stream().onerror(); advance(5000);
        send({ replay_batch: history.concat([
          { text: 'The innkeeper steps into the rain.', id: 5 },
          { text: 'A bolt slides back.', id: 6 },
        ]) });
        advance(1000); await settle();
        console.log(JSON.stringify({ read: ttsTexts }));
        """ % _HISTORY, before=_AUTO_NARRATE + """
        const __realFetch = globalThis.fetch;
        let __failures = 1;
        globalThis.fetch = async (url, opts) => {
          if (url === '/tts' && __failures-- > 0) {
            ttsTexts.push(JSON.parse(opts.body).text);
            return { ok: false, status: 502, arrayBuffer: async () => new ArrayBuffer(0) };
          }
          return __realFetch(url, opts);
        };
        """)
        self.assertEqual(r["read"], ["The innkeeper steps into the rain.", "A bolt slides back."])

    def test_the_catch_up_waits_for_the_clip_already_playing(self):
        r = _run("""
        const history = %s;
        send({ replay_batch: history });
        send({ text: 'The door creaks open.\\n', id: 5 });
        advance(10000); await settle();        // read aloud: its clip is playing
        stream().onerror(); advance(2000);     // a network blip; the clip plays on
        send({ replay_batch: history.concat([
          { text: 'The door creaks open.', id: 5 },
          { text: 'The innkeeper steps into the rain.', id: 6 },
        ]) });
        advance(1000); await settle();
        const during = { asked: ttsTexts.length, playing: __sources.filter(s => s.playing).length };
        endClip(); advance(1000); await settle();
        console.log(JSON.stringify({ during, read: ttsTexts }));
        """ % _HISTORY, before=_AUTO_NARRATE)
        self.assertEqual(r["during"], {"asked": 1, "playing": 1}, "the catch-up cut off the clip playing")
        self.assertEqual(r["read"], ["The door creaks open.", "The innkeeper steps into the rain."])

    def test_a_second_reconnect_keeps_the_blocks_not_read_yet(self):
        """Wi-Fi often comes back a few seconds after the screen: the
        `online` event reconnects again in the middle of the catch-up."""
        r = _run("""
        const history = %s;
        const after = history.concat([
          { text: 'The innkeeper steps into the rain.', id: 5 },
          { text: 'Back so soon?', npc: 'Innkeeper', id: 6 },
          { text: 'A bolt slides back.', id: 7 },
        ]);
        send({ replay_batch: history });
        stream().onerror(); advance(5000);
        send({ replay_batch: after });
        advance(1000); await settle();          // the first missed block is playing
        stream().onerror(); advance(3000);      // and the stream drops again
        send({ replay_batch: after });
        for (let i = 0; i < 4; i++) { advance(1000); await settle(); endClip(); }
        console.log(JSON.stringify({ read: ttsTexts }));
        """ % _HISTORY, before=_AUTO_NARRATE)
        self.assertEqual(len(r["read"]), 3, r["read"])
        self.assertEqual(r["read"][0], "The innkeeper steps into the rain.")
        self.assertIn("Back so soon?", r["read"][1])
        self.assertEqual(r["read"][2], "A bolt slides back.")

    def test_narration_still_typing_when_the_feed_is_rebuilt_is_read(self):
        """A locked phone stops typing mid-reveal; the wake reconnect wipes the
        unfinished block before it got its play bar, so it was never read."""
        r = _run("""
        const history = %s;
        const LONG = 'Rain drums on the roof. '.repeat(12) + 'The last line ends here.';
        send({ replay_batch: history });
        send({ text: LONG, id: 5 });
        advance(1000);                          // a few words in
        stream().onerror(); advance(1000);      // the wake reconnect
        send({ replay_batch: history.concat([{ text: LONG, id: 5 }]) });
        advance(1000); await settle();
        console.log(JSON.stringify({ read: ttsTexts.map(t => t.slice(-24)) }));
        """ % _HISTORY, before=_AUTO_NARRATE)
        self.assertEqual(r["read"], ["The last line ends here."])

    def test_an_npc_line_held_back_when_the_feed_is_rebuilt_is_read(self):
        """An NPC line waits for the typewriter; a wipe before it was shown
        means it was never offered either."""
        r = _run("""
        const history = %s;
        const LONG = 'Rain drums on the roof. '.repeat(12) + 'The last line ends here.';
        send({ replay_batch: history });
        send({ text: LONG, id: 5 });
        advance(500);
        send({ text: 'Back so soon?', npc: 'Innkeeper', id: 6 });   // held: still typing
        stream().onerror(); advance(1000);
        send({ replay_batch: history.concat([{ text: LONG, id: 5 }, { text: 'Back so soon?', npc: 'Innkeeper', id: 6 }]) });
        for (let i = 0; i < 3; i++) { advance(1000); await settle(); endClip(); }
        console.log(JSON.stringify({ read: ttsTexts.map(t => t.slice(-24)) }));
        """ % _HISTORY, before=_AUTO_NARRATE)
        self.assertEqual(len(r["read"]), 2, r["read"])
        self.assertEqual(r["read"][0], "The last line ends here.")
        self.assertIn("Back so soon?", r["read"][1])

    def test_a_milestone_spend_is_not_shown_or_read_as_narration(self):
        """Live, a spend shows no block; the replay drew it as narration,
        and the catch-up would read its name aloud."""
        r = _run("""
        const history = %s;
        send({ replay_batch: history });
        stream().onerror(); advance(5000);
        send({ replay_batch: history.concat([
          { milestone_spend: 'Mira', label: 'Milestone', text: 'Mira', id: 5 },
          { text: 'The innkeeper steps into the rain.', id: 6 },
        ]) });
        for (let i = 0; i < 3; i++) { advance(1000); await settle(); endClip(); }
        console.log(JSON.stringify({ read: ttsTexts, blocks: feed().length }));
        """ % _HISTORY, before=_AUTO_NARRATE)
        self.assertEqual(r["read"], ["The innkeeper steps into the rain."])
        self.assertEqual(r["blocks"], 4, "the spend was drawn as a block")

    def test_a_clear_ends_the_catch_up(self):
        """/dnd new clears the display; the old campaign's missed blocks must
        not go on being read over the new, empty feed."""
        r = _run("""
        const history = %s;
        send({ replay_batch: history });
        stream().onerror(); advance(5000);
        send({ replay_batch: history.concat([
          { text: 'The innkeeper steps into the rain.', id: 5 },
          { text: 'A bolt slides back.', id: 6 },
        ]) });
        advance(1000); await settle();          // the first missed block is playing
        send({ clear: true });
        advance(2000); await settle();
        endClip(); advance(1000); await settle();
        console.log(JSON.stringify({ read: ttsTexts }));
        """ % _HISTORY, before=_AUTO_NARRATE + """
        // the sidebar and the phone's strip the clear handler also resets
        // live in other sections
        const _playerData = {};
        const _sidebarBtn = document.createElement('button');
        function _setSidebarVisible() {}
        function _renderPhoneLive() {}
        """)
        self.assertEqual(r["read"], ["The innkeeper steps into the rain."])

    def test_a_clip_that_never_loads_does_not_hold_up_the_catch_up(self):
        """After a sleep, the /tts request of the clip that was loading can
        hang on a dead socket; waiting for its end would wait forever."""
        r = _run("""
        const history = %s;
        send({ replay_batch: history });
        send({ text: 'The door creaks open.\\n', id: 5 });
        advance(10000); await settle();        // its /tts request never answers
        stream().onerror(); advance(2000);
        send({ replay_batch: history.concat([
          { text: 'The door creaks open.', id: 5 },
          { text: 'The innkeeper steps into the rain.', id: 6 },
        ]) });
        advance(1000); await settle();
        console.log(JSON.stringify({ read: ttsTexts }));
        """ % _HISTORY, before=_AUTO_NARRATE + """
        const __realFetch = globalThis.fetch;
        let __hang = 1;
        globalThis.fetch = (url, opts) => {
          if (url === '/tts' && __hang-- > 0) { ttsTexts.push(JSON.parse(opts.body).text); return new Promise(() => {}); }
          return __realFetch(url, opts);
        };
        """)
        self.assertEqual(r["read"], ["The door creaks open.", "The innkeeper steps into the rain."])

    def test_a_clip_frozen_by_the_sleep_does_not_hold_up_the_catch_up(self):
        """iOS suspends audio while the phone sleeps; the clip that was
        playing then never reports its end."""
        r = _run("""
        const history = %s;
        send({ replay_batch: history });
        send({ text: 'The door creaks open.\\n', id: 5 });
        advance(10000); await settle();        // playing
        _ttsCtx.state = 'interrupted';          // the phone sleeps
        stream().onerror(); advance(2000);
        send({ replay_batch: history.concat([
          { text: 'The door creaks open.', id: 5 },
          { text: 'The innkeeper steps into the rain.', id: 6 },
        ]) });
        advance(1000); await settle();
        console.log(JSON.stringify({ read: ttsTexts }));
        """ % _HISTORY, before=_AUTO_NARRATE)
        self.assertEqual(r["read"], ["The door creaks open.", "The innkeeper steps into the rain."])

    def test_a_block_with_nothing_to_read_does_not_stop_the_catch_up(self):
        """A line of markdown marks only (an empty `****`) renders no words."""
        r = _run("""
        const history = %s;
        send({ replay_batch: history });
        stream().onerror(); advance(5000);
        send({ replay_batch: history.concat([
          { text: 'The innkeeper steps into the rain.', id: 5 },
          { text: '****', id: 6 },
          { text: 'A bolt slides back.', id: 7 },
        ]) });
        for (let i = 0; i < 3; i++) { advance(1000); await settle(); endClip(); }
        console.log(JSON.stringify({ read: ttsTexts }));
        """ % _HISTORY, before=_AUTO_NARRATE)
        self.assertEqual(r["read"], ["The innkeeper steps into the rain.", "A bolt slides back."])

    def test_tapping_stop_ends_the_catch_up(self):
        r = _run("""
        const history = %s;
        send({ replay_batch: history });
        stream().onerror(); advance(5000);
        send({ replay_batch: history.concat([
          { text: 'The innkeeper steps into the rain.', id: 5 },
          { text: 'Back so soon?', npc: 'Innkeeper', id: 6 },
        ]) });
        advance(1000); await settle();
        __feed.querySelectorAll('.tts-play-btn').find(b => b.classList.contains('tts-playing')).click();
        advance(1000); await settle();
        send({ text: 'The bolt stays shut.\\n', id: 7 });   // later, live narration
        advance(10000); await settle();
        endClip(); advance(1000); await settle();             // and it plays to its end
        console.log(JSON.stringify({ read: ttsTexts }));
        """ % _HISTORY, before=_AUTO_NARRATE)
        self.assertEqual(r["read"], ["The innkeeper steps into the rain.", "The bolt stays shut."])

    def test_live_narration_takes_over_from_the_catch_up(self):
        """New narration cuts off the missed block playing, as it cuts off
        any clip; the older missed blocks don't come back after it."""
        r = _run("""
        const history = %s;
        send({ replay_batch: history });
        stream().onerror(); advance(5000);
        send({ replay_batch: history.concat([
          { text: 'The innkeeper steps into the rain.', id: 5 },
          { text: 'Back so soon?', npc: 'Innkeeper', id: 6 },
        ]) });
        advance(1000); await settle();
        send({ text: 'The bolt stays shut.\\n', id: 7 });   // live, mid catch-up
        advance(10000); await settle();
        endClip(); advance(1000); await settle();
        console.log(JSON.stringify({ read: ttsTexts }));
        """ % _HISTORY, before=_AUTO_NARRATE)
        self.assertEqual(r["read"], ["The innkeeper steps into the rain.", "The bolt stays shut."])


class CatchUpCapTests(unittest.TestCase):
    """Each block read is a paid /tts call, and a phone that sat in a pocket
    would otherwise read the whole stretch on unlock: the catch-up reads at
    most the five newest missed blocks, and only those from the last ten
    minutes. The older missed blocks stay on screen, unread."""

    def test_a_30_minute_sleep_reads_only_the_five_newest_missed_blocks(self):
        """20 blocks missed, one every 90 s: the newest five, all from the
        last ten minutes, are read, oldest first."""
        r = _run("""
        const history = %s;
        send({ replay_batch: history });
        stream().onerror(); advance(5000);
        const now = Date.now();                 // the server's clock at the reconnect
        const missed = Array.from({ length: 20 }, (_, i) => ({
          text: 'Block ' + (i + 1) + '.', id: 5 + i, ts: now - (20 - i) * 90000 }));   // 30 min .. 90 s ago
        send({ replay_batch: history.concat(missed), now });
        for (let i = 0; i < 25; i++) { advance(1000); await settle(); endClip(); }
        console.log(JSON.stringify({ read: ttsTexts, shown: feed().length }));
        """ % _HISTORY, before=_AUTO_NARRATE)
        self.assertEqual(r["read"], ["Block 16.", "Block 17.", "Block 18.", "Block 19.", "Block 20."])
        self.assertEqual(r["shown"], 3 + 20, "the unread missed blocks left the screen")

    def test_missed_blocks_older_than_ten_minutes_are_not_read(self):
        """Of 20 missed blocks only the last two are recent: only they are read."""
        r = _run("""
        const history = %s;
        send({ replay_batch: history });
        stream().onerror(); advance(5000);
        const now = Date.now();
        const ago = i => i < 18 ? (30 - i) * 60000 : (20 - i) * 120000;   // 30..13 min, then 4 and 2 min
        const missed = Array.from({ length: 20 }, (_, i) => ({
          text: 'Block ' + (i + 1) + '.', id: 5 + i, ts: now - ago(i) }));
        send({ replay_batch: history.concat(missed), now });
        for (let i = 0; i < 25; i++) { advance(1000); await settle(); endClip(); }
        console.log(JSON.stringify({ read: ttsTexts }));
        """ % _HISTORY, before=_AUTO_NARRATE)
        self.assertEqual(r["read"], ["Block 19.", "Block 20."])

    def test_ids_ahead_of_the_clock_do_not_lift_the_ten_minute_limit(self):
        """After a restart with the clock set back, ids go on from the log,
        one more than the last: ahead of the clock, and no longer a time."""
        r = _run("""
        const ahead = 4102444800000;            // 2100-01-01 in epoch ms
        const now = Date.now();
        const history = [{ text: 'The rain has not stopped since noon.', id: ahead, ts: now - 40 * 60000 }];
        send({ replay_batch: history, now });
        stream().onerror(); advance(5000);
        send({ replay_batch: history.concat([
          { text: 'A lantern swings above the inn door.', id: ahead + 1, ts: now - 25 * 60000 },
          { text: 'The innkeeper steps into the rain.', id: ahead + 2, ts: now - 60000 },
        ]), now });
        for (let i = 0; i < 4; i++) { advance(1000); await settle(); endClip(); }
        console.log(JSON.stringify({ read: ttsTexts }));
        """, before=_AUTO_NARRATE)
        self.assertEqual(r["read"], ["The innkeeper steps into the rain."])

    def test_a_phone_whose_clock_is_off_still_reads_the_last_ten_minutes(self):
        """The ten minutes run on the server's clock, sent with the replay."""
        r = _run("""
        const history = %s;
        const now = Date.now() - 3600000;       // the server's clock: the phone's is an hour ahead
        send({ replay_batch: history, now });
        stream().onerror(); advance(5000);
        send({ replay_batch: history.concat([
          { text: 'A bolt slides back.', id: 5, ts: now - 20 * 60000 },
          { text: 'The innkeeper steps into the rain.', id: 6, ts: now - 60000 },
        ]), now });
        for (let i = 0; i < 4; i++) { advance(1000); await settle(); endClip(); }
        console.log(JSON.stringify({ read: ttsTexts }));
        """ % _HISTORY, before=_AUTO_NARRATE)
        self.assertEqual(r["read"], ["The innkeeper steps into the rain."])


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



class EffectCardTests(unittest.TestCase):
    """The amber card for an effect that ends was only broadcast, never
    logged, so a replay that rebuilds the feed dropped it."""

    def test_an_effect_that_runs_out_is_kept_in_the_replay(self):
        with _Display() as d:
            d.post("/stats", {"players": [{"name": "Mira", "effects": [
                {"name": "Bless", "duration_type": "rounds", "duration_remaining": 1, "concentration": True}]}]})
            d.post("/stats", {"turn_order": {"current": "Mira", "order": ["Mira"]}})   # her turn: it ends
            cards = [e for e in d.replay() if "effect_expired" in e]
        self.assertEqual(len(cards), 1, cards)
        self.assertEqual(cards[0]["effect_expired"],
                         {"owner": "Mira", "name": "Bless", "was_concentration": True})
        self.assertIsInstance(cards[0].get("id"), int)

    def test_an_effect_card_stays_out_of_the_session_tail(self):
        """/dnd load replays the tail through send.py, which has no flag for
        the card: it would come back as narration, about a past session."""
        with _Display() as d:
            d.post("/stats", {"players": [{"name": "Mira", "effects": [
                {"name": "Bless", "duration_type": "rounds", "duration_remaining": 1}]}]})
            d.post("/stats", {"turn_order": {"current": "Mira", "order": ["Mira"]}})
            health = d.get("/health")
        self.assertEqual((health["text_log"], health["tail_buffer"]), (1, 0))

    def test_effect_cards_leave_dm_help_its_ten_lines_of_scene(self):
        """DM help gives the tutor the newest ten logged lines as the scene;
        a card has no text and must not take one of those places."""
        log = [{"text": f"Line {i}.", "id": i} for i in range(1, 11)]
        log += [{"effect_expired": {"owner": "Mira", "name": n, "was_concentration": False}, "id": 10 + k}
                for k, n in enumerate(["Bless", "Shield of Faith", "Hunter's Mark"], 1)]
        with tempfile.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / "text_log.json").write_text(json.dumps(log), encoding="utf-8")
            saved_path = list(sys.path)
            with mock.patch.dict(os.environ, {"DND_RUNTIME_DIR": tmp}):
                try:
                    spec = importlib.util.spec_from_file_location("_dm_help_under_test", DISPLAY / "dm_help.py")
                    dm_help = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(dm_help)
                finally:
                    sys.path[:] = saved_path
                self.assertTrue(pathlib.Path(dm_help.LOG_FILE).is_relative_to(tmp))
                scene = dm_help.get_recent_display(10)
        self.assertEqual(scene.count("[DM] Line"), 10, scene)

    def test_two_pages_ending_the_same_countdown_leave_one_card(self):
        """Every open page posts /effects/expire when its countdown reaches
        zero; only the post that ended the effect makes a card."""
        with _Display() as d:
            d.post("/stats", {"players": [{"name": "Mira", "effects": [
                {"name": "Bless", "duration_type": "minutes", "started_at": 0, "duration_seconds": 60}]}]})
            d.post("/effects/expire", {"owner": "Mira", "name": "Bless"})   # the TV
            d.post("/effects/expire", {"owner": "Mira", "name": "Bless"})   # a phone
            cards = [e["effect_expired"] for e in d.replay() if "effect_expired" in e]
        self.assertEqual(cards, [{"owner": "Mira", "name": "Bless", "was_concentration": False}])

    def test_a_replayed_effect_card_is_shown_and_not_read(self):
        r = _run("""
        const history = %s;
        send({ replay_batch: history });
        stream().onerror(); advance(5000);
        send({ replay_batch: history.concat([
          { effect_expired: { owner: 'Mira', name: 'Bless', was_concentration: true }, id: 5 },
          { text: 'The innkeeper steps into the rain.', id: 6 },
        ]) });
        for (let i = 0; i < 3; i++) { advance(1000); await settle(); endClip(); }
        console.log(JSON.stringify({
          cards: __feed.querySelectorAll('.effect-expired-block').map(b => b.textContent),
          read: ttsTexts,
        }));
        """ % _HISTORY, before=_AUTO_NARRATE)
        self.assertEqual(r["cards"], ["◈ Bless (Mira) — concentration ends"])
        self.assertEqual(r["read"], ["The innkeeper steps into the rain."])


if __name__ == "__main__":
    unittest.main()
