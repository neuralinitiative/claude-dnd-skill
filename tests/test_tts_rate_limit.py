"""Narration audio has its own rate limit, apart from player input.

WHY
===
`/tts` counted against the same 20-requests-per-minute bucket as the player's
own writes (`/player-input/stage`, `/player-input/ready`, the preference
routes). A phone that played a few narration blocks, or caught up on several
with Auto Narrate, spent that budget on audio, and its next move was answered
429: the player could not act because the narrator had been reading aloud.

The display machine (loopback) gets a higher cap, not none: behind a tunnel or
reverse proxy every remote phone arrives as loopback, and each clip is a paid
Gemini call.

Everything goes through the routes, from a phone's address. The network is the
one thing stubbed: Gemini's HTTP call answers with a short clip, so no test
can reach a real TTS service.
"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
DISPLAY = ROOT / "skills" / "dnd" / "display"
SCRIPTS = ROOT / "skills" / "dnd" / "scripts"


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
        spec = importlib.util.spec_from_file_location("dndapp_tts_rate", DISPLAY / "dnd-display-app.py")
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


class _FakeResponse:
    status = 200

    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake_gemini(req, timeout=None):
    pcm = b"\x00\x00" * 240
    payload = {"candidates": [{"content": {"parts": [
        {"inlineData": {"data": base64.b64encode(pcm).decode()}}]}}]}
    return _FakeResponse(json.dumps(payload).encode())


class TtsRateLimitTests(unittest.TestCase):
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
        env = mock.patch.dict(os.environ, {"DND_TTS_KEY": "test-key", "DND_TTS_CACHE_MB": "0"})
        env.start()
        self.addCleanup(env.stop)
        net = mock.patch.object(self.m._tts.urllib.request, "urlopen", _fake_gemini)
        net.start()
        self.addCleanup(net.stop)

    # Each test speaks from its own address, so the per-address buckets
    # of one test never leak into another.
    def _tts(self, ip: str):
        return self.client.post("/tts", json={"text": "The door creaks open."},
                                environ_base={"REMOTE_ADDR": ip})

    def _stage(self, ip: str):
        return self.client.post("/player-input/stage",
                                json={"character": "Mira", "text": "I open the door."},
                                headers={"X-DND-Device": "phone-" + ip},
                                environ_base={"REMOTE_ADDR": ip})

    def test_narration_audio_does_not_lock_out_the_players_move(self):
        phone = "192.0.2.10"
        for _ in range(20):
            self.assertEqual(self._tts(phone).status_code, 200)
        self.assertEqual(self._stage(phone).status_code, 204)

    def test_a_phone_can_play_sixty_clips_a_minute(self):
        phone = "192.0.2.11"
        codes = [self._tts(phone).status_code for _ in range(60)]
        self.assertEqual(codes, [200] * 60)

    def test_a_phone_is_still_limited_past_sixty(self):
        phone = "192.0.2.12"
        for _ in range(60):
            self._tts(phone)
        self.assertEqual(self._tts(phone).status_code, 429)

    def test_the_display_machine_has_a_higher_cap_but_still_a_cap(self):
        # Behind a tunnel or reverse proxy every remote phone arrives as
        # loopback, so loopback is limited too: 300 a minute, not 60.
        for local in ("127.0.0.1", "::1"):
            with self.subTest(ip=local):
                codes = [self._tts(local).status_code for _ in range(301)]
                self.assertEqual(codes[:300], [200] * 300)
                self.assertEqual(codes[300], 429)


class TtsRateLimitDocsTests(unittest.TestCase):
    """The troubleshooting table says which limit a 429 is."""

    @classmethod
    def setUpClass(cls):
        cls.doc = (ROOT / "docs" / "SKILL-tts.md").read_text(encoding="utf-8")

    def _row(self, label: str) -> str:
        rows = [ln for ln in self.doc.splitlines() if ln.startswith(f'| Speaker button shows "{label}"')]
        self.assertEqual(len(rows), 1, label)
        return rows[0]

    def test_a_429_is_the_displays_own_limit(self):
        row = self._row("TTS 429")
        self.assertIn("more than 60 clips a minute from one address", row)
        # Loopback has a cap too, and the row says who shares it.
        self.assertIn("more than 300 from the display machine itself", row)
        self.assertIn("tunnel or reverse proxy", row)
        # Only a proxy that forwards to localhost makes phones loopback; one
        # aimed at the machine's LAN address makes them that address.
        self.assertIn("forwards to localhost", row)
        self.assertIn("LAN address makes them share 60", row)
        self.assertNotIn("never limited", row)
        # Where the browser has a voice of its own, a refused block is read in
        # it, so that is the symptom most players see.
        self.assertIn("read in the browser's own voice", row)

    def test_geminis_quota_is_a_429_told_apart_by_the_tooltip(self):
        # Gemini's own 429 used to come back as a 502. It is a 429 now, and
        # the tooltip says which of the two limits refused the clip.
        row = self._row("TTS 429")
        self.assertIn("Gemini quota used up", row)
        self.assertIn("Over the display's limit of clips a minute", row)
        self.assertNotIn("rate limit", self._row("TTS 502"))


if __name__ == "__main__":
    unittest.main()
