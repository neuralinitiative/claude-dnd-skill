"""A failed narration clip says why it failed.

WHY
===
Every failure of `/tts` looked the same to the page: a status code, then the
browser's own voice (or, on a browser without one, "TTS 502" on the button for
three seconds). A Gemini quota that was used up for the day, the display's own
per-minute limit, a key that was never configured and Gemini having a bad
moment all needed different things from the player or the DM, and none of them
was told which one it was. Gemini's own 429 even came back as a 502, so it
could not be told apart from a real upstream error at all.

Now `/tts` names the reason in an `X-TTS-Reason` header (and, for a quota,
when to try again in `Retry-After`), logs a `[tts] FAIL` line, and the page
puts the reason in the play button's tooltip and in a toast.

The server is driven through its route with only the network faked: Gemini's
HTTP call answers the way Gemini does. The page is driven through node with a
small DOM, with `/tts` answering the way the route does.
"""
from __future__ import annotations

import base64
import contextlib
import email.message
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
DISPLAY = ROOT / "skills" / "dnd" / "display"
SCRIPTS = ROOT / "skills" / "dnd" / "scripts"

KEY = "AIzaTestKey-not-a-real-one_0123456789"


def _load_app(tmp: str):
    """Import the display app with its runtime state in `tmp`."""
    saved_env = {k: os.environ.get(k) for k in ("DND_RUNTIME_DIR", "DND_CAMPAIGN_ROOT")}
    # runtime_paths fixes the folder when first imported, so import it (and
    # paths) afresh under the temp env, then put the suite's copies back.
    names = ("runtime_paths", "paths")
    saved = {n: sys.modules.pop(n) for n in names if n in sys.modules}
    os.environ["DND_CAMPAIGN_ROOT"] = tmp
    os.environ["DND_RUNTIME_DIR"] = os.path.join(tmp, ".runtime")
    sys.path.insert(0, str(DISPLAY))
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location(
            "dndapp_tts_failure_reasons", DISPLAY / "dnd-display-app.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
    except Exception as exc:                          # flask/deps absent
        raise unittest.SkipTest(f"display app not importable: {exc}")
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        for n in names:
            sys.modules.pop(n, None)
        sys.modules.update(saved)
    if not pathlib.Path(m.LOG_FILE).resolve().is_relative_to(pathlib.Path(tmp).resolve()):
        raise AssertionError(f"the app would write its log outside the test folder: {m.LOG_FILE}")
    return m


def _gemini_refuses(code: int, body: bytes = b"", headers: dict | None = None):
    """A stand-in for Gemini's HTTP call that answers with an error status."""
    def fake_urlopen(req, timeout=None):
        hdrs = email.message.Message()
        for k, v in (headers or {}).items():
            hdrs[k] = v
        raise urllib.error.HTTPError(req.full_url, code, "refused", hdrs, io.BytesIO(body))
    return fake_urlopen


class _FakeResponse(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _gemini_speaks(req, timeout=None):
    """A stand-in for Gemini's HTTP call that answers with a short clip."""
    pcm = b"\x00\x00" * 240
    return _FakeResponse(json.dumps({"candidates": [{"content": {"parts": [
        {"inlineData": {"data": base64.b64encode(pcm).decode("ascii")}}]}}]}).encode("utf-8"))


def _quota_body(retry_delay: str | None) -> bytes:
    """Gemini's 429 body: a QuotaFailure, and a RetryInfo when it knows when."""
    details = [{"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": []}]
    if retry_delay is not None:
        details.append({"@type": "type.googleapis.com/google.rpc.RetryInfo",
                        "retryDelay": retry_delay})
    return json.dumps({"error": {
        "code": 429, "status": "RESOURCE_EXHAUSTED",
        "message": "You exceeded your current quota.", "details": details}}).encode("utf-8")


class RouteReasonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        try:
            cls.m = _load_app(cls.tmp)
        except BaseException:
            shutil.rmtree(cls.tmp, ignore_errors=True)
            raise
        if cls.m._tts is None:
            shutil.rmtree(cls.tmp, ignore_errors=True)
            raise unittest.SkipTest("tts module unavailable")
        cls.client = cls.m.app.test_client()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        env = mock.patch.dict(os.environ, {"DND_TTS_KEY": KEY, "DND_TTS_CACHE_MB": "0"})
        env.start()
        self.addCleanup(env.stop)

    def _tts_with(self, fake_urlopen, ip: str = "192.0.2.50"):
        with mock.patch.object(self.m._tts.urllib.request, "urlopen", fake_urlopen):
            return self.client.post("/tts", json={"text": "The door creaks open."},
                                    environ_base={"REMOTE_ADDR": ip})

    def test_the_displays_own_limit_is_a_429_that_says_rate(self):
        """Not Gemini's quota: waiting a minute fixes it, a new key does not."""
        phone = "192.0.2.60"
        for _ in range(60):
            self.assertEqual(self._tts_with(_gemini_speaks, phone).status_code, 200)
        r = self._tts_with(_gemini_speaks, phone)
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.headers.get("X-TTS-Reason"), "rate")

    def test_a_used_up_gemini_quota_is_a_429_that_says_when_to_try_again(self):
        r = self._tts_with(_gemini_refuses(429, _quota_body("37s")))
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.headers.get("X-TTS-Reason"), "quota")
        self.assertEqual(r.headers.get("Retry-After"), "37")

    def test_no_key_is_still_a_503_and_says_so(self):
        """503 stays the status: the page stops asking the server for the rest
        of the session on exactly that code."""
        env = {k: v for k, v in os.environ.items() if k not in ("DND_TTS_KEY", "GEMINI_API_KEY")}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(self.m._tts, "KEY_FILE", pathlib.Path(self.tmp) / "absent.key"):
            r = self._tts_with(_gemini_speaks)
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.headers.get("X-TTS-Reason"), "no key")

    def test_any_other_gemini_failure_is_an_upstream_502(self):
        for code in (400, 403, 500, 503):
            with self.subTest(code=code):
                r = self._tts_with(_gemini_refuses(code, b'{"error": {"code": %d}}' % code))
                self.assertEqual(r.status_code, 502)
                self.assertEqual(r.headers.get("X-TTS-Reason"), "upstream")

    def test_a_failure_is_logged_with_its_reason_and_geminis_words(self):
        """The page tells the player that the display's log says why; it must."""
        cases = (
            (_gemini_refuses(429, _quota_body("37s")), "quota", "37"),
            (_gemini_refuses(403, b'{"error": {"message": "Billing is not enabled"}}'),
             "upstream", "Billing is not enabled"),
        )
        for fake, reason, words in cases:
            with self.subTest(reason=reason):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self._tts_with(fake)
                lines = [ln for ln in err.getvalue().splitlines() if ln.startswith("[tts] FAIL")]
                self.assertEqual(len(lines), 1, err.getvalue())
                self.assertIn(f"reason={reason}", lines[0])
                self.assertIn(words, lines[0])

    def test_the_log_entry_is_one_line_when_gemini_pretty_prints_its_error(self):
        """Gemini's error bodies are indented JSON; the log is read a line at
        a time."""
        cases = (
            (403, json.dumps({"error": {"code": 403, "message": "Billing is not enabled",
                                        "status": "PERMISSION_DENIED"}}, indent=2),
             '"message": "Billing is not enabled"'),
            (429, json.dumps(json.loads(_quota_body("37s")), indent=2), "retry in 37s"),
        )
        for code, body, words in cases:
            with self.subTest(code=code):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self._tts_with(_gemini_refuses(code, body.encode("utf-8")))
                lines = err.getvalue().splitlines()
                self.assertEqual(len(lines), 1, err.getvalue())
                self.assertTrue(lines[0].startswith("[tts] FAIL"), lines[0])
                self.assertIn(words, lines[0])

    def test_a_fractional_retry_delay_rounds_up(self):
        """Rounding down would tell the page to come back too early, and a
        delay under a second would vanish altogether."""
        for delay, want in (("36.2s", "37"), ("0.4s", "1")):
            with self.subTest(delay=delay):
                r = self._tts_with(_gemini_refuses(429, _quota_body(delay)))
                self.assertEqual(r.headers.get("Retry-After"), want)

    def test_a_delay_that_is_not_a_wait_is_ignored(self):
        """Still a quota, never a crash, and no made-up Retry-After."""
        cases = (
            ({"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, None),   # an HTTP date
            ({"Retry-After": "-5"}, None),
            ({}, "soon"),
            ({}, "-5s"),
            ({}, "1e999s"),
        )
        for headers, delay in cases:
            with self.subTest(headers=headers, delay=delay):
                r = self._tts_with(_gemini_refuses(429, _quota_body(delay), headers))
                self.assertEqual(r.status_code, 429)
                self.assertEqual(r.headers.get("X-TTS-Reason"), "quota")
                self.assertNotIn("Retry-After", r.headers)

    def test_geminis_own_retry_after_header_is_passed_on(self):
        r = self._tts_with(_gemini_refuses(429, _quota_body(None), {"Retry-After": "12"}))
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.headers.get("Retry-After"), "12")

    def test_a_quota_with_no_known_delay_sends_no_retry_after(self):
        """`Retry-After: 0` would mean "try again now", which is not known."""
        r = self._tts_with(_gemini_refuses(429, _quota_body(None)))
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.headers.get("X-TTS-Reason"), "quota")
        self.assertNotIn("Retry-After", r.headers)


HTML = DISPLAY / "templates" / "index.html"
NODE = shutil.which("node")

#: The TTS section (play bar, fallback voice, _ttsPlayBlock) and the page's
#: toast, which lives with DM Help. Each slice ends where the next code starts.
_SLICES = {
    "toast": re.compile(r"\n(// Transient toast.*?\nfunction _showToast\(.*?\n\})\n", re.S),
    "tts": re.compile(r"\n(const _TTS_VOICES_MALE.*?)\n// ═+\n// THEME PICKER", re.S),
}

#: Only what the TTS section touches: a virtual clock, a few elements, the
#: toast, Web Audio, and fetch at the network boundary. `answer` sets what
#: /tts replies, the way the route replies; `fetchFails` makes the request
#: itself fail, as a dropped connection does.
_DOM = r"""
let __now = 1.8e12;
Date.now = () => __now;
let __timers = [];
globalThis.setTimeout = (fn, ms) => { __timers.push({ at: __now + (+ms || 0), fn }); return __timers.length; };
globalThis.clearTimeout = () => {};
function advance(ms) {
  __now += ms;
  const due = __timers.filter(t => t.at <= __now);
  __timers = __timers.filter(t => t.at > __now);
  due.forEach(t => t.fn());
}
class El {
  constructor(tag) {
    this.tagName = tag; this.title = ''; this.innerHTML = ''; this.textContent = '';
    this.hidden = false; this.dataset = {}; this.style = {}; this._attrs = {};
    const cls = this._cls = new Set(), self = this;
    this.classList = {
      add: (...c) => { c.forEach(x => cls.add(x)); if (self.onShow && c.includes('show')) self.onShow(); },
      remove: (...c) => c.forEach(x => cls.delete(x)),
      contains: c => cls.has(c),
      toggle: (c, f) => { const on = f === undefined ? !cls.has(c) : !!f; if (on) cls.add(c); else cls.delete(c); return on; },
    };
  }
  setAttribute(k, v) { this._attrs[k] = String(v); }
  getAttribute(k) { return k in this._attrs ? this._attrs[k] : null; }
  addEventListener() {}
  appendChild(c) { return c; }
  querySelector() { return null; }
}
// Every toast the player sees, in order.
const toasts = [];
const __toast = new El('div');
__toast.onShow = () => toasts.push(__toast.textContent);
const __meta = { getAttribute: () => '1' };
globalThis.window = globalThis;
globalThis.document = {
  querySelector: s => (s === 'meta[name="tts-available"]' ? __meta : null),
  querySelectorAll: () => [],
  getElementById: id => (id === 'toast' ? __toast : null),
  createElement: t => new El(t),
  addEventListener: () => {},
};
const __store = {};
globalThis.localStorage = { getItem: k => (k in __store ? __store[k] : null), setItem: (k, v) => { __store[k] = String(v); } };
function _authHeaders() { return {}; }   // lives in another section of the page

const played = [];
globalThis.AudioContext = class {
  constructor() { this.state = 'running'; this.destination = {}; }
  resume() { return Promise.resolve(); }
  createBuffer(ch, n) { return { getChannelData: () => new Float32Array(n) }; }
  createBufferSource() { const s = { connect() {}, start() { played.push(s); }, stop() {} }; return s; }
};

const spoken = [];
if (BROWSER_VOICE) {
  globalThis.speechSynthesis = { speaking: false, pending: false, getVoices: () => [],
                                 cancel() {}, speak(u) { spoken.push(u.text); } };
  globalThis.SpeechSynthesisUtterance = class { constructor(t) { this.text = t; } };
}

let answer = { status: 200, headers: {} }, fetchFails = false, ttsCalls = 0;
globalThis.fetch = async (url, opts) => {
  if (url === '/tts') ttsCalls++;
  if (fetchFails) throw new TypeError('Failed to fetch');
  const h = {};
  for (const k in answer.headers) h[k.toLowerCase()] = answer.headers[k];
  return { ok: answer.status === 200, status: answer.status,
           headers: { get: n => (n.toLowerCase() in h ? h[n.toLowerCase()] : null) },
           arrayBuffer: async () => new ArrayBuffer(answer.bytes !== undefined ? answer.bytes
                                                    : answer.status === 200 ? 4800 : 0) };
};
const block = text => ({ cloneNode: () => ({ querySelector: () => null, textContent: text }) });
const button = () => new El('button');
"""


def _page_source() -> str:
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


def _page(body: str, browser_voice: bool = True) -> dict:
    """Run `body` (async; it prints one JSON line) after the page's code."""
    if NODE is None:
        raise unittest.SkipTest("node not available")
    script = (_DOM.replace("BROWSER_VOICE", "true" if browser_voice else "false")
              + "\n" + _page_source() + "\n(async () => {\n" + body + "\n})();\n")
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False, encoding="utf-8") as f:
        f.write(script)
        path = f.name
    try:
        r = subprocess.run([NODE, path], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
        if r.returncode != 0:
            raise AssertionError(f"node failed: {(r.stderr or '').strip()[:1500]}")
        out = (r.stdout or "").strip()
        if not out:
            raise AssertionError(f"node printed nothing; stderr: {(r.stderr or '').strip()[:400]}")
        return json.loads(out.splitlines()[-1])
    finally:
        pathlib.Path(path).unlink(missing_ok=True)


#: Play one block while /tts answers as given; report what the player got.
_PLAY_ONE = """
answer = %s;
const btn = button();
const ok = await _ttsPlayBlock(btn, block('The door creaks open.'));
console.log(JSON.stringify({ ok, title: btn.title, label: btn.textContent, toasts, spoken,
                             played: played.length }));
"""


def _play_one(status: int, headers: dict | None = None, browser_voice: bool = True) -> dict:
    return _page(_PLAY_ONE % json.dumps({"status": status, "headers": headers or {}}),
                 browser_voice=browser_voice)


class PlayResultTests(unittest.TestCase):
    """_ttsPlayBlock resolves true once audio has started, false when nothing
    plays, so a caller (a narration queue) knows whether to wait for the end
    of a clip or go on."""

    def test_true_when_the_natural_voice_plays(self):
        r = _play_one(200)
        self.assertIs(r["ok"], True)
        self.assertEqual(r["played"], 1)

    def test_true_when_the_browser_voice_reads_instead(self):
        self.assertIs(_play_one(502, {"X-TTS-Reason": "upstream"})["ok"], True)

    def test_false_when_the_server_fails_and_no_browser_voice_reads(self):
        self.assertIs(_play_one(502, {"X-TTS-Reason": "upstream"}, browser_voice=False)["ok"], False)

    def test_false_when_nothing_plays(self):
        r = _page("""
        const out = {};
        // Another block was started while this one loaded.
        const first = button();
        const pending = _ttsPlayBlock(first, block('The door creaks open.'));
        _ttsPlayBlock(button(), block('A bolt slides back.'));
        out.superseded = await pending;
        // A tap on the button that is playing stops it.
        const playing = button();
        playing.classList.add('tts-playing');
        out.stopped = await _ttsPlayBlock(playing, block('The door creaks open.'));
        // A block with nothing to read.
        out.empty = await _ttsPlayBlock(button(), block('   '));
        console.log(JSON.stringify(out));
        """)
        self.assertEqual(r, {"superseded": False, "stopped": False, "empty": False})


class PageSaysWhyTests(unittest.TestCase):
    def test_a_used_up_quota_says_so_and_when_while_the_browser_voice_reads(self):
        r = _play_one(429, {"X-TTS-Reason": "quota", "Retry-After": "37"})
        self.assertEqual(r["spoken"], ["The door creaks open."])
        self.assertIn("Gemini quota used up", r["title"])
        self.assertIn("37 s", r["title"])
        self.assertIn("browser voice", r["title"])
        self.assertEqual(r["toasts"], [r["title"]])

    def test_with_no_key_the_browser_voice_reads_without_a_toast(self):
        """The browser voice is the free path, not a failure: a keyless table
        gets no warning, and with Auto Narrate nobody pressed anything. The
        tooltip still says why. The page stops asking /tts after a 503
        (unchanged). Without a browser voice nothing reads at all, so that
        table does get the toast, at most one per 20 s."""
        for browser_voice, toasts in ((True, 0), (False, 2)):
            with self.subTest(browser_voice=browser_voice):
                r = _page("""
                answer = { status: 503, headers: { 'X-TTS-Reason': 'no key' } };
                const btn = button();
                await _ttsPlayBlock(btn, block('The door creaks open.'));
                for (const wait of [10000, 50000]) {   // at 10 s and 60 s
                  advance(wait);
                  await _ttsPlayBlock(button(), block('A bolt slides back.'));
                }
                console.log(JSON.stringify({ title: btn.title, toasts, spoken, ttsCalls }));
                """, browser_voice=browser_voice)
                self.assertEqual(len(r["toasts"]), toasts, r["toasts"])
                self.assertIn("no Gemini key set up", r["title"])
                for t in r["toasts"]:
                    self.assertIn("no Gemini key set up", t)
                    self.assertNotIn("browser voice", t)
                if browser_voice:
                    self.assertEqual(len(r["spoken"]), 3)
                    self.assertEqual(r["ttsCalls"], 1)

    def test_at_most_one_toast_every_twenty_seconds(self):
        """Auto Narrate fails block after block while a quota is used up; one
        toast says so, the next ones would only cover the screen."""
        r = _page("""
        answer = { status: 429, headers: { 'X-TTS-Reason': 'quota' } };
        const titles = [];
        for (const wait of [0, 10000, 15000]) {   // at 0 s, 10 s and 25 s
          advance(wait);
          const btn = button();
          await _ttsPlayBlock(btn, block('The door creaks open.'));
          titles.push(btn.title);
        }
        console.log(JSON.stringify({ titles, toasts }));
        """)
        self.assertEqual(len(r["toasts"]), 2, r["toasts"])
        for t in r["titles"]:
            self.assertIn("Gemini quota used up", t)

    def test_a_quiet_play_shows_no_toast_but_keeps_the_tooltip(self):
        """For a caller that reports failures itself, such as a narration
        queue that retries."""
        r = _page("""
        answer = { status: 429, headers: { 'X-TTS-Reason': 'quota' } };
        const btn = button();
        await _ttsPlayBlock(btn, block('The door creaks open.'), { quiet: true });
        console.log(JSON.stringify({ title: btn.title, toasts, spoken }));
        """)
        self.assertEqual(r["toasts"], [])
        self.assertIn("Gemini quota used up", r["title"])
        self.assertEqual(r["spoken"], ["The door creaks open."])

    def test_without_a_browser_voice_the_button_still_says_why(self):
        """The button keeps its short status label; the tooltip and the toast
        carry the reason, and promise no browser voice."""
        r = _play_one(429, {"X-TTS-Reason": "quota", "Retry-After": "37"}, browser_voice=False)
        self.assertEqual(r["label"], "TTS 429")
        self.assertIn("Gemini quota used up, try again in 37 s", r["title"])
        self.assertNotIn("browser voice", r["title"])
        self.assertEqual(r["toasts"], [r["title"]])

    def test_a_block_that_plays_after_a_failure_no_longer_says_it_failed(self):
        r = _page("""
        const btn = button();
        answer = { status: 429, headers: { 'X-TTS-Reason': 'quota' } };
        await _ttsPlayBlock(btn, block('The door creaks open.'));
        const failed = btn.title;
        advance(5000);
        answer = { status: 200, headers: {} };
        const ok = await _ttsPlayBlock(btn, block('The door creaks open.'));
        console.log(JSON.stringify({ failed, ok, title: btn.title }));
        """, browser_voice=False)
        self.assertIn("Gemini quota used up", r["failed"])
        self.assertIs(r["ok"], True)
        self.assertEqual(r["title"], "")

    def test_a_long_wait_reads_in_minutes_or_hours(self):
        for secs, words in (("90", "2 min"), ("300", "5 min"), ("7200", "2 h"), ("5401", "2 h")):
            with self.subTest(secs=secs):
                r = _play_one(429, {"X-TTS-Reason": "quota", "Retry-After": secs})
                self.assertIn("try again in " + words, r["title"])

    def test_a_request_that_got_no_answer_says_the_display_did_not_answer(self):
        """fetch's own message differs per browser ("Failed to fetch", "Load
        failed") and tells a player nothing."""
        r = _page("""
        fetchFails = true;
        const btn = button();
        await _ttsPlayBlock(btn, block('The door creaks open.'));
        console.log(JSON.stringify({ title: btn.title, toasts, spoken }));
        """)
        self.assertEqual(r["spoken"], ["The door creaks open."])
        self.assertIn("no answer from the display", r["title"])
        self.assertNotIn("Failed to fetch", r["title"])

    def test_an_unknown_failure_keeps_its_detail_out_of_the_toast(self):
        """No reason from the display (a refused token, an empty clip, a
        script error): the raw detail helps whoever hovers the button, not
        the table, so the toast only says the voice changed."""
        for answer, detail in (({"status": 403, "headers": {}}, "TTS 403"),
                               ({"status": 200, "headers": {}, "bytes": 0}, "TTS empty")):
            with self.subTest(detail=detail):
                r = _page(_PLAY_ONE % json.dumps(answer))
                self.assertEqual(r["spoken"], ["The door creaks open."])
                self.assertIn(detail, r["title"])
                self.assertEqual(r["toasts"], ["Natural voice unavailable. Using the browser voice."])

    def test_each_reason_from_the_display_has_its_own_words(self):
        """What to do differs: wait a minute, set up a key, read the log."""
        cases = (   # a missing key is the free path, so the tooltip only
            (429, "rate", "limit of clips a minute", True),
            (503, "no key", "no Gemini key", False),
            (502, "upstream", "display's log", True),
        )
        for status, reason, words, toast in cases:
            with self.subTest(reason=reason):
                r = _play_one(status, {"X-TTS-Reason": reason})
                self.assertEqual(r["spoken"], ["The door creaks open."])
                self.assertIn(words, r["title"])
                self.assertEqual(r["toasts"], [r["title"]] if toast else [])


class DocsTests(unittest.TestCase):
    """docs/SKILL-tts.md says what each reason means and what the player sees,
    in the words the page uses."""

    @classmethod
    def setUpClass(cls):
        cls.doc = doc = (ROOT / "docs" / "SKILL-tts.md").read_text(encoding="utf-8")
        parts = doc.split("\n## When the natural voice fails\n", 1)
        if len(parts) != 2:
            raise AssertionError("docs/SKILL-tts.md has no *When the natural voice fails* section")
        cls.section = parts[1].split("\n## ", 1)[0]

    def test_each_reason_is_named_with_what_the_player_sees(self):
        for reason, words in (
                ("quota", "Gemini quota used up"),
                ("rate", "over the display's limit of clips a minute"),
                ("upstream", "Gemini failed; the display's log says why"),
                ("no key", "no Gemini key set up")):
            with self.subTest(reason=reason):
                self.assertIn(f"`{reason}`", self.section)
                self.assertIn(words, self.section)
        self.assertIn("no answer from the display", self.section)

    def test_a_keyless_table_is_promised_no_warning(self):
        """Without a key the browser voice is the free path: tooltip, no toast."""
        rows = [ln for ln in self.section.splitlines() if ln.startswith("| `no key`")]
        self.assertEqual(len(rows), 1)
        self.assertIn("no toast", rows[0])
        self.assertIn("A browser without a voice gets the toast", rows[0])
        # What happens next differs: only a browser voice can read the block.
        self.assertIn("With a browser voice, the page stops asking", rows[0])
        self.assertIn("Without one, every block", rows[0])
        intro = [ln for ln in self.doc.splitlines() if ln.startswith("If you skip this guide")]
        self.assertEqual(len(intro), 1)
        self.assertIn("no warnings", intro[0])
        self.assertNotIn("toast", intro[0])

    def test_the_section_names_the_header_the_log_line_and_the_toast_limit(self):
        for words in ("X-TTS-Reason", "Retry-After", "[tts] FAIL", "app.log",
                      "one toast every 20 seconds", "browser's own voice",
                      "the toast says only"):
            with self.subTest(words=words):
                self.assertIn(words, self.section)


if __name__ == "__main__":
    unittest.main()
