"""Narration audio still plays after the move to the Gemini 3.8 TTS models.

WHY
===
gemini-2.5-flash-preview-tts shuts down on 2026-12-18 (#89). Its
replacements return a complete WAV file on unary requests where the old model
returned bare L16 PCM. The player and the clip cache expect bare PCM, so the
WAV is unwrapped to its data chunk. The response bytes below have the shape
the live API returned: a 44-byte RIFF header in front of 24 kHz mono 16-bit
samples, mimeType audio/wav.
"""
from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import pathlib
import struct
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
DISPLAY = ROOT / "skills" / "dnd" / "display"

_spec = importlib.util.spec_from_file_location("tts_wav_mod", DISPLAY / "tts.py")
tts = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tts)

PCM = struct.pack("<8h", 0, 120, -340, 900, -2000, 4100, -8000, 16000)


def _wav(pcm: bytes, rate: int = 24000, channels: int = 1, bits: int = 16, extra: bytes = b"") -> bytes:
    fmt = struct.pack("<HHIIHH", 1, channels, rate, rate * channels * bits // 8, channels * bits // 8, bits)
    chunks = b"fmt " + struct.pack("<I", len(fmt)) + fmt + extra + b"data" + struct.pack("<I", len(pcm)) + pcm
    return b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WAVE" + chunks


class _FakeResponse(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class WavUnwrapTests(unittest.TestCase):
    def test_the_replacement_model_is_not_the_retired_one(self):
        self.assertNotIn("2.5-flash-preview", tts.GEMINI_TTS_MODEL)

    def test_a_wav_response_is_unwrapped_to_its_samples(self):
        self.assertEqual(tts._as_pcm(_wav(PCM)), PCM)

    def test_chunks_before_data_are_skipped(self):
        odd = b"LIST" + struct.pack("<I", 3) + b"abc\0"  # odd size, padded
        self.assertEqual(tts._as_pcm(_wav(PCM, extra=odd)), PCM)

    def test_bare_pcm_passes_through(self):
        self.assertEqual(tts._as_pcm(PCM), PCM)

    def test_a_format_the_player_cannot_play_is_refused(self):
        for kw in ({"rate": 44100}, {"channels": 2}, {"bits": 8}):
            with self.assertRaises(tts.TtsError, msg=kw):
                tts._as_pcm(_wav(PCM, **kw))

    def test_synthesis_returns_and_caches_bare_pcm(self):
        payload = {"candidates": [{"content": {"parts": [{"inlineData": {
            "mimeType": "audio/wav", "data": base64.b64encode(_wav(PCM)).decode()}}]}}]}
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {
                "DND_TTS_KEY": "test-key", "DND_TTS_CACHE_DIR": td, "DND_TTS_CACHE_MB": "1"}), \
                mock.patch.object(tts.urllib.request, "urlopen",
                                  lambda req, timeout=None: _FakeResponse(json.dumps(payload).encode())):
            self.assertEqual(tts.synthesize_strict("The door creaks open."), PCM)
            cached = list(pathlib.Path(td).glob("*.pcm"))
            self.assertEqual([p.read_bytes() for p in cached], [PCM])


if __name__ == "__main__":
    unittest.main()
