"""The full display's desktop (TV) layout, checked in a real browser.

WHY
===
On a TV or laptop the narration ran edge to edge between the party sidebar and
the settings column: about 820px of text, near 100 characters a line at the
default size, set off-centre towards the sidebar. The corner stack (world
clock, Phone button, settings column) sat at fixed offsets, so a taller clock
ran into the Phone button, and a long season line widened the clock leftwards
over the narration. The editorial skin used a different, wider column, and its
closed input drawer reserved a screen's height under the text, so at the live
edge the newest narration had scrolled off the top.

What this checks is geometry: where things land on screen, how wide the
reading column is, what overlaps what. None of it can be read from the source,
so the page is rendered by the real app in headless Chrome, fed the way a
table feeds it (`/stats` and `/chunk`), and measured.

Skips cleanly when no Chrome or Chromium is installed. Set CHROME_BIN to point
at a browser binary the search below does not find.
"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import pathlib
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
DISPLAY = ROOT / "skills" / "dnd" / "display"


def _find_chrome() -> "str | None":
    env = os.environ.get("CHROME_BIN", "").strip()
    if env and os.path.exists(env):
        return env
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
    ]
    for var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(var)
        if base:
            candidates.append(os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"))
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


CHROME = _find_chrome()


# ── A minimal DevTools client: one WebSocket, stdlib only ────────────────────

class _WebSocket:
    """Just enough RFC 6455 for the DevTools protocol: masked text frames out,
    unmasked (possibly fragmented) frames in."""

    def __init__(self, port: int, path: str) -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=60)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        self.sock.sendall((
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise OSError("DevTools closed the connection during the handshake")
            buf += chunk
        head, self.buf = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise OSError("DevTools refused the WebSocket: " + head.decode("latin-1"))

    def _read(self, n: int) -> bytes:
        parts = [self.buf]
        have = len(self.buf)
        while have < n:
            chunk = self.sock.recv(1 << 20)
            if not chunk:
                raise OSError("DevTools connection closed")
            parts.append(chunk)
            have += len(chunk)
        data = b"".join(parts)
        self.buf = data[n:]
        return data[:n]

    def send(self, text: str) -> None:
        data = text.encode("utf-8")
        n = len(data)
        if n < 126:
            head = struct.pack(">BB", 0x81, 0x80 | n)
        elif n < 65536:
            head = struct.pack(">BBH", 0x81, 0x80 | 126, n)
        else:
            head = struct.pack(">BBQ", 0x81, 0x80 | 127, n)
        mask = os.urandom(4)
        key = int.from_bytes((mask * (n // 4 + 1))[:n], "big")
        body = (int.from_bytes(data, "big") ^ key).to_bytes(n, "big") if n else b""
        self.sock.sendall(head + mask + body)

    def recv(self) -> str:
        message = b""
        while True:
            b0, b1 = self._read(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            if b1 & 0x80:
                self._read(4)          # servers don't mask; skip a key if one is sent
            payload = self._read(n)
            opcode = b0 & 0x0F
            if opcode == 0x8:
                raise OSError("DevTools closed the WebSocket")
            if opcode in (0x9, 0xA):   # ping / pong: control frames, not data
                continue
            message += payload
            if b0 & 0x80:
                return message.decode("utf-8")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class _Chrome:
    """Headless Chrome with one page, driven over DevTools."""

    def __init__(self, binary: str) -> None:
        self.profile = tempfile.mkdtemp(prefix="dnd-layout-chrome-")
        args = [binary, "--headless=new", "--remote-debugging-port=0",
                f"--user-data-dir={self.profile}", "--no-first-run",
                "--no-default-browser-check", "--disable-gpu", "--hide-scrollbars",
                "--mute-audio", "--disable-extensions", "--disable-background-networking",
                "--disable-component-update", "--disable-sync",
                "--use-mock-keychain", "--password-store=basic", "about:blank"]
        # --use-mock-keychain: on macOS a fresh profile can otherwise stall on
        # keychain access before the first request goes out.
        if sys.platform.startswith("linux"):
            args.insert(1, "--no-sandbox")   # CI containers often lack the namespaces it needs
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        port_file = os.path.join(self.profile, "DevToolsActivePort")
        deadline = time.time() + 30
        lines: list = []
        while time.time() < deadline:
            if os.path.exists(port_file):
                with open(port_file, encoding="utf-8") as f:
                    lines = f.read().split()
                if len(lines) >= 2:
                    break
            if self.proc.poll() is not None:
                break
            time.sleep(0.05)
        if len(lines) < 2:
            self.close()
            raise unittest.SkipTest("headless Chrome did not start")
        self.ws = _WebSocket(int(lines[0]), lines[1])
        self._id = 0
        target = self.call("Target.createTarget", url="about:blank")["targetId"]
        self.session = self.call("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]
        self.page("Page.enable")
        self.page("Network.enable")
        # Hermetic: no web fonts, so the result does not depend on the network.
        self.page("Network.setBlockedURLs", urls=["*fonts.googleapis.com*", "*fonts.gstatic.com*"])

    def call(self, method: str, _session: "str | None" = None, **params):
        self._id += 1
        msg_id = self._id
        msg = {"id": msg_id, "method": method, "params": params}
        if _session:
            msg["sessionId"] = _session
        self.ws.send(json.dumps(msg))
        while True:
            reply = json.loads(self.ws.recv())
            if reply.get("id") == msg_id:
                if "error" in reply:
                    raise RuntimeError(f"{method}: {reply['error']}")
                return reply.get("result", {})

    def page(self, method: str, **params):
        return self.call(method, _session=self.session, **params)

    def eval(self, expression: str):
        res = self.page("Runtime.evaluate", expression=expression,
                        awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in res:
            raise RuntimeError(json.dumps(res["exceptionDetails"])[:2000])
        return res["result"].get("value")

    def close(self) -> None:
        try:
            if getattr(self, "ws", None):
                try:
                    self.call("Browser.close")
                except (OSError, RuntimeError):
                    pass
                self.ws.close()
        finally:
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
            shutil.rmtree(self.profile, ignore_errors=True)


# ── The app, fed like a table feeds it ───────────────────────────────────────

PARTY = [
    {"name": "Aldric", "race": "Human", "class": "Fighter", "level": 5,
     "hp": {"current": 31, "max": 44}, "xp": {"current": 6800, "next": 14000},
     "ac": 18, "conditions": ["Poisoned"]},
    {"name": "Mira", "race": "Elf", "class": "Wizard", "level": 5,
     "hp": {"current": 22, "max": 27}, "xp": {"current": 6800, "next": 14000},
     "ac": 13},
]

#: A season long enough to overflow any one line of the clock.
LONG_SEASON = "Deep Winter, the long dark before the thaw and the first spring market"

WORLD_TIME = {"date": "7 Deepmonth 1312 CR", "day_name": "Starday",
              "time": "evening, after supper", "season": LONG_SEASON,
              "weather": "overcast"}

NARRATION = [
    "The road bends east toward the village, and the rain that has followed you since "
    "noon thins to a cold mist. Lanterns hang from the eaves of the first houses, each "
    "one swinging a little in the wind, and somewhere ahead a dog barks twice and "
    "falls silent.",
    "The gate stands open. Beyond it the square is empty except for a cart with a "
    "broken wheel and a woman in a grey shawl who watches you from the well, one hand "
    "on the rope, the bucket still somewhere far below.",
    "Smoke rises from the inn's chimney. Through the shutters you catch the low murmur "
    "of voices, the scrape of a bench, a laugh cut short. The sign above the door shows "
    "a lantern painted over an older name that still shows through the peeling paint.",
    "Inside, the common room is warm and low. A fire burns in a wide stone hearth, and "
    "the tables nearest to it are taken by carters still in their oilskins, steam rising "
    "from their shoulders as they eat in silence and watch the door.",
    "The innkeeper looks up from a barrel he is tapping, wipes his hands on his apron "
    "and waits for you to speak first. Behind him a narrow stair climbs into darkness, "
    "and from somewhere above comes the slow creak of someone pacing.",
    "A boy carries a tray of cups past you, careful not to spill, and sets one down in "
    "front of an old woman by the window who has not touched the last three. She is "
    "looking at the road you came in on, and she has not blinked in a while.",
]

#: The newest paragraph ends with this; the page is ready once it is on screen.
LAST_WORDS = "in a while."


def _load_app():
    spec = importlib.util.spec_from_file_location(
        "_desktop_layout_app_under_test", DISPLAY / "dnd-display-app.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_desktop_layout_app_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


class _App:
    """The real display app on a free port, with its files in a temp dir so a
    test run never writes to a real table's runtime or campaign."""

    def __init__(self) -> None:
        from werkzeug.serving import make_server
        self.tmp = tempfile.mkdtemp(prefix="dnd-layout-app-")
        m = _load_app()
        # Every runtime file (the log, stats, the page's own on-load POSTs such
        # as /narration-pref) goes to the temp dir. No .campaign there, so no
        # campaign's session tail is written either.
        rt_dir = os.path.dirname(m.rt("x"))
        for name, val in list(vars(m).items()):
            if isinstance(val, str) and os.path.dirname(val) == rt_dir:
                setattr(m, name, os.path.join(self.tmp, os.path.basename(val)))
        m.rt = lambda name: os.path.join(self.tmp, name)
        # Start from an empty table, whatever the real runtime held at import.
        for state in ("_text_log", "_tail_buffer", "_current_stats", "_input_queue", "_staged"):
            if hasattr(getattr(m, state, None), "clear"):
                getattr(m, state).clear()
        self.m = m
        client = m.app.test_client()
        assert client.post("/stats", json={"replace_players": True, "players": PARTY,
                                           "world_time": WORLD_TIME}).status_code == 204
        for para in NARRATION:
            assert client.post("/chunk", json={"text": para}).status_code == 204
        self.srv = make_server("127.0.0.1", 0, m.app, threaded=True)
        self.port = self.srv.server_port
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.srv.shutdown()
        shutil.rmtree(self.tmp, ignore_errors=True)


#: Waits until the stream has delivered the party, the clock and the
#: narration, then for fonts and two frames, so measured layout has settled.
_READY_JS = r"""
new Promise(done => {
  const t0 = Date.now();
  const ok = () => {
    const sb = document.getElementById('sidebar');
    const wc = document.getElementById('world-clock');
    const tc = document.getElementById('text-content');
    if (document.body.classList.contains('input-only')) return true;
    return sb && sb.classList.contains('has-data') && wc && wc.classList.contains('has-data')
      && tc && tc.textContent.includes(LAST_WORDS);
  };
  (function poll() {
    if (ok() || Date.now() - t0 > 15000) {
      const s = document.createElement('style');   // measure end states, not transitions
      s.textContent = '*,*::before,*::after{transition:none!important;animation:none!important}';
      document.head.appendChild(s);
      document.fonts.ready.then(() => requestAnimationFrame(() => requestAnimationFrame(
        () => setTimeout(() => done(ok()), 150))));
    } else setTimeout(poll, 50);
  })();
})
"""

#: Every box the layout places, plus what the assertions need about them.
_PROBE_JS = r"""
(() => {
  const $ = id => document.getElementById(id);
  const box = el => {
    if (!el) return null;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden' || +cs.opacity === 0) return null;
    const b = el.getBoundingClientRect();
    if (!b.width || !b.height) return null;
    return {l: b.left, t: b.top, r: b.right, b: b.bottom, w: b.width, h: b.height};
  };
  const px = (el, prop) => el ? parseFloat(getComputedStyle(el)[prop]) : null;
  const tc = $('text-content');
  const paras = tc ? [...tc.querySelectorAll('p')].filter(p => p.textContent.trim()) : [];
  const last = paras.length ? paras[paras.length - 1] : null;
  // [characters, rendered lines] per paragraph; lines = distinct line tops.
  const lines = p => {
    const r = document.createRange(); r.selectNodeContents(p);
    return new Set([...r.getClientRects()].filter(x => x.width).map(x => Math.round(x.top))).size;
  };
  return {
    paraLines: paras.map(p => [p.textContent.trim().length, lines(p)]),
    vw: innerWidth, vh: innerHeight,
    scrollW: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth),
    skins: (window._SKINS || []).map(s => s.id),
    skin: document.documentElement.getAttribute('data-skin') || 'vellum',
    textContent: box(tc), textFont: px(tc, 'fontSize'),
    para: box(paras[0]), paraFont: px(paras[0], 'fontSize'), lastPara: box(last),
    textScroll: box($('text-scroll')),
    sidebar: box($('sidebar')), sbName: px(document.querySelector('#sidebar .sb-name'), 'fontSize'),
    sbHp: px(document.querySelector('#sidebar .sb-hp-nums'), 'fontSize'),
    sbIdentity: px(document.querySelector('#sidebar .sb-identity'), 'fontSize'),
    clock: box($('world-clock')), clockText: $('world-clock') ? $('world-clock').innerText : '',
    wcDate: px($('wc-date'), 'fontSize'),
    wcSub: box($('wc-sub')), wcSubLine: px($('wc-sub'), 'lineHeight'),
    phone: box($('phone-mode-btn')), settings: box($('audio-controls')),
    help: box($('dm-help-btn')), rail: box($('ed-rail')), input: box($('input-panel')),
    toggle: box($('sidebar-toggle')), scene: box($('scene-indicator')),
    tsPadBottom: px($('text-scroll'), 'paddingBottom'),
    tsScroll: $('text-scroll') ? [$('text-scroll').scrollTop, $('text-scroll').scrollHeight, $('text-scroll').clientHeight] : null,
  };
})()
"""


@unittest.skipUnless(CHROME, "needs Chrome or Chromium (set CHROME_BIN)")
class _BrowserTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        try:
            import werkzeug  # noqa: F401  (ships with flask)
        except ImportError:
            raise unittest.SkipTest("flask is not installed")
        cls.app = _App()
        try:
            cls.chrome = _Chrome(CHROME)
        except BaseException:
            cls.app.close()
            raise
        cls._cache: dict = {}

    @classmethod
    def tearDownClass(cls) -> None:
        cls.chrome.close()
        cls.app.close()

    def view(self, width: int, height: int, skin: str = "vellum", theme: str = "dark",
             query: str = "", mobile: bool = False, click: tuple = (),
             text_scale: float = 1.0, fresh: bool = False) -> dict:
        """Load the display at this size, skin, theme and saved Text Size,
        click the elements whose ids are in `click`, and return the probe.
        Probes are cached; `fresh` reloads, for a test that then works on the
        live page itself."""
        if isinstance(click, str):
            click = (click,) if click else ()
        key = (width, height, skin, theme, query, mobile, tuple(click), text_scale)
        if key in self._cache and not fresh:
            return self._cache[key]
        c = self.chrome
        base = f"http://127.0.0.1:{self.app.port}"
        c.page("Emulation.setDeviceMetricsOverride", width=width, height=height,
               deviceScaleFactor=1, mobile=mobile)
        c.page("Page.navigate", url=base + "/ping")
        self._wait_for(lambda: c.eval("location.pathname") == "/ping")
        c.eval("localStorage.clear(); localStorage.setItem('dnd-skin', %s); "
               "localStorage.setItem('dnd-theme', %s); localStorage.setItem('dnd-text-scale', %s)"
               % (json.dumps(skin), json.dumps(theme), json.dumps(str(text_scale))))
        c.page("Page.navigate", url=base + "/" + query)
        self._wait_for(lambda: c.eval("location.pathname === '/' && document.readyState") == "complete")
        self.assertTrue(c.eval(_READY_JS.replace("LAST_WORDS", json.dumps(LAST_WORDS))),
                        "the stream never delivered the party and narration")
        for element_id in click:
            c.eval("document.getElementById(%s).click()" % json.dumps(element_id))
            c.eval("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(r, 50))))")
        # Read at the live edge, as the page scrolls for new narration.
        c.eval("(() => { const ts = document.getElementById('text-scroll'); if (!ts) return;"
               " ts.style.scrollBehavior = 'auto'; ts.scrollTop = ts.scrollHeight; })()")
        probe = c.eval(_PROBE_JS)
        self._cache[key] = probe
        return probe

    @staticmethod
    def _wait_for(cond, timeout: float = 20.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if cond():
                    return
            except RuntimeError:
                pass   # the old document went away mid-evaluation
            time.sleep(0.05)
        raise AssertionError("page did not load")


def _chars_per_line(probe: dict) -> float:
    """Average characters on a full line of narration (each paragraph's last
    line counts as half full)."""
    rows = [(c, n) for c, n in probe["paraLines"] if n >= 2]
    return sum(c for c, _ in rows) / sum(n - 0.5 for _, n in rows)


def _right_furniture(probe: dict) -> list:
    """The boxes in the right-hand corner column (vellum) or launcher rail
    (editorial) that are on screen."""
    return [b for b in (probe["clock"], probe["phone"], probe["settings"],
                        probe["help"], probe["rail"]) if b and b["l"] < probe["vw"]]


#: Where every visible element of the page sits and how big its text is.
_FINGERPRINT_JS = r"""
[...document.body.querySelectorAll('*')].map(el => {
  const b = el.getBoundingClientRect(), cs = getComputedStyle(el);
  if (!b.width || !b.height || cs.visibility === 'hidden') return null;
  return [el.tagName + '#' + el.id + '.' + el.className, Math.round(b.left), Math.round(b.top),
          Math.round(b.width), Math.round(b.height), cs.fontSize, cs.display];
}).filter(Boolean)
"""

#: Renders the fingerprint with the desktop layout's style block switched off.
_WITHOUT_LAYOUT_JS = r"""
new Promise(done => {
  const st = document.getElementById('desktop-layout');
  if (st) st.disabled = true;
  requestAnimationFrame(() => requestAnimationFrame(() => {
    const out = FINGERPRINT;
    if (st) st.disabled = false;
    done(out);
  }));
})
"""


def _overlap(a: dict, b: dict) -> bool:
    return (a["l"] < b["r"] - 1 and b["l"] < a["r"] - 1
            and a["t"] < b["b"] - 1 and b["t"] < a["b"] - 1)


class DesktopLayoutTests(_BrowserTest):

    def test_narration_is_a_readable_column_centred_in_the_gap(self):
        """At 1440x900 a line held about 95 characters, set off-centre."""
        p = self.view(1440, 900)
        cpl = _chars_per_line(p)
        self.assertGreaterEqual(cpl, 45, "lines too short to read comfortably")
        self.assertLessEqual(cpl, 75, "lines too long to read comfortably")
        left = p["sidebar"]["r"]
        right = min(b["l"] for b in _right_furniture(p))
        tc = p["textContent"]
        self.assertGreaterEqual(tc["l"], left + 16, "the column touches the party sidebar")
        self.assertLessEqual(tc["r"], right - 16, "the column runs under the corner column")
        centre, gap_mid = (tc["l"] + tc["r"]) / 2, (left + right) / 2
        self.assertLessEqual(abs(centre - gap_mid), 16,
                             f"column centred at {centre:.0f}px, the gap at {gap_mid:.0f}px")
        title = p["scene"]
        self.assertLessEqual(abs((title["l"] + title["r"]) / 2 - centre), 2,
                             "the scene title is not centred over the column")

    def test_clock_shows_the_time_of_day(self):
        """`world_time.time` was pushed but never shown: only the icon used it."""
        for skin in self.view(1440, 900)["skins"]:
            with self.subTest(skin=skin):
                text = self.view(1440, 900, skin)["clockText"].lower()
                self.assertIn(WORLD_TIME["time"], text)

    def test_a_long_season_wraps_inside_the_clock(self):
        """A long season line widened the clock leftwards over the narration."""
        for skin in self.view(1440, 900)["skins"]:
            with self.subTest(skin=skin):
                p = self.view(1440, 900, skin)
                sub, clock, tc = p["wcSub"], p["clock"], p["textContent"]
                self.assertGreaterEqual(round(sub["h"] / p["wcSubLine"]), 2, "the season line did not wrap")
                self.assertLessEqual(clock["w"], p["vw"] / 4, "the clock grew into a banner")
                self.assertLessEqual(clock["r"], p["vw"])
                self.assertLessEqual(tc["r"], clock["l"], "the clock overlaps the narration")

    def test_every_skin_reads_at_the_same_width(self):
        """Editorial filled the whole width between its rails (about 1050px)."""
        ref = self.view(1440, 900)["textContent"]["w"]
        for skin in self.view(1440, 900)["skins"]:
            with self.subTest(skin=skin):
                p = self.view(1440, 900, skin)
                self.assertAlmostEqual(p["textContent"]["w"], ref, delta=2)
                left = p["sidebar"]["r"]
                right = min(b["l"] for b in _right_furniture(p))
                tc = p["textContent"]
                self.assertGreaterEqual(tc["l"], left + 16)
                self.assertLessEqual(tc["r"], right - 16)
                centre, gap_mid = (tc["l"] + tc["r"]) / 2, (left + right) / 2
                self.assertLessEqual(abs(centre - gap_mid), 16)

    def test_sidebar_and_clock_text_is_half_again_as_large(self):
        """Read from across the room, the sidebar's 7-12px text was too small.
        From 1100px wide it is 1.5x the base size; narrower windows keep it."""
        for skin in self.view(1440, 900)["skins"]:
            with self.subTest(skin=skin):
                big, base = self.view(1440, 900, skin), self.view(1024, 768, skin)
                for key in ("sbHp", "sbIdentity", "wcDate"):
                    self.assertAlmostEqual(big[key] / base[key], 1.5, places=2, msg=key)
                if skin == "vellum":
                    self.assertAlmostEqual(big["sbName"] / base["sbName"], 1.5, places=2)
                else:   # a wide display face: names grow less so they fit beside the icon
                    self.assertGreater(big["sbName"], base["sbName"])

    def test_corner_column_stacks_clock_phone_settings_evenly(self):
        """The Phone button and the settings sat at fixed offsets, so a taller
        clock ran into them."""
        for size in ((1440, 900), (1280, 800), (1920, 1080)):
            with self.subTest(size=size):
                p = self.view(*size)
                clock, phone, settings = p["clock"], p["phone"], p["settings"]
                gap1, gap2 = phone["t"] - clock["b"], settings["t"] - phone["b"]
                self.assertGreater(gap1, 0, "the clock runs into the Phone button")
                self.assertGreater(gap2, 0, "the Phone button runs into the settings")
                self.assertAlmostEqual(gap1, gap2, delta=2)

    def test_the_newest_narration_is_on_screen_above_the_input_panel(self):
        """Editorial counted its closed side drawer as a footer and reserved a
        screen's height under the text: at the live edge the newest paragraph
        had scrolled off the top."""
        for skin in self.view(1440, 900)["skins"]:
            with self.subTest(skin=skin):
                p = self.view(1440, 900, skin)
                last, log, panel = p["lastPara"], p["textScroll"], p["input"]
                floor = min(log["b"], p["vh"])
                if panel and panel["l"] < p["vw"] and panel["t"] < floor:
                    floor = panel["t"]     # the panel sits over the log's foot
                self.assertGreaterEqual(last["t"], log["t"], "the newest paragraph is off the top")
                self.assertLessEqual(last["b"], floor, "the newest paragraph is under the input panel")
                self.assertGreater(last["b"], log["t"] + log["h"] / 2,
                                   "blank space fills the lower half of the log")

    def test_the_input_panel_sits_under_the_column(self):
        """The panel stayed centred on the screen, off the column's axis."""
        for size in ((1440, 900), (1280, 800), (1920, 1080)):
            for click in ("", "sidebar-toggle"):     # sidebar shown, then hidden
                with self.subTest(size=size, click=click):
                    p = self.view(*size, click=click)
                    tc, panel = p["textContent"], p["input"]
                    self.assertAlmostEqual((panel["l"] + panel["r"]) / 2, (tc["l"] + tc["r"]) / 2, delta=2)
                    self.assertLessEqual(panel["w"], tc["w"] + 1)

    def test_the_input_panel_stays_usable_on_a_tablet(self):
        """Following the column, the panel shrank with it: about 190px wide
        on an iPad held upright (768px), too narrow for the character tabs
        and the text box. It keeps a usable width and stays on screen."""
        for size in ((768, 1024), (600, 800)):
            with self.subTest(size=size):
                p = self.view(*size)
                panel = p["input"]
                self.assertGreaterEqual(panel["w"], 300, "the input panel is too narrow to use")
                self.assertGreaterEqual(panel["l"], 0)
                self.assertLessEqual(panel["r"], p["vw"])
                self.assertLessEqual(p["scrollW"], p["vw"], "the page scrolls sideways")

    def test_every_skin_fits_without_overlap_or_sideways_scroll(self):
        """At 1280 and 1920 wide, light and dark: nothing scrolls sideways, the
        visible narration covers no sidebar, clock or button, the input panel
        stays clear of both side columns, and no line is clipped."""
        cases = [(size, theme, ()) for size in ((1280, 800), (1920, 1080)) for theme in ("dark", "light")]
        cases += [((1280, 800), "dark", ("sidebar-toggle",)), ((1280, 800), "dark", ("controls-toggle",))]
        for skin in self.view(1440, 900)["skins"]:
            for size, theme, click in cases:
                with self.subTest(skin=skin, size=size, theme=theme, click=click):
                    p = self.view(*size, skin=skin, theme=theme, click=click)
                    self.assertLessEqual(p["scrollW"], p["vw"], "the page scrolls sideways")
                    tc, ts = p["textContent"], p["textScroll"]
                    self.assertGreaterEqual(tc["l"], ts["l"] - 1, "narration clipped on the left")
                    self.assertLessEqual(tc["r"], ts["r"] + 1, "narration clipped on the right")
                    seen = dict(tc, t=max(tc["t"], ts["t"]), b=min(tc["b"], ts["b"]))
                    for name in ("sidebar", "clock", "phone", "settings", "help", "rail", "toggle"):
                        box = p[name]
                        if box and box["l"] < p["vw"]:
                            self.assertFalse(_overlap(seen, box), f"narration overlaps {name}")
                            if name in ("sidebar", "clock", "settings", "rail") and p["input"]:
                                self.assertFalse(_overlap(p["input"], box), f"input panel overlaps {name}")

    def test_changing_text_size_reflows_like_a_fresh_load(self):
        """The measure is in em, so the sidebar width that makes room for it
        must follow the Text Size control without a reload."""
        for skin in self.view(1440, 900)["skins"]:
            with self.subTest(skin=skin):
                fresh = self.view(1440, 900, skin, text_scale=1.5)
                live = self.view(1440, 900, skin, click=("ts-inc",) * 5)
                self.assertAlmostEqual(live["textFont"], fresh["textFont"], delta=0.5)
                for key in ("textContent", "sidebar", "textScroll"):
                    for edge in ("l", "r"):
                        self.assertAlmostEqual(live[key][edge], fresh[key][edge], delta=2, msg=f"{key}.{edge}")

    def test_an_os_theme_switch_reflows_like_a_fresh_load(self):
        """With the theme on Auto, the OS turning light gives the box its
        parchment margins, which the sidebar width makes room for. The layout
        must follow without a reload."""
        c = self.chrome
        scheme = lambda value: c.page("Emulation.setEmulatedMedia", features=[
            {"name": "prefers-color-scheme", "value": value}])
        try:
            scheme("dark")
            self.view(1200, 800, theme="auto", fresh=True)   # a width where the sidebar is not at its limits
            scheme("light")
            c.eval("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(r, 100))))")
            live = c.eval(_PROBE_JS)
            fresh = self.view(1200, 800, theme="auto", fresh=True)
            for key in ("textContent", "sidebar", "textScroll"):
                for edge in ("l", "r"):
                    self.assertAlmostEqual(live[key][edge], fresh[key][edge], delta=2, msg=f"{key}.{edge}")
        finally:
            c.page("Emulation.setEmulatedMedia", features=[])
            self._cache.pop((1200, 800, "vellum", "auto", "", False, (), 1.0), None)

    def test_the_phone_view_is_unchanged(self):
        """A guard: the phone (input-only) view renders exactly as it does
        without the desktop layout's styles, and shows no new clock line."""
        for query in ("?view=input", "?char=Aldric"):
            for skin in self.view(1440, 900)["skins"]:
                with self.subTest(query=query, skin=skin):
                    self.view(390, 844, skin, query=query, mobile=True, fresh=True)
                    with_layout = self.chrome.eval(_FINGERPRINT_JS)
                    without = self.chrome.eval(_WITHOUT_LAYOUT_JS.replace(
                        "FINGERPRINT", _FINGERPRINT_JS.strip()))
                    self.assertTrue(with_layout)
                    self.assertEqual(with_layout, without)
                    shown = self.chrome.eval("document.body.innerText").lower()
                    self.assertNotIn(WORLD_TIME["time"], shown)

    def test_the_light_page_reads_at_the_same_measure(self):
        """The light theme's parchment card padded the text inside the
        column, so lines were shorter than in the dark theme."""
        for skin in self.view(1440, 900)["skins"]:
            with self.subTest(skin=skin):
                dark, light = self.view(1440, 900, skin), self.view(1440, 900, skin, theme="light")
                self.assertAlmostEqual(light["para"]["w"], dark["para"]["w"], delta=2)

    def test_an_extra_corner_button_is_cleared_when_present(self):
        """The corner column may hold a #journal-btn (a separate feature). The
        layout works without it, as every other test shows, and keeps the
        narration clear of it when a page has one."""
        self.view(1440, 900, fresh=True)
        c = self.chrome
        c.eval("""(() => {
            const b = document.createElement('button');
            b.id = 'journal-btn'; b.textContent = 'Journal';
            b.style.cssText = 'position:fixed; top:620px; right:32px; width:420px; height:40px; z-index:7';
            document.body.appendChild(b);
            dispatchEvent(new Event('resize'));
        })()""")
        c.eval("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(r, 50))))")
        tc = c.eval("(() => { const b = document.getElementById('text-content').getBoundingClientRect(); return b.right; })()")
        jb = c.eval("document.getElementById('journal-btn').getBoundingClientRect().left")
        self.assertLessEqual(tc, jb - 16)


#: Narration that arrives while the page is open. It ends without a newline,
#: so its last line is the typewriter's own paragraph.
LIVE_TEXT = ("The innkeeper sets down the jug and says nothing for a long moment.\n"
             "Then he nods toward the stair: the room at the top, the one with the bolt "
             "that works, and a window over the road where the mist is thickening.\n"
             "He holds out a key on a loop of twine")
LIVE_LAST = "a loop of twine"

#: Resolves once the newest block is finished: typed out, and given its play
#: button when the display has narration audio.
_LIVE_DONE_JS = r"""
new Promise(done => {
  const t0 = Date.now();
  (function poll() {
    const blocks = document.querySelectorAll('#text-content .dm-block');
    const b = blocks[blocks.length - 1];
    const ok = b && b.textContent.includes(LIVE_LAST) && !document.querySelector('.typing-cursor')
      && (!_TTS_AVAILABLE || b.querySelector('.tts-bar'));
    if (ok || Date.now() - t0 > 15000) requestAnimationFrame(() => requestAnimationFrame(() => done(!!ok)));
    else setTimeout(poll, 50);
  })();
})
"""


class LiveTableTests(_BrowserTest):
    """Its own app: these tests change what the table shows (narration, the
    clock, queued moves), which the other tests measure."""

    def test_a_long_date_or_time_wraps_inside_the_clock(self):
        """The clock shows the pushed date and time of day as written, so a
        long one must wrap like the season line instead of widening the clock
        over the narration."""
        client = self.app.m.app.test_client()
        wt = dict(WORLD_TIME, date="the seventh day of Deepmonth, 1312 of the Common Reckoning",
                  time="late afternoon, the sun low over the grey hills beyond the river")
        self.assertEqual(client.post("/stats", json={"world_time": wt}).status_code, 204)
        try:
            for skin in self.view(1440, 900)["skins"]:
                with self.subTest(skin=skin):
                    p = self.view(1440, 900, skin, fresh=True)
                    lines = self.chrome.eval("""(() => ['wc-date', 'wc-time'].map(id => {
                        const el = document.getElementById(id);
                        return Math.round(el.getBoundingClientRect().height / parseFloat(getComputedStyle(el).lineHeight));
                    }))()""")
                    self.assertIn(wt["time"], p["clockText"].lower())
                    self.assertGreaterEqual(min(lines), 2, "the date or time did not wrap")
                    self.assertLessEqual(p["clock"]["w"], p["vw"] / 4, "the clock grew into a banner")
                    self.assertLessEqual(p["textContent"]["r"], p["clock"]["l"], "the clock overlaps the narration")
        finally:
            client.post("/stats", json={"world_time": WORLD_TIME})

    def test_a_tall_input_panel_keeps_the_newest_narration_above_it(self):
        """Queued moves make the open party input panel taller, here over half
        the log's height on a short screen. Room is still reserved for it under
        the narration; only editorial's side drawer is an overlay."""
        client = self.app.m.app.test_client()
        move = "I cross to the hearth, warm my hands and watch the stair, ready to draw if anyone comes down it."
        phone = {"X-DND-Device": "desktop-layout-test"}   # a player's device, as the phone sends it
        for member in PARTY:
            self.assertEqual(client.post("/player-input/stage", headers=phone, json={
                "character": member["name"], "text": move}).status_code, 204)
        try:
            p = self.view(1280, 560, fresh=True)       # queued moves open the panel
            last, log, panel = p["lastPara"], p["textScroll"], p["input"]
            self.assertLess(panel["t"], log["t"] + log["h"] / 2, "the panel is not tall enough to test this")
            self.assertLessEqual(last["b"], panel["t"], "the newest paragraph is under the input panel")
        finally:
            for member in PARTY:
                client.post("/player-input/unstage", headers=phone, json={"character": member["name"]})

    def test_live_narration_ends_on_screen(self):
        """Narration typed while the page is open stays in view to its last
        line, play button included, once the block is finished. In editorial
        the closed drawer's reserve had pushed the newest lines below the
        screen."""
        client = self.app.m.app.test_client()
        for n, skin in enumerate(self.view(1440, 900)["skins"]):
            with self.subTest(skin=skin):
                # Type Speed: Normal -> Fast -> Instant, so the test doesn't wait on typing.
                self.view(1440, 900, skin, click=("speed-row", "speed-row"), fresh=True)
                marker = f" ({n})"
                self.assertEqual(client.post("/chunk", json={"text": LIVE_TEXT + marker}).status_code, 204)
                self.assertTrue(self.chrome.eval(_LIVE_DONE_JS.replace(
                    "LIVE_LAST", json.dumps(LIVE_LAST + marker))), "the live block never finished")
                p = self.chrome.eval(r"""(() => {
                  const box = el => { const b = el.getBoundingClientRect(); return {t: b.top, b: b.bottom, l: b.left, r: b.right}; };
                  const blocks = document.querySelectorAll('#text-content .dm-block');
                  const block = blocks[blocks.length - 1];
                  const ps = [...block.querySelectorAll('p')].filter(p => p.textContent.trim());
                  return {block: box(block), last: box(ps[ps.length - 1]), lastText: ps[ps.length - 1].textContent,
                          log: box(document.getElementById('text-scroll')),
                          panel: box(document.getElementById('input-panel')), vw: innerWidth, vh: innerHeight};
                })()""")
                self.assertTrue(p["lastText"].endswith(LIVE_LAST + marker), "the last line was dropped")
                floor = min(p["log"]["b"] - 20, p["vh"])   # above the log's bottom fade
                panel = p["panel"]
                if panel["l"] < p["vw"] and panel["t"] < floor and panel["b"] > p["log"]["t"]:
                    floor = panel["t"]                      # the panel sits over the log's foot
                self.assertGreaterEqual(p["last"]["t"], p["log"]["t"], "the newest line is off the top")
                self.assertLessEqual(p["block"]["b"], floor, "the newest block ends below the visible log")
                top = max(p["log"]["t"], 0)
                self.assertGreater(p["block"]["b"], (top + min(p["log"]["b"], p["vh"])) / 2,
                                   "blank space fills the lower half of the log")


if __name__ == "__main__":
    unittest.main()
