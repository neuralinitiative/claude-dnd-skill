"""The Gemini API key never travels in the request URL.

WHY
===
`tts.py` used to call `generateContent?key=<API key>`. A URL is what proxies,
gateways and servers write to their access logs, and what error reports
print, so a key in the query string leaks wherever the request is logged.
Gemini also accepts the key in the `x-goog-api-key` header, which those logs
normally leave out. These tests capture the request `tts.py` sends to the
network (the one boundary that is faked) and check where the key went.
"""
from __future__ import annotations

import base64
import email.message
import importlib.util
import io
import json
import os
import pathlib
import struct
import tempfile
import unittest
import urllib.request
import urllib.response
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
DISPLAY = ROOT / "skills" / "dnd" / "display"

_spec = importlib.util.spec_from_file_location("tts_key_header_mod", DISPLAY / "tts.py")
tts = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tts)

KEY = "AIzaTestKey-not-a-real-one_0123456789"
PCM = struct.pack("<4h", 0, 300, -300, 0)


class _FakeResponse(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _payload() -> bytes:
    return json.dumps({"candidates": [{"content": {"parts": [{"inlineData": {
        "mimeType": "audio/L16", "data": base64.b64encode(PCM).decode()}}]}}]}).encode()


def _sent_request():
    """Synthesize one line and return the request that went to the network."""
    seen = []

    def fake_urlopen(req, timeout=None):
        seen.append(req)
        return _FakeResponse(_payload())

    with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {
            "DND_TTS_KEY": KEY, "DND_TTS_CACHE_DIR": td, "DND_TTS_CACHE_MB": "0"}), \
            mock.patch.object(tts.urllib.request, "urlopen", fake_urlopen):
        pcm = tts.synthesize_strict("The door creaks open.")
    assert pcm == PCM, "synthesis did not return the fake response's samples"
    assert len(seen) == 1, f"expected one request, got {len(seen)}"
    return seen[0]


class KeyHeaderTests(unittest.TestCase):
    def test_the_url_carries_no_key(self):
        url = _sent_request().full_url
        self.assertNotIn(KEY, url)
        self.assertNotIn("key=", url)

    def test_the_key_is_sent_in_the_api_key_header(self):
        # urllib stores header names capitalized ("X-goog-api-key").
        self.assertEqual(_sent_request().get_header("X-goog-api-key"), KEY)

    def test_a_redirect_does_not_carry_the_key_to_another_host(self):
        """urllib follows a 301/302/303 and copies the request's headers to the
        new location. A key in an ordinary header would go along to whatever
        host the redirect names; the old ?key= URL never did. Only the HTTPS
        transport is faked here, so urllib's own redirect handling runs."""
        seen = []

        def reply(body, code, msg, **headers):
            hdrs = email.message.Message()
            for k, v in headers.items():
                hdrs[k] = v
            resp = urllib.response.addinfourl(io.BytesIO(body), hdrs, "", code)
            resp.msg = msg
            return resp

        def fake_https_open(handler, req):
            seen.append(req)
            if len(seen) == 1:
                return reply(b"", 302, "Found", Location="https://elsewhere.example/landing")
            return reply(_payload(), 200, "OK", **{"Content-Type": "application/json"})

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {
                "DND_TTS_KEY": KEY, "DND_TTS_CACHE_DIR": td, "DND_TTS_CACHE_MB": "0"}), \
                mock.patch.object(urllib.request.HTTPSHandler, "https_open", fake_https_open):
            tts.synthesize_strict("The door creaks open.")
        self.assertEqual(len(seen), 2, "the redirect was not followed")
        self.assertEqual(seen[1].full_url, "https://elsewhere.example/landing")
        self.assertIsNone(seen[1].get_header("X-goog-api-key"))
        self.assertNotIn(KEY, json.dumps(seen[1].header_items()))


if __name__ == "__main__":
    unittest.main()
