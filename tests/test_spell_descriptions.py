"""A spell on the character sheet can carry its own level and description.

WHY
===
The sheet modal listed spells as plain names, and clicking one looked the name
up in the bundled SRD. A homebrew spell, or one the dataset lacks, opened on
"not in the local dataset", so the player could not read what their own spell
does. A pushed spell may now be an object, `{"name", "level", "desc"}`, as
well as a plain string: the sheet shows its level, and the spell modal shows
the pushed description.

The sheet tests drive the real page in headless Chrome over the DevTools
protocol, against the real app on a spare port: stats go in through `/stats`,
the page gets them over `/stream`, and the tests click what a player clicks.
They skip when no Chrome or Chromium is installed.
"""
from __future__ import annotations

import base64
import contextlib
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
DISPLAY = REPO / "skills" / "dnd" / "display"


def _find_chrome() -> str | None:
    env = os.environ.get("CHROME_BIN")
    if env and os.path.exists(env):
        return env
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    mac = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    return mac if os.path.exists(mac) else None


CHROME = _find_chrome()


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
    name = f"_spell_desc_app_{id(rt_dir)}"
    with _runtime(rt_dir):
        spec = importlib.util.spec_from_file_location(name, DISPLAY / "dnd-display-app.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod          # Flask finds templates/ through the module
        spec.loader.exec_module(mod)
    return mod


class _WebSocket:
    """Just enough of RFC 6455 to talk to Chrome's DevTools endpoint."""

    def __init__(self, url: str) -> None:
        u = urllib.parse.urlsplit(url)
        self.sock = socket.create_connection((u.hostname, u.port), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        self.sock.sendall((
            f"GET {u.path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii"))
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            head += self._read(1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError(head.decode("latin-1"))

    def _read(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("DevTools closed the connection")
            buf += chunk
        return buf

    def send(self, text: str) -> None:
        data = text.encode("utf-8")
        n = len(data)
        head = bytearray([0x81])                       # FIN + text frame
        if n < 126:
            head.append(0x80 | n)
        elif n < 65536:
            head.append(0x80 | 126)
            head += n.to_bytes(2, "big")
        else:
            head.append(0x80 | 127)
            head += n.to_bytes(8, "big")
        mask = os.urandom(4)                           # clients must mask
        self.sock.sendall(bytes(head) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self) -> str:
        data = b""
        while True:
            b0, b1 = self._read(2)
            n = b1 & 0x7F
            if n == 126:
                n = int.from_bytes(self._read(2), "big")
            elif n == 127:
                n = int.from_bytes(self._read(8), "big")
            payload = self._read(n)
            if b0 & 0x0F == 0x8:
                raise ConnectionError("DevTools closed the connection")
            data += payload
            if b0 & 0x80:
                return data.decode("utf-8")

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.sock.close()


class _Browser:
    """One headless Chrome page, driven over the DevTools protocol."""

    def __init__(self) -> None:
        self._dir = tempfile.mkdtemp(prefix="spell-desc-chrome-")
        self._proc = subprocess.Popen(
            # --use-mock-keychain: on macOS, without it, Chrome's network
            # service waits on the login keychain and never loads the page.
            [CHROME, "--headless=new", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
             "--use-mock-keychain", "--no-first-run", "--no-default-browser-check",
             "--window-size=1440,900",
             "--remote-debugging-port=0", f"--user-data-dir={self._dir}", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        port_file = Path(self._dir) / "DevToolsActivePort"
        deadline = time.time() + 30
        while not (port_file.exists() and "\n" in port_file.read_text(encoding="utf-8")):
            if time.time() > deadline or self._proc.poll() is not None:
                self.close()
                raise unittest.SkipTest("Chrome did not start")
            time.sleep(0.05)
        port, path = port_file.read_text(encoding="utf-8").split()[:2]
        # Talk to the browser endpoint and open a page of our own: the page
        # Chrome starts with may not take commands yet.
        self._seq = 0
        self._session = None
        try:
            self._ws = _WebSocket(f"ws://127.0.0.1:{port}{path}")
            target = self.call("Target.createTarget", url="about:blank")["targetId"]
            self._session = self.call("Target.attachToTarget", targetId=target,
                                      flatten=True)["sessionId"]
        except BaseException:
            self.close()
            raise

    def call(self, method: str, **params) -> dict:
        self._seq += 1
        msg = {"id": self._seq, "method": method, "params": params}
        if self._session:
            msg["sessionId"] = self._session
        self._ws.send(json.dumps(msg))
        while True:
            msg = json.loads(self._ws.recv())
            if msg.get("id") == self._seq:
                if "error" in msg:
                    raise AssertionError(f"{method}: {msg['error']}")
                return msg["result"]

    def js(self, expression: str):
        """Evaluate in the page (awaiting a promise) and return the value."""
        r = self.call("Runtime.evaluate", expression=expression,
                      awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in r:
            raise AssertionError(r["exceptionDetails"].get("exception", {}).get(
                "description", r["exceptionDetails"]))
        return r["result"].get("value")

    def wait_for(self, expression: str, timeout: float = 10.0):
        """Poll `expression` in the page until it is truthy; return its value."""
        deadline = time.time() + timeout
        while True:
            try:
                value = self.js(expression)
            except AssertionError:
                value = None                # the page is still loading
            if value:
                return value
            if time.time() > deadline:
                raise AssertionError(f"timed out waiting for: {expression}")
            time.sleep(0.05)

    def load(self, url: str) -> None:
        # Mark the current document, so a reload of the same URL is not
        # mistaken for done while the old page is still up.
        self.js("window.__previousPage = true")
        self.call("Page.navigate", url=url)
        self.wait_for(f"!window.__previousPage && location.href === {json.dumps(url)}"
                      " && document.readyState !== 'loading' && typeof openSheet === 'function'")

    def close(self) -> None:
        if getattr(self, "_ws", None):
            self._ws.close()
        self._proc.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._proc.wait(timeout=10)
        shutil.rmtree(self._dir, ignore_errors=True)


@unittest.skipUnless(CHROME, "Chrome or Chromium not available")
class SpellSheetTest(unittest.TestCase):
    """The sheet modal on the desktop/TV view, in a real browser."""

    @classmethod
    def setUpClass(cls) -> None:
        from werkzeug.serving import make_server

        cls._tmp = tempfile.TemporaryDirectory()
        cls.app = _load_app(Path(cls._tmp.name))
        cls.client = cls.app.app.test_client()
        cls._server = make_server("127.0.0.1", 0, cls.app.app, threaded=True)
        cls.url = f"http://127.0.0.1:{cls._server.server_port}/"
        threading.Thread(target=cls._server.serve_forever, daemon=True).start()
        try:
            cls.browser = _Browser()
        except BaseException:
            cls._server.shutdown()
            cls._tmp.cleanup()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.close()
        cls._server.shutdown()
        cls._tmp.cleanup()

    def _show_sheet(self, spells: dict) -> None:
        """Push one caster with these spells, load the page, open the sheet."""
        r = self.client.post("/stats", json={"replace_players": True, "players": [{
            "name": "Ann", "class": "Wizard 5", "level": 5,
            "hp": {"current": 30, "max": 30}, "sheet": {"spells": spells}}]})
        self.assertIn(r.status_code, (200, 204), r.data)
        self.browser.load(self.url)
        self.browser.wait_for("!!document.querySelector('.sb-player[data-player-name=\"Ann\"]')")
        self.browser.js("document.querySelector('.sb-player[data-player-name=\"Ann\"]').click()")

    def _spell_tags(self) -> list:
        return self.browser.js(
            "[...document.querySelectorAll('#sheet-content .sm-spell-tag')].map(t => t.innerText)")

    def _click_spell(self, name: str) -> dict:
        """Click a spell on the open sheet; return what its modal shows."""
        self.browser.js(
            "[...document.querySelectorAll('#sheet-content .sm-spell-tag')]"
            f".find(t => t.dataset.srdName === {json.dumps(name)}).click()")
        self.browser.wait_for("document.getElementById('srd-modal').classList.contains('open')"
                              " && !document.getElementById('srd-loading')")
        return self.browser.js("""({
            badge: document.getElementById('srd-category-badge').textContent,
            text: document.getElementById('srd-body').innerText,
            lookups: performance.getEntriesByType('resource')
                       .filter(e => e.name.includes('/srd-lookup')).length,
        })""")

    def test_a_spell_pushed_as_an_object_shows_its_level(self) -> None:
        self._show_sheet({"prepared": [
            {"name": "Ember Lash", "level": 2, "desc": "A whip of embers."}]})
        self.assertEqual(self._spell_tags(), ["Ember Lash 2nd"])

    def test_its_description_opens_without_an_srd_lookup(self) -> None:
        self._show_sheet({"prepared": [
            {"name": "Ember Lash", "level": 2, "desc": "A whip of embers.\nIt burns twice."}]})
        shown = self._click_spell("Ember Lash")
        self.assertEqual(shown["text"], "Ember Lash\nLevel 2\nA whip of embers.\nIt burns twice.")
        self.assertEqual(shown["badge"], "spells")
        self.assertEqual(shown["lookups"], 0)

    def test_a_spell_pushed_as_a_name_still_opens_the_srd_entry(self) -> None:
        self._show_sheet({"cantrips": ["Fire Bolt"]})
        shown = self._click_spell("Fire Bolt")
        self.assertEqual(shown["lookups"], 1)
        self.assertEqual(shown["badge"], "spells")
        self.assertTrue(shown["text"].startswith("Fire Bolt"), shown["text"])
        self.assertIn("Cantrip", shown["text"].splitlines()[0])

    def test_an_object_without_a_description_opens_the_srd_entry(self) -> None:
        self._show_sheet({"cantrips": [{"name": "Fire Bolt", "level": 0}]})
        self.assertEqual(self._spell_tags(), ["Fire Bolt"])   # cantrips carry no level mark
        shown = self._click_spell("Fire Bolt")
        self.assertEqual(shown["lookups"], 1)
        self.assertTrue(shown["text"].startswith("Fire Bolt"), shown["text"])

    def test_a_cantrip_description_says_cantrip(self) -> None:
        self._show_sheet({"cantrips": [{"name": "Spark Step", "level": 0, "desc": "Step 5 feet."}]})
        self.assertEqual(self._click_spell("Spark Step")["text"], "Spark Step\nCantrip\nStep 5 feet.")

    def test_a_level_written_as_a_word_reads_the_same_on_the_sheet_and_in_the_modal(self) -> None:
        self._show_sheet({
            "cantrips": [{"name": "Spark Step", "level": "cantrip", "desc": "Step 5 feet."}],
            "prepared": [{"name": "Ember Lash", "level": "2nd", "desc": "A whip of embers."}]})
        self.assertEqual(self._spell_tags(), ["Spark Step", "Ember Lash 2nd"])
        self.assertEqual(self._click_spell("Spark Step")["text"], "Spark Step\nCantrip\nStep 5 feet.")
        self.assertEqual(self._click_spell("Ember Lash")["text"], "Ember Lash\nLevel 2\nA whip of embers.")

    def test_a_spell_object_without_a_name_is_left_off(self) -> None:
        # A mistyped key leaves nothing to show or look up: no blank tag.
        self._show_sheet({"prepared": [{"spell": "Ember Lash", "level": 2, "desc": "A whip."}, "Shield"]})
        self.assertEqual(self._spell_tags(), ["Shield"])

    def test_markup_in_a_pushed_spell_is_shown_as_text(self) -> None:
        # The push is data, not page code: a stray tag must not render or run.
        name = "Ember <i>Lash</i>"
        desc = 'Deals <b>2d6</b> fire & smoke. <img src=x onerror="window.__ran = 1">'
        self._show_sheet({"prepared": [{"name": name, "level": 2, "desc": desc}]})
        shown = self._click_spell(name)
        self.assertEqual(shown["text"], f"{name}\nLevel 2\n{desc}")
        self.assertEqual(self.browser.js(
            "document.querySelectorAll('#srd-body b, #srd-body i, #srd-body img').length"), 0)
        self.assertIsNone(self.browser.js("window.__ran"))

    def test_a_lookup_still_on_its_way_does_not_replace_a_later_spell(self) -> None:
        # The pushed text shows at once; the reply for a spell clicked just
        # before must not land on top of it.
        self._show_sheet({"cantrips": ["Fire Bolt"],
                          "prepared": [{"name": "Ember Lash", "level": 2, "desc": "A whip of embers."}]})
        self.browser.js("""(() => {
            const tag = n => [...document.querySelectorAll('#sheet-content .sm-spell-tag')]
                               .find(t => t.dataset.srdName === n);
            tag('Fire Bolt').click();
            tag('Ember Lash').click();
        })()""")
        self.browser.wait_for("performance.getEntriesByType('resource')"
                              ".some(e => e.name.includes('/srd-lookup') && e.responseEnd > 0)")
        self.browser.js("new Promise(r => setTimeout(r, 300))")
        self.assertEqual(self.browser.js("document.getElementById('srd-body').innerText"),
                         "Ember Lash\nLevel 2\nA whip of embers.")


class SpellPushTest(unittest.TestCase):
    """push_stats.py and /stats carry a spell object through untouched.

    push_stats.py runs in-process; its one network call is handed to the
    app's test client, so nothing is sent to any port.
    """

    SPELLS = {
        "cantrips": ["Fire Bolt", {"name": "Spark Step", "level": 0, "desc": "Step 5 feet."}],
        "prepared": [{"name": "Ember Lash", "level": 2, "desc": "A whip of embers.\nIt burns."},
                     "Shield"],
    }

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        rt_dir = Path(self._tmp.name)
        self.app = _load_app(rt_dir)
        self.client = self.app.app.test_client()
        with _runtime(rt_dir):
            spec = importlib.util.spec_from_file_location(
                f"_spell_desc_push_{id(rt_dir)}", DISPLAY / "push_stats.py")
            self.push = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.push)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _deliver(self, req, timeout=None, context=None):
        r = self.client.post(urllib.parse.urlsplit(req.full_url).path, data=req.data,
                             headers=dict(req.header_items()))
        self.assertIn(r.status_code, (200, 204), r.data)

    def _push(self, *argv: str) -> None:
        with mock.patch("urllib.request.urlopen", self._deliver), \
                mock.patch.object(sys, "argv", ["push_stats.py", *argv]):
            self.push.main()

    def _spells_on_display(self):
        resp = self.client.get("/stream", buffered=False)
        try:
            for chunk in resp.response:
                text = chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
                payload = json.loads(text[len("data: "):])
                if "stats" in payload:
                    ann = next(p for p in payload["stats"]["players"] if p["name"] == "Ann")
                    return ann.get("sheet", {}).get("spells")
        finally:
            resp.close()

    def test_spell_objects_reach_the_display_unchanged(self) -> None:
        for flag, argv in (
            ("--json", ["--json", json.dumps(
                {"players": [{"name": "Ann", "sheet": {"spells": self.SPELLS}}]})]),
            ("--sheet", ["--player", "Ann", "--sheet", json.dumps({"spells": self.SPELLS})]),
            ("--spells", ["--player", "Ann", "--spells", json.dumps(self.SPELLS)]),
        ):
            with self.subTest(flag=flag):
                self._push("--replace-players", "--json", json.dumps({"players": [{"name": "Ann"}]}))
                self._push(*argv)
                self.assertEqual(self._spells_on_display(), self.SPELLS)


class SupplementalScanTest(unittest.TestCase):
    """build_supplemental.py reads spell names out of a character file's push JSON.

    A spell object that carries its own desc needs no wikidot fetch, and the
    object's keys and text are not spell names. Run with --dry-run: it lists
    what it would fetch and touches no network.
    """

    def _would_fetch(self, sheet: str) -> list:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ann.md"
            path.write_text(sheet, encoding="utf-8")
            r = subprocess.run(
                [sys.executable, str(REPO / "skills" / "dnd" / "scripts" / "build_supplemental.py"),
                 "--character", str(path), "--dry-run"],
                capture_output=True, encoding="utf-8",
                env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        self.assertEqual(r.returncode, 0, r.stderr)
        return [line.split("] ", 1)[1] for line in r.stdout.splitlines()
                if line.startswith("  [spell] ")]

    def test_it_reads_names_from_spell_objects_and_skips_those_with_a_desc(self) -> None:
        sheet = ("# Ann\n\n## Display push\n\n```json\n" + json.dumps({"spells": {
            "cantrips": ["Thorn Ward"],
            "prepared": [{"name": "Ember Lash", "level": 2, "desc": "A whip of embers [and ash]."},
                         {"name": "Gloam Needle", "level": 1},
                         "Hollow Chime"],
        }}, indent=2) + "\n```\n")
        self.assertEqual(self._would_fetch(sheet), ["Thorn Ward", "Gloam Needle", "Hollow Chime"])

    def test_a_list_that_is_not_strict_json_is_still_read(self) -> None:
        sheet = '# Ann\n\n"prepared": ["Gloam Needle", "Hollow Chime",]\n'
        self.assertEqual(self._would_fetch(sheet), ["Gloam Needle", "Hollow Chime"])


def _doc(name: str) -> str:
    return (REPO / "skills" / "dnd" / name).read_text(encoding="utf-8")


class SpellPushDocsTest(unittest.TestCase):
    """The DM builds the sheet push from these docs, so they name the format."""

    def test_the_stats_script_docs_describe_a_spell_object(self) -> None:
        scripts = _doc("SKILL-scripts.md")
        section = scripts[scripts.index("## Stats Display Script"):]
        section = section[: section.index("\n## ")]
        self.assertIn('a name ("Fire Bolt") or an object {"name", "level", "desc"}', section)

    def test_the_load_push_names_the_spell_keys_the_sheet_shows(self) -> None:
        commands = _doc("SKILL-commands.md")
        step = commands[commands.index("6. Push full party stats to display sidebar."):]
        step = step[: step.index("\n7. ")]
        self.assertIn('"spells": {"cantrips":["..."],"prepared":["..."]}', step)
        self.assertNotIn("level1", step)     # the sheet never showed that key
        self.assertIn('{"name":"...","level":2,"desc":"..."}', step)


if __name__ == "__main__":
    unittest.main()
