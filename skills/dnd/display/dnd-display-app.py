"""
app.py — DnD DM display server

Receives text chunks from wrapper.py, detects scene context from keywords,
and pushes both to the browser via Server-Sent Events.

Endpoints:
    GET  /                   → serves index.html
    POST /chunk              → receives text chunk from wrapper.py
    POST /stats              → receives character/combat stat updates (merged, persisted)
    GET  /stream             → SSE stream to browser (text + scene + stats events)
    GET  /ping               → health check
    POST /clear              → wipe text log and broadcast clear event
    POST /player-input         → legacy queue endpoint (check_input.py compat)
    POST /player-input/drain   → drain legacy queue (check_input.py compat)
    POST /player-input/stage   → stage an action for review before firing
    POST /player-input/ready   → mark a staged action as ready
    POST /player-input/unstage → remove a staged action
    POST /player-input/skip    → skip a character's turn (stages + readies a skip entry)
    GET  /srd-lookup           → look up a spell/item/feature/condition by name
"""

import codecs
import errno
import hmac
import json
import os
import queue
import re
import secrets
import stat
import subprocess
import sys
import threading
import unicodedata
from collections import deque
from typing import Optional
from flask import Flask, Response, request, render_template, jsonify, send_from_directory
from flask_cors import CORS

# This file lives at <code-root>/display/ — resolve dirs from its location so
# paths work in any install mode (plugin, standalone skill, or dev clone).
# Writable runtime state goes to rt() (the update-safe runtime dir), NOT here.
_HERE         = os.path.dirname(os.path.abspath(__file__))
_ROOT         = os.path.dirname(_HERE)
SCRIPTS_DIR   = os.path.join(_ROOT, "scripts")
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
from runtime_paths import rt, display_port   # <data-root>/.runtime; DND_DISPLAY_PORT
LOG_FILE      = rt("text_log.json")

# SRD lookup module — degrades silently if dataset not built
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)
try:
    import lookup as _lookup
    _SRD_AVAILABLE = True
except Exception:
    _lookup = None          # type: ignore
    _SRD_AVAILABLE = False

import functools as _functools
import script_ranges

from paths import find_campaign as _find_campaign, campaign_dir as _campaign_dir
# file_stems: the name as given, then its slugs (Ann Lee → ann-lee, ann_lee).
from name_registry import file_stems as _file_stems
from utf8io import read_text as _read_text

# Audio module — degrades silently if numpy not installed
_AUDIO_DIR = os.path.dirname(os.path.abspath(__file__))
import sys as _sys
if _AUDIO_DIR not in _sys.path:
    _sys.path.insert(0, _AUDIO_DIR)
try:
    import audio as _audio
    _audio.init()
except Exception:
    _audio = None   # type: ignore

# TTS module — degrades silently if Gemini API key not configured
try:
    import tts as _tts
except Exception:
    _tts = None   # type: ignore


def _apply_campaign_sfx_languages() -> None:
    """Read sfx_languages from the active campaign's state.md Session Flags.

    state.md line shape:  `sfx_languages: en,zh,es`
    Takes precedence over the DND_SFX_LANGUAGES env var when present; both
    fall back to English-only if neither is set.
    """
    if _audio is None:
        return
    try:
        camp = open(rt(".campaign"), encoding="utf-8").read().strip()
        if not camp:
            return
        state_md = _find_campaign(camp) / "state.md"
        if not state_md.exists():
            return
        text = state_md.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return
    m = re.search(r"^\s*sfx_languages:\s*([\w,\s\-]+)$", text, re.MULTILINE)
    if not m:
        return
    langs = [l.strip() for l in m.group(1).split(",") if l.strip()]
    valid = [l for l in langs if l in _audio.available_languages()]
    if valid:
        _audio.set_sfx_languages(valid)


_apply_campaign_sfx_languages()

HELP_LOCK     = rt(".help-lock")
CAMP_FILE     = rt(".campaign")
STATS_FILE    = rt("stats.json")
TOKEN_FILE    = rt(".token")
INPUT_FILE    = rt("player_input.json")
TRIGGER_FILE  = rt(".input_trigger")
QUEUE_FILE    = rt(".input_queue")
DEVICES_FILE         = rt(".approved_devices.json")
PENDING_DEVICES_FILE = rt(".pending_devices.json")

# ─── LAN / TLS mode ───────────────────────────────────────────────────────────
# Pass --lan to bind on 0.0.0.0 and protect write endpoints with a token.
# Pass --tls (requires --lan) to enable HTTPS with a self-signed cert.
# Without --lan the server binds to localhost only; no token is required.

_LAN_MODE: bool = "--lan" in sys.argv
_TLS_MODE: bool = "--tls" in sys.argv
if _LAN_MODE:
    sys.argv.remove("--lan")   # prevent Flask from seeing an unknown flag
if _TLS_MODE:
    sys.argv.remove("--tls")

# Port 5001 unless DND_DISPLAY_PORT says otherwise; send.py, push_stats.py and
# the other clients read the same variable, so a second display (or a test
# one) can run beside a live table without either reaching the other.
PORT: int = display_port()


def _get_or_create_token() -> str:
    """Load or generate the LAN token. Upgrades short legacy tokens to 64-char."""
    try:
        token = open(TOKEN_FILE, encoding="utf-8").read().strip()
        if len(token) >= 48:   # 48+ chars = already long enough
            return token
    except FileNotFoundError:
        pass
    token = secrets.token_hex(32)   # 64-char hex — brute force infeasible
    with open(TOKEN_FILE, "w", encoding="utf-8") as f:
        f.write(token)
    os.chmod(TOKEN_FILE, 0o600)
    return token


_lan_token: Optional[str] = _get_or_create_token() if _LAN_MODE else None


# ─── Rate limiting ────────────────────────────────────────────────────────────
# Simple in-process sliding window: max 20 write requests per IP per minute.
# Prevents spam injection and brute-force token guessing on write endpoints.
# /tts has a bucket of its own (60 per IP per minute, 300 for loopback; see
# _tts_rate_buckets).

import time as _time

_rate_buckets: dict[str, list] = {}
_rate_lock = threading.Lock()
_RATE_WINDOW = 60    # seconds
_RATE_MAX    = 20    # requests per window per IP
# A phone roll sent at once writes to the DM's input like a move, so it is
# limited like one, in a bucket of its own so that rolling never refuses the
# player's next move.
_ROLL_RATE_MAX = 30
_roll_rate_buckets: dict = {}


def _rate_ok(ip: str, buckets: dict = _rate_buckets, limit: int = _RATE_MAX) -> bool:
    now = _time.time()
    with _rate_lock:
        bucket = [t for t in buckets.get(ip, []) if now - t < _RATE_WINDOW]
        if len(bucket) >= limit:
            return False
        bucket.append(now)
        buckets[ip] = bucket
    return True


# /tts has its own bucket, so narration audio never spends the budget a
# player's moves (/player-input/stage, /player-input/ready) depend on. Its
# limit is higher: one narration block is one request, and Auto Narrate plays
# every block of a long scene. Loopback gets a higher cap still, not none: the
# TV runs there, and behind a tunnel or reverse proxy (ngrok, cloudflared,
# nginx) every remote phone arrives as loopback too, so they all share this
# one bucket. Each clip is a paid Gemini call; the cap stops a runaway loop.
_tts_rate_buckets: dict[str, list] = {}
_TTS_RATE_MAX       = 60    # syntheses per window per IP
_TTS_RATE_MAX_LOCAL = 300   # syntheses per window from loopback
_LOCAL_IPS = ("127.0.0.1", "::1")


# ─── Input validation helpers ─────────────────────────────────────────────────

_PRINTABLE    = re.compile(
    "[^"
    "\x20-\x7E"                 # ASCII printable
    " -ɏ"             # Latin-1 + Latin Extended A/B (é ñ ö ć ş ž etc.)
    "Ͱ-Ͽ"             # Greek
    "Ѐ-ӿ"             # Cyrillic (Russian, Ukrainian)
    "֐-׿"             # Hebrew
    "؀-ۿ"             # Arabic
    "ݐ-ݿ"             # Arabic Supplement
    "ऀ-ॿ"             # Devanagari (Hindi, Marathi)
    "ঀ-৿"             # Bengali
    "஀-௿"             # Tamil
    "ఀ-౿"             # Telugu
    "฀-๿"             # Thai
    "Ḁ-ỿ"             # Latin Extended Additional (Vietnamese diacritics)
    "　-〿"             # CJK Symbols and Punctuation
    "぀-ゟ"             # Hiragana
    "゠-ヿ"             # Katakana
    "㐀-䶿"             # CJK Extension A
    "一-鿿"             # CJK Unified Ideographs
    "가-힯"             # Hangul Syllables
    "＀-￯"             # Halfwidth / Fullwidth
    "]"
)
_SHELL_CHARS  = re.compile(r'[$`\\;|&><()\[\]{}!]')
# Unicode \w covers letters from all scripts above. Allow space, apostrophe, hyphen
# inside the name; trim 1-2 char names to a separate branch.
_CHAR_NAME_RE = re.compile(r"^\w[\w '\-]{0,48}\w$|^\w{1,2}$", re.UNICODE)


def _sanitize_input(text: str) -> str:
    """Strip control chars and shell metacharacters from player input text."""
    text = _SHELL_CHARS.sub("", text)
    text = _PRINTABLE.sub("", text)
    return text[:500].strip()


def _char_ok(name: str, known: set) -> bool:
    """Return True if character name is syntactically valid and in the party."""
    if not _CHAR_NAME_RE.match(name):
        return False
    if known and name not in known and name != "Everybody":
        return False
    return True


# ─── Device approval system ───────────────────────────────────────────────────
# Each browser generates a UUID device ID (localStorage). On first input attempt
# from an unseen LAN device, the request is held and the DM sees an Approve/Deny
# card on the display. Localhost is auto-approved. Denied devices are blocked for
# the session.

_approved_devices: set[str]       = set()
_denied_devices:   set[str]       = set()
_pending_devices:  dict[str, dict] = {}  # device_id -> {ip, first_seen}
_devices_lock = threading.Lock()


def _persist_approved_devices() -> None:
    """Persist approved devices to disk. Must be called WITHOUT _devices_lock held."""
    try:
        with _devices_lock:
            data = list(_approved_devices)
        with open(DEVICES_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.chmod(DEVICES_FILE, 0o600)
    except Exception:
        pass


def _load_approved_devices() -> None:
    try:
        with open(DEVICES_FILE, encoding="utf-8") as f:
            data = json.load(f)
        with _devices_lock:
            for d in data:
                _approved_devices.add(str(d))
    except Exception:
        pass


def _persist_pending_devices() -> None:
    """Persist pending devices to disk so they survive app restarts. Must be called WITHOUT _devices_lock held."""
    try:
        with _devices_lock:
            data = list(_pending_devices.values())
        with open(PENDING_DEVICES_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.chmod(PENDING_DEVICES_FILE, 0o600)
    except Exception:
        pass


def _load_pending_devices() -> None:
    try:
        with open(PENDING_DEVICES_FILE, encoding="utf-8") as f:
            data = json.load(f)
        with _devices_lock:
            for d in data:
                if isinstance(d, dict) and d.get("id"):
                    # Skip if already approved/denied during this run
                    if d["id"] not in _approved_devices and d["id"] not in _denied_devices:
                        _pending_devices[d["id"]] = d
    except Exception:
        pass


_load_approved_devices()
_load_pending_devices()


# A casual home-LAN game doesn't need a per-device approval gate — it's friction
# (every phone sits on "Awaiting approval" until the DM taps a card). Default:
# trust any device that can already reach the server. Set DND_REQUIRE_APPROVAL=1
# to restore the approve/deny gate (e.g. on an untrusted/shared network).
_REQUIRE_APPROVAL = os.environ.get("DND_REQUIRE_APPROVAL", "").strip().lower() in ("1", "true", "yes", "on")


def _device_ok(device_id: str, ip: str) -> str:
    """Return 'approved', 'pending', or 'denied' for a given device."""
    if not device_id:
        return "denied"
    _need_persist_approved = False
    _need_persist_pending  = False
    with _devices_lock:
        if device_id in _approved_devices:
            return "approved"
        if device_id in _denied_devices:
            return "denied"
        # Auto-approve localhost always, and every reachable device unless the
        # approval gate is explicitly required.
        if not _REQUIRE_APPROVAL or ip in ("127.0.0.1", "::1"):
            _approved_devices.add(device_id)
            _need_persist_approved = True
        # New LAN device with the gate on — hold and notify DM
        elif device_id not in _pending_devices:
            _pending_devices[device_id] = {
                "id":         device_id,
                "ip":         ip,
                "first_seen": _time.time(),
            }
            _need_persist_pending = True
            _broadcast({"device_request": {"id": device_id, "ip": ip}})
    # Persist outside the lock to avoid deadlock (Lock is not reentrant)
    if _need_persist_approved:
        _persist_approved_devices()
        return "approved"
    if _need_persist_pending:
        _persist_pending_devices()
    return "pending"


# ─── Staged input system ──────────────────────────────────────────────────────
# Players stage their actions from the display companion UI. When all expected
# players mark ready, the combined action is written to TRIGGER_FILE for
# wrapper.py to inject into Claude's PTY stdin.

_staged: dict[str, dict] = {}   # {char_name: {text, ready, timestamp}}
_staged_lock = threading.Lock()
_expected_count = 1             # updated when stats arrive; min 1
_autorun_threshold: Optional[int] = None  # overrides _expected_count when set via push_stats --autorun-threshold

# Tracks which character names are currently sitting in .input_queue waiting
# for the DM to press Enter. Set when queue is written, cleared when wrapper
# POSTs /queue/consumed after injection. Persists through page reloads via SSE
# initial data and is broadcast to all connected clients on change.
_queue_status: list = []
_queue_status_lock = threading.Lock()

# Last autorun cycle broadcast — replayed on SSE reconnect so late-joining
# clients start the countdown from the correct elapsed position.
# Cleared when autorun_waiting=false (turn resolved or autorun disabled).
_autorun_cycle: Optional[dict] = None
_autorun_cycle_lock = threading.Lock()


def _normalize_slot(slot: dict) -> None:
    """Coerce a spell-slot entry to the canonical {used, max} shape in place.

    Tolerates legacy/alt payloads that use `remaining` instead of `used`.
    Without this, _slot_use/_slot_restore raise KeyError on a slot stored
    under the alt schema (e.g. after a long-rest --spell-slots full-replace).
    """
    if "used" in slot:
        return
    mx = slot.get("max", 0)
    if "remaining" in slot:
        slot["used"] = max(mx - int(slot.get("remaining", 0)), 0)
    else:
        slot["used"] = 0


def _staged_snapshot() -> dict:
    """Return a serialisable copy of the staged dict (no IP field)."""
    return {k: {"text": v["text"], "ready": v["ready"]} for k, v in _staged.items()}


_queue_file_lock = threading.Lock()


def _queue_append(content: str) -> None:
    """Add lines to .input_queue, one entry per line.

    Appending rather than overwriting keeps every entry that lands before the
    DM drains the file: a phone roll and a typed action, or two fired actions.
    The DM's loop takes the file as soon as it exists, so it never exists
    without its lines: a new queue is written aside and moved into place, and
    an existing one gets the lines in a single append. The lock keeps two
    requests from writing at once and fusing their lines.
    """
    data = content.encode("utf-8")
    with _queue_file_lock:
        try:
            fd = os.open(QUEUE_FILE, os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0))
        except FileNotFoundError:
            fresh = QUEUE_FILE + ".new"
            with open(fresh, "wb") as f:
                f.write(data)
            os.replace(fresh, QUEUE_FILE)
            return
        try:
            os.write(fd, (b"\n" if os.fstat(fd).st_size else b"") + data)
        finally:
            os.close(fd)


def _check_auto_trigger() -> None:
    """Move staged-and-ready actions into the DM-gated queue file (.input_queue).

    .input_queue is NOT injected immediately — wrapper.py picks it up the next
    time the DM presses Enter (or Claude explicitly triggers via .input_trigger).
    This gives the DM control over when player actions enter Claude's context.
    """
    with _staged_lock:
        if not _staged:
            return
        everybody_ready = "Everybody" in _staged and _staged["Everybody"]["ready"]
        all_ready       = all(v["ready"] for v in _staged.values())
        threshold       = _autorun_threshold if _autorun_threshold is not None else _expected_count
        enough          = len(_staged) >= threshold or everybody_ready
        if not (all_ready and enough):
            return
        char_names = list(_staged.keys())
        # Each move with the rolls its phone sent with it, rolls first.
        fired      = [(c, _roll_texts(c, e.get("rolls", [])), e["text"]) for c, e in _staged.items()]
        lines      = [line for c, rolls, text in fired
                      for line in [f"[{c}] (roll): {r}" for r in rolls] + [f"[{c}]: {text}"]]
        _staged.clear()

    try:
        _queue_append("\n".join(lines))
    except Exception:
        char_names = []
    else:
        # Each move as it went to the DM, after the rolls held for it.
        for c, rolls, text in fired:
            for r in rolls:
                _game_log(f"{c} (roll)", r)
            _game_log(c, text)

    if char_names:
        with _queue_status_lock:
            _queue_status.clear()
            _queue_status.extend(char_names)
    _broadcast({"staged_inputs": {}, "queue_status": list(char_names)})


def _token_ok() -> bool:
    """Return True if the request carries the correct LAN token (or we're in localhost mode)."""
    if _lan_token is None:
        return True   # localhost mode — no token required
    provided = request.headers.get("X-DND-Token", "")
    return hmac.compare_digest(provided, _lan_token)


app = Flask(__name__)

app.config['TEMPLATES_AUTO_RELOAD'] = True
# Any origin may call the display's routes, except the player journal: in
# localhost mode it has no token, so a page from another site could read a
# player's notes. The phone's page is same-origin and needs no CORS.
CORS(app, resources={r"^/(?!journal(?:/|$)).*": {}})

# Wire audio broadcast after _broadcast is defined (see bottom of file)
# — done lazily via set_broadcast() called after app is created.

# ─── Scene definitions ────────────────────────────────────────────────────────
# Each scene: keywords (weighted — more = higher priority hit),
# gradient colors [top, bottom], accent color, particle type, display label.

SCENES: dict[str, dict] = {
    "tavern": {
        "keywords": [
            "tavern", "inn", "guttered", "common room", "hearth",
            "fireplace", "ale", "mead", "barkeep", "innkeeper",
            "candle", "tallow", "flagon", "stool", "bar",
        ],
        "colors": ["#1a0800", "#2e1400"],
        "accent": "#c8601a",
        "particles": "embers",
        "label": "The Inn",
    },
    "dungeon": {
        "keywords": [
            "dungeon", "corridor", "stone floor", "torch", "iron gate",
            "portcullis", "cell", "shackle", "pit", "dank",
        ],
        "colors": ["#080818", "#12082e"],
        "accent": "#6a3aaa",
        "particles": "dust",
        "label": "The Dungeon",
    },
    "mine": {
        "keywords": [
            "mine", "seam", "shaft", "tunnel", "ore", "pickaxe",
            "foreman", "deep seam", "ashstone", "cart", "vein",
        ],
        "colors": ["#0a0a0a", "#1a1008"],
        "accent": "#806040",
        "particles": "dust",
        "label": "The Mine",
    },
    "cave": {
        "keywords": [
            "cave", "cavern", "stalactite", "stalagmite", "underground",
            "grotto", "dripping", "echo", "subterranean",
        ],
        "colors": ["#0a1520", "#0a1030"],
        "accent": "#2060a0",
        "particles": "mist",
        "label": "The Cavern",
    },
    "forest": {
        "keywords": [
            "forest", "wood", "tree", "branch", "leaves", "undergrowth",
            "hollow wood", "canopy", "root", "bark", "moss", "fern",
            "thicket", "grove",
        ],
        "colors": ["#041008", "#081a04"],
        "accent": "#40a040",
        "particles": "leaves",
        "label": "The Forest",
    },
    "castle": {
        "keywords": [
            "castle", "rampart", "battlement", "keep", "parapet",
            "drawbridge", "moat", "throne", "great hall", "manor",
        ],
        "colors": ["#0e0e1a", "#1a1a2e"],
        "accent": "#8080c0",
        "particles": "dust",
        "label": "The Castle",
    },
    "mountain": {
        "keywords": [
            "mountain", "snow", "peak", "blizzard", "frost", "glacier",
            "avalanche", "ridge", "cliff", "altitude", "wind",
        ],
        "colors": ["#0a1020", "#1a2040"],
        "accent": "#a0c0e0",
        "particles": "snow",
        "label": "The Mountains",
    },
    "ocean": {
        "keywords": [
            "ocean", "sea", "ship", "wave", "sailor", "port", "harbour",
            "dock", "tide", "storm", "mast", "hull", "water",
        ],
        "colors": ["#000d1a", "#001a33"],
        "accent": "#0060a0",
        "particles": "ripples",
        "label": "The Sea",
    },
    "desert": {
        "keywords": [
            "desert", "sand", "dune", "oasis", "scorching", "arid",
            "mirage", "camel", "sphinx",
        ],
        "colors": ["#1a0f00", "#2e1a00"],
        "accent": "#c08030",
        "particles": "sand",
        "label": "The Desert",
    },
    "ruins": {
        "keywords": [
            "ruins", "ruin", "crumble", "crumbling", "rubble", "ancient",
            "overgrown", "collapsed", "forgotten", "desolate", "remnant",
        ],
        "colors": ["#100e04", "#1e1a08"],
        "accent": "#806830",
        "particles": "dust",
        "label": "The Ruins",
    },
    "swamp": {
        "keywords": [
            "swamp", "marsh", "bog", "mud", "murky", "fetid", "reed",
            "mire", "sludge", "stagnant",
        ],
        "colors": ["#080e04", "#0e1808"],
        "accent": "#406020",
        "particles": "mist",
        "label": "The Swamp",
    },
    "crypt": {
        "keywords": [
            "crypt", "tomb", "grave", "coffin", "undead", "bones",
            "skeleton", "lich", "mausoleum", "burial", "sarcophagus",
            "dead", "death",
        ],
        "colors": ["#08000a", "#140014"],
        "accent": "#602060",
        "particles": "smoke",
        "label": "The Crypt",
    },
    "fire": {
        "keywords": [
            "fire", "flame", "burn", "blaze", "inferno", "conflagration",
            "ember", "char", "smoke", "ash cloud",
        ],
        "colors": ["#1a0500", "#2e0800"],
        "accent": "#ff4400",
        "particles": "embers",
        "label": "The Fire",
    },
    "arcane": {
        "keywords": [
            "arcane", "magic", "spell", "enchant", "rune", "glyph",
            "mystical", "ritual", "incantation", "ward", "sigil",
            "thaumaturgy", "sorcery",
        ],
        "colors": ["#080020", "#12003a"],
        "accent": "#8040ff",
        "particles": "sparks",
        "label": "The Arcane",
    },
    "city": {
        "keywords": [
            "city", "market", "street", "crowd", "village", "town",
            "square", "cobble", "district", "quarter", "merchant",
            "ashenveil",
        ],
        "colors": ["#0a0f1a", "#15202e"],
        "accent": "#6080a0",
        "particles": "rain",
        "label": "The Town",
    },
    "night": {
        "keywords": [
            "night", "midnight", "moon", "star", "dark sky",
            "constellation", "celestial", "dusk", "twilight",
        ],
        "colors": ["#000008", "#04000f"],
        "accent": "#4060a0",
        "particles": "stars",
        "label": "The Night",
    },
    "temple": {
        # `lantern` and `cleric` REMOVED. Every other word here names a place
        # or a fixture of one -- a nave, an altar, incense. Those two named a
        # thing a character CARRIES and a thing a character IS, so they scored
        # wherever the party went: measured, three mentions of a lantern in a
        # room with no other keyword present rendered the room as THE TEMPLE,
        # and so did a cleric walking down a road.
        #
        # `prayer` is the weakest survivor and is kept: people pray in
        # foxholes, but it at least describes an act performed AT the place.
        "keywords": [
            "temple", "shrine", "altar", "holy", "sacred", "chapel",
            "prayer", "incense", "pew", "nave",
            "pale flame",
        ],
        "colors": ["#0e0c18", "#1a1428"],
        "accent": "#c0a060",
        "particles": "smoke",
        "label": "The Temple",
    },
}

# Priority order — checked in sequence; first match wins per chunk
SCENE_PRIORITY = [
    "mine", "crypt", "arcane", "fire", "temple", "dungeon", "cave",
    "forest", "swamp", "castle", "ocean", "mountain", "desert", "ruins",
    "tavern", "city", "night",
]

# ─── ANSI / TUI chrome stripping ─────────────────────────────────────────────

class _ANSIState:
    """Character-by-character ANSI escape-sequence state machine.

    Regex approaches fail when the PTY delivers bytes one at a time, splitting
    sequences like \\x1b[4;2m across chunk boundaries.  This state machine
    carries its state across calls so cross-chunk splits are handled correctly.

    States
    ------
    normal   → emitting regular characters
    esc      → saw ESC (0x1B), waiting to see what kind of sequence follows
    csi      → inside CSI sequence (ESC [ … letter)
    osc      → inside OSC sequence (ESC ] … BEL or ST)
    osc_esc  → inside OSC, just saw ESC — might be the ST terminator (ESC \\)
    """

    __slots__ = ("_s",)

    def __init__(self) -> None:
        self._s: str = "normal"

    def feed(self, text: str) -> str:
        out: list[str] = []
        s = self._s
        for ch in text:
            c = ord(ch)
            if s == "normal":
                if c == 0x1B:
                    s = "esc"
                elif c >= 0x20 or c in (0x09, 0x0A):   # printable / tab / newline
                    out.append(ch)
                # else: other control char (bell, etc.) — discard
            elif s == "esc":
                if ch == "[":
                    s = "csi"
                elif ch == "]":
                    s = "osc"
                else:
                    s = "normal"    # 2-char ESC sequence; discard both bytes
            elif s == "csi":
                if 0x40 <= c <= 0x7E:   # final byte of CSI
                    s = "normal"
                elif c == 0x1B:         # unexpected ESC — start fresh
                    s = "esc"
                # else: parameter / intermediate byte, keep consuming
            elif s == "osc":
                if c == 0x07:           # BEL terminates OSC
                    s = "normal"
                elif c == 0x1B:
                    s = "osc_esc"
                # else: OSC payload, keep consuming
            elif s == "osc_esc":
                s = "normal" if ch == "\\" else "osc"
        self._s = s
        return "".join(out)


_ansi = _ANSIState()
_ansi_lock = threading.Lock()

_BOX_CHARS = set("╭╮╰╯│─┌┐└┘├┤┬┴┼━═║╔╗╚╝")
_BOX_CHAR_STRIP = "╭╮╰╯│─┌┐└┘├┤┬┴┼━═║╔╗╚╝"  # same set as string for str.strip()

# Characters used by Claude CLI spinner / prompt / UI
_SPINNER_CHARS = set("✽⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏◐◓◑◒◌◎●")
_PROMPT_STARTS = ("❯", ">", "·", "▸", "ℹ", "✓", "⚠", "✗", "⟳", "↳")

# Model/plan banner rows as the Claude CLI prints them: "Sonnet 4.5 · Claude
# Max", "Opus 4.1 (1M context) · Claude Pro", "Claude Code v2.0.14",
# "claude-sonnet-4-5-20250929" (also with a provider prefix, "@date", ":0" or
# "[1m]"), "Model: Default (Opus 4.5)", "Welcome to Claude Code!". The row's
# first piece decides. A full id, the product with its version, or a model
# name with a point version is chrome on its own. A model name with a bare
# number ("Opus 4") counts only when a plan or model name follows it, and a
# plan word ("Professional", "Claude Max") never leads a banner row. Matching
# the words anywhere in a line dropped narration: "a professional",
# "an octopus", "recites a sonnet", "Professional · 2 gp/day".
def _model_name(version: str) -> str:
    """'Sonnet 4.5', 'Claude Opus 4.1', 'Claude 3.5 Sonnet', '… (1M context)'."""
    return (rf"(?:(?:claude\s+)?(?:opus|sonnet|haiku)\s+\d{version}"
            rf"|claude\s+\d{version}\s+(?:opus|sonnet|haiku))(?:\s*\([^()]*context\))?")


_HEADER_PIECE = re.compile(
    r"(?:model:\s*(?:default\s*\()?)?(?:"
    + _model_name(r"\.\d+")
    + r"|(?:[\w.]*[./])?claude-(?:\d|opus|sonnet|haiku)[\w.\-]*(?:@\d+)?(?::\d+)?(?:\[\w+\])?"
    r"|claude\s*code(?:\s+v?\d+(?:\.\d+)*)?"
    r"|welcome\s+to\s+claude\s+code(?:\s+research\s+preview)?!?"
    r")\)?",
    re.I,
)
_MODEL_PIECE = re.compile(_model_name(r"(?:\.\d+)?"), re.I)
_PLAN_PIECE = re.compile(r"claude\s*(?:pro|max|team)|api\s+usage\s+billing|professional", re.I)
# Separators between the pieces of a header or status row.
_HEADER_SEP = re.compile(r"\s+[·•|]\s+|\s*│\s*")
# The block-element logo beside the CLI banner (▐▛███▜▌) and its ✻ mark.
_HEADER_LEAD = "".join(chr(cp) for cp in range(0x2580, 0x25A0)) + "✻ "


def _handle_cr(text: str) -> str:
    """Handle carriage returns the way a real terminal would.

    Two distinct cases:
      \\r\\n  — a real newline (\\r\\n line ending).  Normalise to \\n first
                so the content is preserved.
      bare \\r — cursor-to-column-0 for in-place token updates.  Claude CLI
                streams each token by rewriting the current line:
                  "The" → \\r"The Gut" → \\r"The Gutte" → …
                Keep only the last segment (= the final written state).
    """
    # Step 1: treat \\r\\n as a real newline — must come before bare-\\r logic
    text = text.replace("\r\n", "\n")

    # Step 2: handle remaining bare \\r (in-place rewrites)
    lines = text.split("\n")
    result = []
    for line in lines:
        if "\r" in line:
            parts = line.split("\r")
            result.append(parts[-1])   # last segment = final state of the line
        else:
            result.append(line)
    return "\n".join(result)


def _strip_ansi(text: str) -> str:
    text = _handle_cr(text)
    with _ansi_lock:
        text = _ansi.feed(text)
    return text


def _is_chrome(line: str) -> bool:
    """Return True for lines that are TUI chrome, not DM narration.

    The Claude CLI wraps responses in a box:
        ╭──────────────────╮
        │ narration text   │
        ╰──────────────────╯
    We strip the border characters from line edges first so that content
    lines like "│ The tavern smells of ale │" are NOT filtered — only pure
    border rows (all box chars, no letters) are treated as chrome.
    """
    stripped = line.strip()

    if not stripped:
        return False   # keep blank lines — they separate paragraphs

    # Strip leading/trailing box-drawing border chars to expose the real content.
    # "│ The tavern smells of ale │" → "The tavern smells of ale"
    content = stripped.strip(_BOX_CHAR_STRIP + " ")

    # If nothing remains, the line was entirely box-drawing chrome (a border row).
    if not content:
        return True

    # All remaining checks operate on content (without box border decoration).
    c = content

    # CLI prompt / spinner lines
    if c[0] in _SPINNER_CHARS:
        return True
    if c.startswith(_PROMPT_STARTS):
        return True

    # Common spinner word patterns (e.g. "Thinking…")
    if re.match(r"^[A-Z][a-z]+ing…?$", c):
        return True

    # Claude branding / metadata
    if "claude.ai" in c.lower():
        return True

    # Session-resume instructions emitted at end of response
    if c.startswith("Resume this session with:") or re.match(r"^claude\s+--resume\s+", c):
        return True

    # Status-bar patterns: cost, token counts, rate-limit bars
    # Note: "Tokens300/0" has no space — use \s* not \s+
    if re.search(r"Tokens\s*\d|5hr:|7d:|Session:|Total:\s*\$", c):
        return True

    # Model/plan header rows ("Sonnet 4.6", "Opus 4.5 · Claude Max",
    # "Claude Code v2.0.14"), never prose that mentions those words.
    pieces = _HEADER_SEP.split(c.lstrip(_HEADER_LEAD), 2)
    if _HEADER_PIECE.fullmatch(pieces[0]):
        return True
    if (len(pieces) > 1 and _MODEL_PIECE.fullmatch(pieces[0])
            and (_PLAN_PIECE.fullmatch(pieces[1]) or _MODEL_PIECE.fullmatch(pieces[1]))):
        return True

    # Tool-use labels emitted by Claude CLI ("Bash command", "Read command", etc.)
    if re.match(r"^(Bash|Read|Write|Edit|Glob|Grep|WebFetch|WebSearch|TaskCreate|TaskUpdate|TaskGet|TaskList|NotebookEdit|Agent|ToolSearch|ExitPlanMode|EnterPlanMode|ScheduleWakeup|Monitor|RemoteTrigger|CronCreate|CronDelete|CronList|AskUserQuestion)(\s+(command|tool|result|call))?$", c, re.I):
        return True

    # Timestamp-prefixed lines ("3ts ago …", "2m ago …") — UI timestamps concatenated with content
    if re.match(r"^\d+\s*[smhdt]+s?\s*(ago\s*)?[A-Z]", c):
        return True

    # Bare numbers (token counts, cursor column positions, etc.)
    if re.match(r"^\d+$", c):
        return True

    # Single stray characters that are ANSI/escape remnants, not real words
    if len(c) == 1 and not c.isalpha():
        return True

    # Very short fragments with no word in them (≤3 chars) are escape-code
    # residue, not narration. "A word" is decided per character with
    # str.isalpha, not [a-zA-Z]: the ASCII test dropped 「好的」, 「はい。」,
    # 「不。」, 「Да.」 and 「Нет」 while keeping "No.". Two letters make a word in
    # any script; in a script without case (Han, Kana, Hangul) one letter is
    # already a word -- 不 is "no".
    if len(c) <= 3:
        letters = [ch for ch in c if ch.isalpha()]
        caseless_word = any(unicodedata.category(ch) == "Lo" for ch in letters)
        if len(letters) < 2 and not caseless_word:
            return True

    return False


def _clean(text: str) -> str:
    text = _strip_ansi(text)
    lines = text.split("\n")
    kept = []
    for line in lines:
        if _is_chrome(line):
            continue
        # Strip box-border chars from edges so content reaches the browser clean.
        s = line.strip().strip(_BOX_CHAR_STRIP + " ")
        # Blank line → preserve as paragraph separator
        kept.append(s if s else "")
    # Collapse runs of more than two consecutive blank lines
    result = re.sub(r"\n{3,}", "\n\n", "\n".join(kept))
    return result


# ─── Scene detection ──────────────────────────────────────────────────────────

_current_scene_name: str = "tavern"   # default — we start in the inn
_scene_buffer: list[str] = []
_BUFFER_WINDOW = 20   # analyse last N cleaned chunks together

# How much evidence a scene change needs. A bare `max()` over keyword counts
# meant ONE stray keyword could move the background, and two plausible scenes
# traded it back and forth on a one-point edge.
#
# MARGIN is the gap a challenger must open over the scene already on screen.
# The INCUMBENT BONUS lets the current scene defend itself even after its own
# keywords have scrolled out of the window, which is the usual case for a long
# scene: a fight in a crypt stops saying "crypt" after the first line.
#
# The bonus is 1 rather than 2 by measurement against this repo's own keyword
# lists, not by feel. A genuine transition narrated over three chunks --
# arriving at a city -- scores 4; incidental noise, a couple of night words
# while at sea, scores 2. With MARGIN 2 an aged-out incumbent needs the
# challenger at 3, which admits the real change and blocks the noise. At 2 the
# bar becomes 4 and a genuine arrival stops registering.
#
# There is deliberately NO separate minimum-hits floor. One was written here
# first and it could never fire: the test below requires
# `best >= scores.get(current, 0) + BONUS + MARGIN`, which is at least 3, so a
# floor of 2 is unreachable for every input. A constant that decides nothing
# reads as protection and is not, so it is gone rather than documented.
_SCENE_SWITCH_MARGIN = 2    # a challenger must beat the scene on screen by this
_SCENE_INCUMBENT_BONUS = 1


def _keyword_pattern(keyword: str) -> "re.Pattern":
    r"""Match `keyword` as a whole word where the script has word delimiters.

    Scored with `window.count(kw)` before this, which is a SUBSTRING count:
    the arcane keyword `ward` matched inside "deputy warden", so a prison
    fight scored as arcane. It also matches "wardrobe", "forward", "steward".

    Anchors are applied only for keywords in a script that separates words. A
    campaign may override a scene's keyword list in its own language (the lists
    shipped here are English), and `\b` is an impossible condition for Han,
    Kana, Hangul or Thai -- see scripts/script_ranges.py.
    """
    return script_ranges.whole_word_pattern(keyword)


@_functools.lru_cache(maxsize=512)
def _cached_keyword_pattern(keyword: str) -> "re.Pattern":
    return _keyword_pattern(keyword)


def _detect_scene(text: str) -> Optional[dict]:
    global _current_scene_name, _scene_buffer

    _scene_buffer.append(text.lower())
    if len(_scene_buffer) > _BUFFER_WINDOW:
        _scene_buffer.pop(0)

    window = " ".join(_scene_buffer)

    scores: dict[str, int] = {}
    for scene_name in SCENE_PRIORITY:
        scene = SCENES[scene_name]
        score = sum(len(_cached_keyword_pattern(kw).findall(window))
                    for kw in scene["keywords"])
        if score > 0:
            scores[scene_name] = score

    if not scores:
        return None

    best = max(scores, key=lambda k: scores[k])
    if best == _current_scene_name:
        return None   # no change
    # `_current_scene_name` may not be in `scores` at all once its keywords
    # have scrolled out of the window -- that is the case the bonus is for.
    held = scores.get(_current_scene_name, 0) + _SCENE_INCUMBENT_BONUS
    if scores[best] - held < _SCENE_SWITCH_MARGIN:
        return None

    _current_scene_name = best
    return SCENES[best] | {"name": best}


# ─── SSE client registry ─────────────────────────────────────────────────────

_clients: list[queue.Queue] = []
_clients_lock = threading.Lock()
# Maps a connected SSE client (queue) → the character it's bound to, if any.
# Phones connect to /stream?character=<name>; the main display has no character.
# Lets a dice-request know whether a target PC has a live phone (→ route there)
# or not (→ open the on-screen roller). Guarded by _clients_lock.
_client_chars: "dict[queue.Queue, str]" = {}


def _phone_present(char: str) -> bool:
    """True if some connected phone is bound to this character (case-insensitive)."""
    c = (char or "").strip().lower()
    if not c:
        return False
    with _clients_lock:
        return c in _client_chars.values()

# ─── Text replay log ──────────────────────────────────────────────────────────
# Stores cleaned text chunks so late-connecting browsers can catch up.
# Persisted to LOG_FILE so it survives Flask restarts (Chromecast reconnects, new sessions).
# Full body retention (player requirement, 2026-08-18): cap raised 60 → 2000 with
# full reload at startup (_load_log), so cross-session body text stays recoverable
# and archivable in both formats. On plugin updates, re-check these three spots.
_text_log: deque = deque(maxlen=2000)
_text_log_lock = threading.Lock()

# ─── Session tail buffer ──────────────────────────────────────────────────────
# Rolling buffer of the last 30 text events — written to session_tail.json after
# every /chunk POST so it survives crashes. Read at /dnd load for display replay.
# Path is campaign-specific so tails from different campaigns don't overwrite each other.
#
# ROBUSTNESS GUARANTEES (after the 2026-05-01 wipe-bug fix):
#   1. _load_tail is NON-DESTRUCTIVE: it never wipes the in-memory buffer based
#      on an empty/filtered-out load. If the file is empty, missing, or every
#      entry is filtered out by campaign mismatch, the existing buffer stays.
#   2. _persist_tail SKIPS ON EMPTY: it never overwrites an existing non-empty
#      file with an empty buffer. This breaks the "filter zeros buffer →
#      persist writes [] → file lost" failure chain.
#   3. _persist_tail uses ATOMIC WRITES: writes to a tempfile and atomically
#      renames into place, so a partial/crashed write can never produce a
#      truncated or zero-byte file.
#   4. The legacy fallback path is GONE. Tails only ever land in the campaign-
#      specific file. If CAMP_FILE is missing/empty when persist would fire,
#      we keep the buffer in memory and skip the write rather than dropping
#      events into a shared file that bleeds across campaigns.
_tail_buffer: deque = deque(maxlen=30)
_tail_lock   = threading.Lock()
# One tail write at a time, so the newest lines are written last; and one
# campaign switch at a time. A line on its way to the screens takes neither.
_tail_write_lock      = threading.Lock()
_campaign_switch_lock = threading.Lock()


def _active_campaign_name() -> Optional[str]:
    # A .campaign that can't be read or isn't UTF-8 is no campaign, so the
    # next --set-campaign replaces it.
    try:
        return open(CAMP_FILE, encoding="utf-8").read().strip() or None
    except (OSError, ValueError):
        return None


def _tail_file_for(camp: str) -> "str | None":
    """Campaign `camp`'s tail path, or None for no campaign. Finding the folder
    can copy a legacy campaign, so it is never done under the feed locks."""
    try:
        if camp:
            return str(_find_campaign(camp) / "session_tail.json")
    except Exception:
        pass
    return None


def _get_tail_file() -> "str | None":
    """Return the campaign-specific tail path, or None if no campaign is set.

    Previously this fell back to a process-local path on the skill side. That
    fallback caused tail bleed across campaigns and made the wipe-on-load bug
    much harder to diagnose. The new contract: campaign-specific or nothing.
    """
    return _tail_file_for(_active_campaign_name() or "")


def _write_tail(path: "str | None", data: list) -> None:
    """Write tail lines to `path`. Refuses to overwrite content with empty.

    Atomic-write guarantee: writes to <path>.tmp then renames, so observers
    (the next /dnd load reading the file) never see a partial or zero-byte
    state. Called with _tail_write_lock held.
    """
    if not path:
        # No active campaign — keep the buffer in memory, skip disk.
        return
    try:
        # Skip-on-empty guard: never blank a file that currently has content.
        if not data and os.path.exists(path):
            try:
                if os.path.getsize(path) > 2:  # 2 bytes = "[]"
                    print(f"_persist_tail: skipping empty write — {path} has content",
                          file=sys.stderr)
                    return
            except OSError:
                pass
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    except Exception as e:
        print(f"_persist_tail: write failed: {e}", file=sys.stderr)


def _persist_tail() -> None:
    """Write _tail_buffer to the active campaign's tail file."""
    with _tail_write_lock:
        with _tail_lock:
            # The campaign and its lines together: a switch can't fall between.
            camp = _active_campaign_name() or ""
            data = list(_tail_buffer)
        _write_tail(_tail_file_for(camp), data)


def _same_campaign(a: str, b: str) -> bool:
    """Whether two campaign names lead to one folder. On a case-insensitive
    disk "Demo" is "demo", and a link can name a campaign's folder."""
    if a == b:
        return True
    if not (a and b):
        return False
    try:
        pa, pb = _find_campaign(a), _find_campaign(b)
        sa, sb = os.stat(pa), os.stat(pb)
        if sa.st_ino and sb.st_ino:
            return os.path.samestat(sa, sb)
        # Some SMB and FAT volumes give every file inode 0: compare the paths.
        return os.path.normcase(os.path.realpath(pa)) == os.path.normcase(os.path.realpath(pb))
    except (OSError, ValueError):
        return False


def _tail_on_disk(camp: str) -> list:
    """Campaign `camp`'s saved tail: its last 30 entries stamped with its
    folder or not stamped, [] when there are none. Reads files, so it is never
    called under the feed locks."""
    path = _tail_file_for(camp)
    if not path:
        return []
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []  # No file yet
    except (OSError, json.JSONDecodeError) as e:
        print(f"_load_tail: read failed for {path}: {e}", file=sys.stderr)
        return []
    if not isinstance(data, list):
        print(f"_load_tail: file content is not a list — leaving buffer alone",
              file=sys.stderr)
        return []

    candidate: list = []
    same: dict = {}   # stamp -> whether it names this campaign's folder
    for item in data[-30:]:
        if not isinstance(item, dict):
            continue
        item_camp = item.get("_camp", "")
        if not isinstance(item_camp, str):
            continue   # a malformed stamp: never let it stop the display starting
        # If the entry stamps a different campaign, skip it. Entries with no
        # stamp are kept (legacy data + tolerance).
        if item_camp:
            if item_camp not in same:
                same[item_camp] = _same_campaign(item_camp, camp)
            if not same[item_camp]:
                continue
        candidate.append(item)
    return candidate


def _load_tail() -> None:
    """Load tail from disk into the buffer. NON-DESTRUCTIVE on empty/mismatch.

    Old behavior: cleared the buffer first, then re-appended filtered entries.
    This created the wipe bug: if every entry was filtered out (campaign
    mismatch) the buffer ended up empty and the next persist wrote [] to disk.

    New behavior: build the candidate buffer first, then ONLY swap it into
    place if at least one entry survived filtering. If nothing survives, the
    in-memory buffer is left alone — preserves whatever was already loaded.
    """
    candidate = _tail_on_disk(_active_campaign_name() or "")
    if not candidate:
        # Loaded data filtered down to nothing. DO NOT replace the buffer —
        # this is the wipe-bug guard.
        return
    with _tail_lock:
        _tail_buffer.clear()
        _tail_buffer.extend(candidate)


# On Windows os.replace fails while another handle has .campaign open (a
# reader such as /health or the narrator voice): tried this many times, 150 ms
# of waiting at most, before .campaign is written in place.
_CAMP_REPLACE_TRIES = 5


def _put_campaign_file(tmp: str, name: str) -> None:
    """Move the temp file `tmp` (holding `name`) onto .campaign, or write it
    in place when a reader holds .campaign open throughout, and say so."""
    for attempt in range(_CAMP_REPLACE_TRIES):
        try:
            os.replace(tmp, CAMP_FILE)
            return
        except PermissionError as e:
            held = e
            if attempt + 1 < _CAMP_REPLACE_TRIES:
                _time.sleep(0.01 * 2 ** attempt)
    with open(CAMP_FILE, "w", encoding="utf-8") as f:
        f.write(name)
    print(f"[campaign] could not replace {CAMP_FILE} ({held}); wrote it in place",
          file=sys.stderr)


def _switch_campaign(new_camp: str) -> None:
    """Make `new_camp` the active campaign, with its own session tail.

    A line reads the campaign once, under the feed locks (_append_log), so the
    switch takes them too, in the same order: each line goes wholly to the
    campaign before the switch or wholly to the one after. Folders are found,
    the new tail read and .campaign's replacement written before, outside
    those locks; the old campaign's last lines are written to its tail after.
    A write that fails changes nothing and says so: .campaign is replaced, not
    rewritten in place, so no reader sees it empty (see _put_campaign_file).
    """
    with _campaign_switch_lock:
        old_camp = _active_campaign_name() or ""
        changed = not _same_campaign(new_camp, old_camp)
        new_tail = _tail_on_disk(new_camp) if changed else []
        old_path = _tail_file_for(old_camp) if changed else None
        tmp = CAMP_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(new_camp)
            with _tail_write_lock:
                with _text_log_lock, _tail_lock:
                    _put_campaign_file(tmp, new_camp)
                    old_lines = list(_tail_buffer)
                    if changed:
                        # Another campaign's lines must not go into this one's
                        # tail, nor its own be lost when it has none yet.
                        _tail_buffer.clear()
                        _tail_buffer.extend(new_tail)
                # A line said before the switch may not have been written yet.
                if changed and old_path:
                    _write_tail(old_path, old_lines)
        except Exception as e:
            print(f"[campaign] could not switch to {new_camp!r}: {e}", file=sys.stderr)
            raise
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass


_load_tail()


def _persist_log() -> None:
    """Write the current text log to disk. Called after every chunk."""
    try:
        with _text_log_lock:
            data = list(_text_log)
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception:
        pass


# Every logged line gets an id that only grows: epoch milliseconds, or one more
# than the last id when two lines land in the same millisecond or the clock was
# set back. A page compares the replay's ids with the newest line it showed to
# tell which ones it missed. Each line also keeps the time it was logged
# (`ts`), which the id stops being once it runs ahead of the clock: the page
# reads aloud only missed lines from the last few minutes.
_last_log_id = 0


def _load_log() -> None:
    """Load a previously persisted text log on startup.
    Handles both old string format and new dict format."""
    global _last_log_id
    try:
        with open(LOG_FILE, encoding="utf-8") as f:
            data = json.load(f)
        with _text_log_lock:
            _text_log.clear()
            for item in data[:]:
                # Migrate old plain-string entries to dict format
                if isinstance(item, str):
                    item = {"text": item}
                _text_log.append(item)
                if isinstance(item, dict) and isinstance(item.get("id"), int):
                    _last_log_id = max(_last_log_id, item["id"])
    except Exception:
        pass


_load_log()


def _append_log(entry: dict, payload: dict, tail: bool = True) -> str:
    """Add one line to the replay log and the session tail with its id, and
    send its live message (`payload`, same id) to every open page. Sent under
    the log lock, so lines go out in id order and none lands both in a
    connecting page's replay and in its live queue (see /stream).
    `tail=False` keeps it out of the session tail, which /dnd load replays
    through send.py: for feed cards that are not part of the story.

    Returns the active campaign, read once under the log lock, which a
    campaign switch holds too: the line's tail stamp, its tail and (passed to
    _game_log) its game log are all that campaign's."""
    global _last_log_id
    with _text_log_lock:
        camp = _active_campaign_name() or ""
        if tail and camp:
            # Stamped, so another campaign never takes it into its tail.
            entry["_camp"] = camp
        now = int(_time.time() * 1000)
        _last_log_id = max(now, _last_log_id + 1)
        entry["id"] = payload["id"] = _last_log_id
        entry["ts"] = now
        _text_log.append(entry)
        if tail:
            with _tail_lock:   # in id order too: /dnd load replays the tail
                _tail_buffer.append(entry)
        _broadcast(payload)
    return camp


# ─── Character / combat stats ─────────────────────────────────────────────────
# Stored as {"players": [...], "turn_order": {...}|null}
# Players are merged by name so partial updates (just HP, just XP) work.

_current_stats: dict = {}
_stats_lock = threading.Lock()


def _persist_stats() -> None:
    try:
        with _stats_lock:
            data = dict(_current_stats)
        with open(STATS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception:
        pass


def _load_stats() -> None:
    global _expected_count
    try:
        with open(STATS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        with _stats_lock:
            _current_stats.update(data)
        # Initialise expected player count from persisted stats so solo-mode
        # detection is correct immediately after restart, without waiting for
        # the next /stats POST.
        loaded_players = data.get("players", [])
        if loaded_players:
            _expected_count = max(1, len(loaded_players))
    except Exception:
        pass


_load_stats()


# ─── Player input queue ───────────────────────────────────────────────────────
# Stores actions submitted from the display companion (iPad etc.) until the DM
# triggers the next turn. Drained by check_input.py via /player-input/drain.

_input_queue: list[dict] = []
_input_lock = threading.Lock()

# Pending DM-issued dice requests:
#   request_id → {chars: set[str], meta: {...}, started_at: float, results: [roll, ...]}
# A request is "complete" when its chars set is empty (every prescribed player rolled).
# send.py --wait polls GET /dice-request/<id> to know when the DM can move on, and
# prints the rolls it returns.
_dice_pending: dict = {}
_dice_pending_lock = threading.Lock()
# Rolls of the most recently completed requests (request_id → [roll, ...]), so a
# poll that lands after the last roll still gets every value. Oldest dropped first.
_dice_done: dict = {}
_DICE_DONE_KEEP = 50


def _dice_pending_snapshot() -> list:
    with _dice_pending_lock:
        return [
            {"request_id": rid, "pending": sorted(e["chars"]), "label": e["meta"].get("label", "")}
            for rid, e in _dice_pending.items() if e["chars"]
        ]


def _load_input_queue() -> None:
    global _input_queue
    try:
        with open(INPUT_FILE, encoding="utf-8") as f:
            _input_queue = json.load(f)
    except Exception:
        _input_queue = []


def _persist_input_queue() -> None:
    try:
        with open(INPUT_FILE, "w", encoding="utf-8") as f:
            json.dump(_input_queue, f)
    except Exception:
        pass


_load_input_queue()


def _broadcast(payload: dict) -> None:
    with _clients_lock:
        dead = []
        for q in _clients:
            try:
                q.put_nowait(payload)
            except queue.Full:
                dead.append(q)
        for q in dead:
            _clients.remove(q)
            _client_chars.pop(q, None)


# ─── Routes ──────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    # Pass LAN token to template so the browser can authenticate /help-request
    return render_template(
        "index.html",
        lan_token=_lan_token or "",
        narrator_voice=_read_narrator_voice(),
        tts_available=(_tts is not None),
    )


@app.route("/icons/<path:filename>")
def serve_icon(filename):
    """Serve icons, favicon, and brand assets from display/icons/."""
    _icons_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons")
    return send_from_directory(_icons_dir, filename)


@app.route("/favicon.ico")
def favicon():
    _icons_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons")
    return send_from_directory(_icons_dir, "favicon.ico",
                               mimetype="image/vnd.microsoft.icon")


@app.route("/srd-lookup")
def srd_lookup():
    """Look up a spell, item, condition, feature, or monster by name.

    Query params:
        name      — the name to look up (required)
        category  — spell | item | equipment | magic_item | condition | monster | feature (optional)
        level     — character level (1–20); collapses scale progressions to the matching entry

    Returns JSON: {"found": bool, "name": str, "category": str, "text": str}
    """
    name     = request.args.get("name", "").strip()[:120]
    category = request.args.get("category", "").strip().lower() or None
    level_s  = request.args.get("level", "").strip()
    level    = int(level_s) if level_s.isdigit() and 1 <= int(level_s) <= 20 else None
    if not name:
        return jsonify({"found": False, "error": "name required"}), 400
    if not _SRD_AVAILABLE or _lookup is None:
        return jsonify({"found": False, "error": "SRD dataset not loaded"}), 503

    text = _lookup.lookup_with_level(name, category=category, level=level)
    if text:
        rec = _lookup.lookup_record(name, category=category)
        resolved_cat = (rec or {}).get("_cat", category or "")
        return jsonify({"found": True, "name": name, "category": resolved_cat, "text": text})
    # Not found — offer near-miss "did you mean?" suggestions (typo recovery)
    # plus the wikidot fallback URL so the frontend can still link out.
    # `ref` is {} when there is no VERIFIED destination for this category, and
    # the frontend renders no link at all in that case: a guessed URL reads as
    # an answer and dead-ends, which is worse than saying nothing.
    ref = _lookup.reference_url(name, category=category)
    suggestions = []
    try:
        for sg_name, sg_cat in _lookup.suggest(name, category=category, n=3):
            suggestions.append({"name": sg_name, "category": sg_cat})
    except Exception:
        pass  # suggestion is best-effort; never fail the lookup over it
    return jsonify({"found": False, "name": name,
                    "reference_url": ref.get("url", ""),
                    "reference_label": ref.get("label", ""),
                    # kept so an older cached frontend still gets a link
                    "wikidot_url": ref.get("url", ""),
                    "suggestions": suggestions})


@app.route("/ping")
def ping():
    return "ok", 200


@app.route("/health")
def health():
    """Server-side integrity probe used by send.py --verify and external monitors.

    Returns the live counts the send-side cares about:
      - alive: always True if the route runs
      - tail_buffer: number of entries currently in the rolling tail
      - tail_file_size: size in bytes of the on-disk session_tail.json
      - text_log: number of entries in the replay log
      - campaign: the active campaign name (empty if none set)
      - clients: connected SSE clients

    No auth required — this is a liveness/monitoring endpoint, no PII or game
    content is exposed.
    """
    try:
        camp = open(CAMP_FILE, encoding="utf-8").read().strip()
    except Exception:
        camp = ""
    tail_path = _get_tail_file()
    try:
        tail_size = os.path.getsize(tail_path) if tail_path and os.path.exists(tail_path) else 0
    except OSError:
        tail_size = 0
    with _tail_lock:
        tail_count = len(_tail_buffer)
    with _text_log_lock:
        log_count = len(_text_log)
    with _clients_lock:
        client_count = len(_clients)
    return {
        "alive": True,
        "tail_buffer": tail_count,
        "tail_file_size": tail_size,
        "tail_path": tail_path or "",
        "text_log": log_count,
        "campaign": camp,
        "clients": client_count,
    }, 200


@app.route("/chunk", methods=["POST"])
def chunk():
    if not _token_ok():
        return "Forbidden", 403
    data = request.get_json(silent=True) or {}
    raw = data.get("text", "")
    if not raw:
        return "", 204

    is_action      = bool(data.get("action"))
    is_player      = bool(data.get("player"))
    is_npc         = bool(data.get("npc"))
    is_dice        = bool(data.get("dice"))
    is_tutor       = bool(data.get("tutor"))
    is_inspiration = bool(data.get("inspiration_award"))
    is_milestone_award = bool(data.get("milestone_award"))
    is_milestone_spend = bool(data.get("milestone_spend"))
    is_xp_award    = bool(data.get("xp_award"))

    # ── Milestone award/spend (stack-based reward, distinct from binary Inspiration) ──
    if is_milestone_award or is_milestone_spend:
        name = str(data.get("milestone_award") or data.get("milestone_spend") or "").strip()[:80]
        label = str(data.get("label") or "Milestone").strip()[:40]
        if not name:
            return "", 204
        payload: dict = {
            "milestone_award" if is_milestone_award else "milestone_spend": name,
            "label": label,
            "text": name,
        }
        log_entry: dict = dict(payload)
        if is_milestone_award and data.get("reason"):
            payload["reason"] = str(data["reason"]).strip()[:240]
            log_entry["reason"] = payload["reason"]
        _append_log(log_entry, payload)
        _persist_log()
        _persist_tail()
        return "", 204

    # Inspiration and XP awards carry no text from stdin — build synthetic text.
    if is_inspiration:
        name = str(data.get("inspiration_award", "")).strip()[:80]
        if not name:
            return "", 204
        reason = str(data.get("reason", "")).strip()[:240]
        payload: dict = {"inspiration_award": name, "text": name}
        log_entry: dict = {"inspiration_award": name, "text": name}
        if reason:
            payload["reason"] = reason
            log_entry["reason"] = reason
        _append_log(log_entry, payload)
        _persist_log()
        _persist_tail()
        # Also update player inspiration state in stats.
        # NOTE: _persist_stats() acquires _stats_lock internally — capture the snapshot
        # inside the lock, then call persist/broadcast OUTSIDE to avoid deadlock.
        stats_snapshot = None
        with _stats_lock:
            players = _current_stats.setdefault("players", [])
            match = next((p for p in players if p.get("name", "").lower() == name.lower()), None)
            if match:
                match["inspiration"] = True
                stats_snapshot = dict(_current_stats)
        if stats_snapshot is not None:
            _persist_stats()
            _broadcast({"stats": stats_snapshot})
        return "", 204

    if is_xp_award:
        xp_data = data.get("xp_award", {})
        if not isinstance(xp_data, dict):
            return "", 204
        payload = {"xp_award": xp_data, "text": xp_data.get("summary", "")}
        log_entry = {"xp_award": xp_data, "text": xp_data.get("summary", "")}
        _append_log(log_entry, payload)
        _persist_log()
        _persist_tail()
        return "", 204

    # Player/npc/dice/tutor/action text comes from send.py (no ANSI/chrome) — light clean only.
    # DM narration may come from wrapper.py — full clean.
    cleaned = raw.strip() if (is_action or is_player or is_npc or is_dice or is_tutor) else _clean(raw)
    if not cleaned.strip():
        return "", 204

    payload: dict = {"text": cleaned}

    if is_action:
        payload["action"] = data["action"]
    elif is_player:
        payload["player"] = data["player"]
    elif is_npc:
        payload["npc"] = data["npc"]
    elif is_dice:
        payload["dice"] = True
    elif is_tutor:
        payload["tutor"] = True
    else:
        # Scene detection only on DM narration
        scene = _detect_scene(cleaned)
        if scene:
            payload["scene"] = scene
            if _audio:
                _audio.on_scene_change(scene["name"])
        # SFX scan on all non-player text
        if _audio:
            _audio.on_text(cleaned)

    # Store full typed payload so replay preserves action/player/npc/dice/tutor context
    log_entry: dict = {"text": cleaned}
    if is_action:
        log_entry["action"] = data["action"]
    elif is_player:
        log_entry["player"] = data["player"]
    elif is_npc:
        log_entry["npc"] = data["npc"]
    elif is_dice:
        log_entry["dice"] = True
    elif is_tutor:
        log_entry["tutor"] = True

    camp = _append_log(log_entry, payload)   # stamped with its campaign there

    _persist_log()
    _persist_tail()
    # A replay (the session tail at /dnd load) was logged when it was first said.
    if data.get("replay"):
        pass
    elif is_action or is_player:
        # The DM's version of a move, as the screen showed it: for a move typed
        # at the terminal, all the display ever sees of it.
        who = str(data["action"] if is_action else data["player"]).strip()
        _game_log(f"{who} (DM's echo)", cleaned, camp)
    elif is_npc:
        _game_log(str(data["npc"]).strip()[:80], cleaned, camp)
    elif is_dice:
        _game_log("DM (roll)", cleaned, camp)
    elif not is_tutor:
        _game_log("Narration", cleaned, camp)
    return "", 204


@app.route("/stats", methods=["POST"])
def stats():
    """Receive character/combat stat updates. Merges players by name, replaces turn_order.

    Pass replace_players=true to replace the entire player list (use on /dnd load to
    prevent stale characters from a previous campaign persisting in the sidebar).
    """
    if not _token_ok():
        return "Forbidden", 403
    data = request.get_json(silent=True) or {}
    if not data:
        return "", 204

    _effect_expire_events: list[dict] = []
    removed: list = []
    with _stats_lock:
        if "players" in data:
            # replace_players=true wipes the list first — used on campaign load
            if data.get("replace_players"):
                _current_stats["players"] = []
            existing_players: list = _current_stats.setdefault("players", [])
            for incoming in data["players"]:
                name = incoming.get("name")
                if not name:
                    continue
                match = next((p for p in existing_players if p.get("name") == name), None)
                # Keys prefixed with _ are mutation ops, not stored fields
                _MUTATION_KEYS = {
                    "_inventory_add", "_inventory_remove",
                    "_conditions_add", "_conditions_remove",
                    "_slot_use", "_slot_restore",
                    "_hd_use", "_hd_restore",
                    "_effect_start", "_effect_end",
                    "_sheet_spells",
                    "_milestone_inc", "_milestone_dec",
                }
                if match:
                    for key, val in incoming.items():
                        if key == "_inventory_add":
                            inv = match.setdefault("sheet", {}).setdefault("inventory", [])
                            if val not in inv:
                                inv.append(val)
                        elif key == "_inventory_remove":
                            sheet = match.get("sheet", {})
                            sheet["inventory"] = [
                                i for i in sheet.get("inventory", [])
                                if i.lower() != str(val).lower()
                            ]
                        elif key == "_conditions_add":
                            conds = match.setdefault("conditions", [])
                            if val not in conds:
                                conds.append(val)
                        elif key == "_conditions_remove":
                            match["conditions"] = [
                                c for c in match.get("conditions", [])
                                if c.lower() != str(val).lower()
                            ]
                        elif key == "_slot_use":
                            slots = match.setdefault("spell_slots", {})
                            lvl = str(val)
                            slot = slots.setdefault(lvl, {"used": 0, "max": 0})
                            _normalize_slot(slot)
                            slot["used"] = min(slot["used"] + 1, slot.get("max", 99))
                        elif key == "_slot_restore":
                            slots = match.setdefault("spell_slots", {})
                            lvl = str(val)
                            slot = slots.setdefault(lvl, {"used": 0, "max": 0})
                            _normalize_slot(slot)
                            slot["used"] = max(slot["used"] - 1, 0)
                        elif key == "_hd_use":
                            hd = match.setdefault("hit_dice", {"remaining": 0, "max": 0})
                            hd["remaining"] = max(hd.get("remaining", 0) - 1, 0)
                        elif key == "_hd_restore":
                            hd = match.setdefault("hit_dice", {"remaining": 0, "max": 0})
                            hd["remaining"] = min(
                                hd.get("remaining", 0) + int(val),
                                hd.get("max", 99)
                            )
                        elif key == "_effect_start":
                            # val is an effect dict: {name, duration_type, ...}
                            spell_name = val.get("name", "")
                            effects = match.setdefault("effects", [])
                            # Replace any existing effect with the same name
                            match["effects"] = [
                                e for e in effects
                                if e.get("name", "").lower() != spell_name.lower()
                            ]
                            match["effects"].append(val)
                            # Sync concentration field if this is a conc effect
                            if val.get("concentration") and spell_name:
                                match["concentration"] = spell_name
                        elif key == "_effect_end":
                            # val is the spell name string
                            spell_lower = str(val).lower()
                            removed = [
                                e for e in match.get("effects", [])
                                if e.get("name", "").lower() == spell_lower
                            ]
                            match["effects"] = [
                                e for e in match.get("effects", [])
                                if e.get("name", "").lower() != spell_lower
                            ]
                            # If the ended effect was concentration, also clear it
                            if removed and any(e.get("concentration") for e in removed):
                                if match.get("concentration", "").lower() == spell_lower:
                                    match["concentration"] = None
                        elif key == "_sheet_spells":
                            # Patch only the spells sub-key inside sheet
                            sheet = match.setdefault("sheet", {})
                            sheet["spells"] = val
                        elif key == "inspiration" and val is False:
                            match["inspiration"] = False
                        elif key == "_milestone_inc":
                            # Stack-based reward counter — Inspiration variants,
                            # homebrew Hero Coins, Bardic Inspiration tokens, etc.
                            # The label string is the value; per-label cap optional.
                            label = str(val) or "Milestone"
                            ms = match.setdefault("milestones", {})
                            cap = match.get("milestone_caps", {}).get(label, 99)
                            ms[label] = min(ms.get(label, 0) + 1, cap)
                        elif key == "_milestone_dec":
                            label = str(val) or "Milestone"
                            ms = match.setdefault("milestones", {})
                            ms[label] = max(ms.get(label, 0) - 1, 0)
                            if ms.get(label, 0) == 0:
                                ms.pop(label, None)
                        elif isinstance(val, dict) and isinstance(match.get(key), dict):
                            match[key].update(val)
                        else:
                            match[key] = val
                else:
                    # Strip mutation ops — they're meaningless for new players
                    existing_players.append(
                        {k: v for k, v in incoming.items() if k not in _MUTATION_KEYS}
                    )

        # remove_players drops just the named cards; every other card stays.
        # The exact name wins; otherwise case and stray spaces are ignored, so a
        # card pushed under a slightly wrong name can still be removed.
        wanted_names = data.get("remove_players")
        if isinstance(wanted_names, str):
            wanted_names = [wanted_names]
        if wanted_names and isinstance(wanted_names, list):
            names = [p.get("name") for p in _current_stats.get("players", [])]
            for wanted in wanted_names:
                wanted = str(wanted)
                hits = [n for n in names if n == wanted] or [
                    n for n in names
                    if str(n).strip().lower() == wanted.strip().lower()]
                removed += [n for n in hits if n not in removed]
            _current_stats["players"] = [
                p for p in _current_stats.get("players", []) if p.get("name") not in removed]

        # turn_order replaces entirely (None = clear); also ticks round-based effects
        _effect_expire_events: list[dict] = []
        if "turn_order" in data:
            new_to = data["turn_order"]
            _current_stats["turn_order"] = new_to
            # Decrement round-based effects for the actor whose turn just started
            if new_to and isinstance(new_to, dict) and new_to.get("current"):
                actor = new_to["current"].lower()
                for p in _current_stats.get("players", []):
                    if p.get("name", "").lower() != actor:
                        continue
                    kept, expired = [], []
                    for eff in p.get("effects", []):
                        if eff.get("duration_type") == "rounds":
                            eff = dict(eff)  # don't mutate in-place
                            eff["duration_remaining"] = max(0, eff.get("duration_remaining", 1) - 1)
                            if eff["duration_remaining"] <= 0:
                                expired.append(eff)
                            else:
                                kept.append(eff)
                        else:
                            kept.append(eff)
                    p["effects"] = kept
                    for eff in expired:
                        was_conc = eff.get("concentration", False)
                        if was_conc and p.get("concentration", "").lower() == eff["name"].lower():
                            p["concentration"] = None
                        _effect_expire_events.append({
                            "owner": p["name"],
                            "name": eff["name"],
                            "was_concentration": was_conc,
                        })

        # world_time replaces entirely
        if "world_time" in data:
            _current_stats["world_time"] = data["world_time"]

        # factions replaces entirely ([] clears)
        # Validate: default missing standing to "Neutral" and warn so the root
        # cause (DM omitting the field when building JSON from state.md prose)
        # is surfaced in logs without silently showing "—" in the sidebar.
        if "factions" in data:
            validated_factions = []
            for f in (data["factions"] or []):
                if not isinstance(f, dict):
                    continue
                if f.get("name") and not f.get("standing"):
                    print(
                        f"[WARN] faction '{f['name']}' missing standing field — "
                        "defaulting to Neutral. Push with standing: Allied/Friendly/"
                        "Neutral/Suspicious/Hostile to show correct colour.",
                        file=sys.stderr,
                    )
                    f = dict(f)
                    f["standing"] = "Neutral"
                validated_factions.append(f)
            _current_stats["factions"] = validated_factions

        # quests replaces entirely ([] clears)
        if "quests" in data:
            _current_stats["quests"] = data["quests"]

        current = dict(_current_stats)

    # autorun_waiting / autorun_cycle — display-only signals, not stored in stats
    if "autorun_waiting" in data:
        if not data["autorun_waiting"]:
            # Turn resolved — clear stored cycle so reconnecting clients don't see stale pie
            global _autorun_cycle
            with _autorun_cycle_lock:
                _autorun_cycle = None
        _broadcast({"autorun_waiting": bool(data["autorun_waiting"])})
        if not any(k in data for k in ("players", "turn_order", "world_time", "factions",
                                        "quests", "replace_players", "remove_players", "sheet",
                                        "autorun_cycle")):
            return "", 204

    if "autorun_cycle" in data:
        with _autorun_cycle_lock:
            _autorun_cycle = data["autorun_cycle"]
        _broadcast({"autorun_cycle": data["autorun_cycle"]})
        if not any(k in data for k in ("players", "turn_order", "world_time", "factions",
                                        "replace_players", "remove_players", "sheet",
                                        "autorun_threshold")):
            return "", 204

    if "autorun_threshold" in data:
        global _autorun_threshold
        val = data["autorun_threshold"]
        _autorun_threshold = int(val) if val is not None else None
        _broadcast({"autorun_threshold": _autorun_threshold})
        if not any(k in data for k in ("players", "turn_order", "world_time", "factions",
                                        "replace_players", "remove_players", "sheet")):
            return "", 204

    # Write active campaign name so dm_help.py always reads the current campaign.
    # Also reload the tail buffer from the new campaign's session_tail.json so
    # display replay at /dnd load shows the correct campaign's last session.
    if "campaign" in data:
        try:
            _switch_campaign(str(data["campaign"]).strip())
        except Exception:
            pass
        # Resolve and stash the ruleset for this campaign so the sidebar badge
        # can render. Defaults to '2014' for legacy campaigns predating the
        # ruleset field. Wrapped in try/except so a missing paths import or
        # malformed state.md never breaks the stats endpoint.
        try:
            from paths import campaign_ruleset as _campaign_ruleset
            _rs = _campaign_ruleset(str(data["campaign"]).strip())
            with _stats_lock:
                _current_stats["ruleset"] = _rs
            current = dict(_current_stats)
        except Exception:
            pass

    # Explicit ruleset override (e.g. push_stats.py --ruleset 2024)
    if "ruleset" in data:
        rs_in = str(data.get("ruleset") or "").strip()
        if rs_in in ("2014", "2024"):
            with _stats_lock:
                _current_stats["ruleset"] = rs_in
            current = dict(_current_stats)

    _persist_stats()
    # Browsers merge incoming cards by name, so they are told which ones left.
    _broadcast({"stats": current, **({"players_removed": removed} if removed else {})})
    # Round-based effect expiries after the stats update, logged so their
    # cards survive a reconnect's replay
    for evt in _effect_expire_events:
        _append_log({"effect_expired": evt}, {"effect_expired": evt}, tail=False)
    if _effect_expire_events:
        _persist_log()

    # Update expected player count for staged-input auto-trigger
    global _expected_count
    with _stats_lock:
        players = _current_stats.get("players", [])
    _expected_count = max(1, len(players))

    return "", 204


@app.route("/effects/expire", methods=["POST"])
def effects_expire():
    """Called by browser when a time-based effect countdown reaches zero.
    Removes the effect from stats, clears concentration if applicable,
    and broadcasts effect_expired to all connected clients.
    """
    if not _token_ok():
        return "Forbidden", 403
    data  = request.get_json(silent=True) or {}
    owner = data.get("owner", "").strip()
    name  = data.get("name", "").strip()
    if not owner or not name:
        return "", 400

    expire_evt = None
    with _stats_lock:
        for p in _current_stats.get("players", []):
            if p.get("name", "").lower() != owner.lower():
                continue
            was_conc   = False
            new_effects = []
            for e in p.get("effects", []):
                if e.get("name", "").lower() == name.lower():
                    was_conc = e.get("concentration", False)
                    if was_conc and p.get("concentration", "").lower() == name.lower():
                        p["concentration"] = None
                else:
                    new_effects.append(e)
            # Every open page posts here when its countdown ends: only the
            # post that removed the effect makes a card.
            if len(new_effects) < len(p.get("effects", [])):
                expire_evt = {"owner": p["name"], "name": name, "was_concentration": was_conc}
            p["effects"] = new_effects
            break
        current = dict(_current_stats)

    if expire_evt:
        _append_log({"effect_expired": expire_evt}, {"effect_expired": expire_evt}, tail=False)
        _persist_log()
    _broadcast({"stats": current})
    _persist_stats()
    return "", 204


@app.route("/audio-toggle", methods=["POST"])
def audio_toggle():
    """Enable/disable ambient or SFX from the browser toggle switches.

    Body: {"ambient": true|false, "sfx": true|false}  (either or both keys)
    Response: {"ambient": bool, "sfx": bool, "available": bool}
    Broadcasts audio_state to all connected browsers so every device syncs.
    """
    data = request.get_json(silent=True) or {}
    if _audio:
        if "sfx" in data:
            _audio.set_sfx(bool(data["sfx"]))
        state = _audio.get_state()
    else:
        state = {"sfx": False, "available": False}
    return state, 200


@app.route("/narration-pref", methods=["POST"])
def narration_pref():
    """Set the narration-length target the DM aims for each turn.

    Body: {"target_words": int}.  0 clears the preference. Persisted to the
    runtime dir as a plain integer; check_input.py reads it and prepends a
    directive to queued player input so the DM honors it that turn — no
    separate file read required on the DM side.
    """
    if not _token_ok():
        return "Forbidden", 403
    if not _rate_ok(request.remote_addr or "?"):
        return "Rate limited", 429
    data = request.get_json(silent=True) or {}
    try:
        n = int(data.get("target_words", 0))
    except (TypeError, ValueError):
        n = 0
    n = max(0, min(5000, n))
    pref = rt("narration_target")
    try:
        if n:
            with open(pref, "w", encoding="utf-8") as f:
                f.write(str(n))
        elif os.path.exists(pref):
            os.remove(pref)
    except OSError:
        pass
    return {"target_words": n}, 200


@app.route("/roll-pref", methods=["POST"])
def roll_pref():
    """Per-character roll preference. Body: {"character": str, "mode": "auto"|"players"}.

    Persisted to runtime roll_prefs.json; check_input.py surfaces each override as a
    [[<Char> roll mode: …]] directive so the DM honors it for that character,
    overriding the campaign-wide roll_mode in state.md.

    The character name is validated against the active party via _char_ok before
    persistence — otherwise a crafted value could smuggle prompt text into the DM
    through the [[<Char> roll mode: …]] template that check_input.py emits.
    """
    if not _token_ok():
        return "Forbidden", 403
    if not _rate_ok(request.remote_addr or "?"):
        return "Rate limited", 429
    data = request.get_json(silent=True) or {}
    char = (data.get("character") or "").strip()
    mode = (data.get("mode") or "").strip().lower()
    if not char or mode not in ("auto", "players"):
        return {"ok": False}, 400
    with _stats_lock:
        known = {p["name"] for p in _current_stats.get("players", [])}
    if not _char_ok(char, known):
        return "Forbidden", 403
    pref = rt("roll_prefs.json")
    try:
        prefs = {}
        if os.path.exists(pref):
            with open(pref, encoding="utf-8") as f:
                prefs = json.load(f)
        prefs[char] = mode
        with open(pref, "w", encoding="utf-8") as f:
            json.dump(prefs, f)
    except (OSError, ValueError):
        pass
    return {"ok": True, "character": char, "mode": mode}, 200


# ─── Game log (<campaign>/transcripts/session-<N>.md) ────────────────────────
# Every narration, NPC line, roll and player move as it was sent, so the exact
# words survive compaction and summaries. N is the Session count in state.md's
# header, so a new session starts a new file with nothing to rename.

# Fails closed. Only `## Session Flags` counts (a line in DM Notes doesn't
# turn it on); there, the last line that mentions game_log or game-log, in any
# case, other than a template hint `*(...)*`, decides, and only `game_log: on`
# (or game-log; a bullet before or a note after allowed) is on: any other
# line means off.
_SESSION_FLAGS_PAT = re.compile(r"^## Session Flags\b.*?$(.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL)
_FLAG_HINT_PAT = re.compile(r"^\s*\*\(.*\)\*\s*$")
_GAME_LOG_NAME_PAT = re.compile(r"game[_-]log", re.IGNORECASE)
_GAME_LOG_ON_PAT = re.compile(r"^\s*(?:[-*+]\s+)?game[_-]log:[ \t]*on(?:\s|$)", re.IGNORECASE)
_SESSION_COUNT_PAT = re.compile(r"\*\*Session count:\*\*\s*(\d+)")
# send.py posts a long body as several /chunks, back to back: a piece from the
# same speaker within this many seconds continues the entry before it. The
# window slides (measured from the last piece), since a narration streamed in
# many pieces is one entry however long it runs.
_GAME_LOG_MERGE_SECS = 2.0
_GAME_LOG_MARKUP = re.compile(r"[*_`#\[\]<>|\\]")
_game_log_lock = threading.Lock()
_game_log_last: dict = {"path": None, "speaker": None, "ts": 0.0}


def _game_log_campaign_ok(name: str) -> bool:
    """True for a .campaign name that is one folder under campaigns/.

    The file is writable from the LAN (push_stats.py --set-campaign), and the
    log writes where the name leads: no separator, `..`, drive or dots-only.
    """
    return not (re.search(r"[/\\]", name) or ".." in name or not name.strip(".")
                or re.match(r"[A-Za-z]:", name))


def _game_log_parse(state: str) -> Optional[int]:
    """The session number if this state.md turns the log on, else None."""
    flags = _SESSION_FLAGS_PAT.search(state)
    lines = [line for line in (flags.group(1).splitlines() if flags else [])
             if _GAME_LOG_NAME_PAT.search(line) and not _FLAG_HINT_PAT.match(line)]
    if not lines or not _GAME_LOG_ON_PAT.match(lines[-1]):
        return None
    m = _SESSION_COUNT_PAT.search(state)
    return int(m.group(1)) if m else 0


# state.md is parsed again only when it changes: the result is kept by the
# file's mtime, ctime, size and inode (a rewrite that restores the mtime still
# changes the ctime), unless it was written within the last couple of seconds,
# when a same-size edit could still share its mtime.
_GAME_LOG_RACY_SECS = 2.0
_game_log_parsed: dict = {}


def _game_log_session(path) -> Optional[int]:
    """The session to log this line under, or None for no log.

    No state.md is no log, quietly, at the cost of one stat. A read that fails,
    comes back empty or shorter than the file (a rewrite in progress) is tried
    once more; failing twice skips the line (fails closed) and says so.
    """
    problem = None
    for attempt in (1, 2):
        try:
            st = path.stat()
            key = (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
            kept = _game_log_parsed.get(path)
            if kept is not None and kept[0] == key:
                return kept[1]
            data = path.read_bytes()
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            problem = e
        else:
            if data and len(data) == st.st_size:
                n = _game_log_parse(data.decode("utf-8", errors="replace"))
                if _time.time() - st.st_mtime > _GAME_LOG_RACY_SECS:
                    _game_log_parsed[path] = (key, n)
                return n
            problem = "it is empty" if not data else "it changed while it was read"
        if attempt == 1:
            _time.sleep(0.01)
    print(f"[game-log] could not read {path}: {problem}", file=sys.stderr)
    return None


def _game_log(speaker: str, text: str, camp: Optional[str] = None) -> None:
    """Append one entry to the game log of `camp` (a line's campaign, as
    _append_log read it) or else of the active campaign, if it has one on.

    Never raises: the line is already on the feed, and a log that can't be
    written must not turn it into an error.
    """
    # Found as the session tail and the narrator voice find it. Only a folder
    # whose own state.md turns the log on is ever written to.
    try:
        if camp is None:
            camp = _active_campaign_name()
        if not camp or not _game_log_campaign_ok(camp):
            return
        camp_dir = _find_campaign(camp)
    except (OSError, ValueError):
        return
    n = _game_log_session(camp_dir / "state.md")
    if n is None:
        return
    path = camp_dir / "transcripts" / f"session-{n}.md"
    # Nothing sent can pass for another entry: the speaker is one line of plain
    # text, and every line of the text is quoted.
    speaker = " ".join(_GAME_LOG_MARKUP.sub(" ", speaker).split())[:80]
    text = "\n".join(f"> {line}" if line.strip() else ">" for line in text.splitlines())
    try:
        # One writer at a time, so a continued entry is never split by another,
        # and the clock is read inside, so entries are in time order.
        with _game_log_lock:
            now = _time.time()
            last = _game_log_last
            if (last["path"] == path and last["speaker"] == speaker
                    and now - last["ts"] < _GAME_LOG_MERGE_SECS and path.exists()):
                block = f"{text}\n\n"
            else:
                stamp = _time.strftime("%Y-%m-%d %H:%M:%S", _time.localtime(now))
                block = f"**[{stamp}] {speaker}:**\n\n{text}\n\n"
                path.parent.mkdir(exist_ok=True)
                if not path.exists():
                    block = f"# Game log — {camp_dir.name}, session {n}\n\n" + block
            with open(path, "a", encoding="utf-8") as f:
                f.write(block)
            last.update(path=path, speaker=speaker, ts=now)
    except (OSError, ValueError) as e:
        # The table turned the log on: say the words were lost, not just drop them.
        print(f"[game-log] could not write {path}: {e}", file=sys.stderr)


# ─── Narrator voice (Gemini Flash TTS) ────────────────────────────────────────
# Voice selection persists per-campaign in state.md → ## Session Flags →
# `tts_voice: <name>`. Read at /index render, written by POST /voice.

_VOICE_PAT = re.compile(r"^\s*tts_voice:\s*([A-Za-z]+)\s*$", re.MULTILINE)


def _read_narrator_voice() -> str:
    """Return the active campaign's tts_voice, or the module default."""
    if _tts is None:
        return ""
    name = _active_campaign_name()
    if not name:
        return _tts.DEFAULT_VOICE
    try:
        state = _find_campaign(name) / "state.md"
        if not state.exists():
            return _tts.DEFAULT_VOICE
        text = state.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return _tts.DEFAULT_VOICE
    m = _VOICE_PAT.search(text)
    if not m:
        return _tts.DEFAULT_VOICE
    v = m.group(1).strip()
    return v if v in _tts.VALID_VOICES else _tts.DEFAULT_VOICE


def _write_narrator_voice(voice: str) -> bool:
    """Persist tts_voice to the active campaign's state.md → ## Session Flags."""
    if _tts is None or voice not in _tts.VALID_VOICES:
        return False
    name = _active_campaign_name()
    if not name:
        return False
    try:
        state = _find_campaign(name) / "state.md"
        # utf8io transcodes legacy-GBK state.md losslessly (one-time migration);
        # raises ValueError on anything undecodable, so we never write U+FFFD
        # back over the file from the display UI.
        text = _read_text(state) if state.exists() else ""
    except (OSError, ValueError):
        return False

    new_line = f"tts_voice: {voice}"
    if _VOICE_PAT.search(text):
        text = _VOICE_PAT.sub(new_line, text, count=1)
    else:
        # Append under ## Session Flags. If the section is missing, append at EOF.
        if "## Session Flags" in text:
            # Insert right after the header line. Keep the existing template
            # comment if present, but place the flag immediately under it.
            text = re.sub(
                r"(## Session Flags\n(?:\*\(.*?\)\*\n)?)",
                r"\1" + new_line + "\n",
                text,
                count=1,
            )
        else:
            sep = "" if text.endswith("\n") else "\n"
            text = f"{text}{sep}\n## Session Flags\n{new_line}\n"

    try:
        state.write_text(text, encoding="utf-8")
        return True
    except OSError:
        return False


@app.route("/tts", methods=["POST"])
def tts_synthesize():
    """Synthesize a narrator/NPC block to L16 PCM.

    Body: {"text": str, "voice": str (optional)}
    Response: raw L16 PCM bytes, Content-Type: audio/L16;codec=pcm;rate=24000
    Failures: 503 (no key / module unavailable), 400 (bad input), 502 (upstream),
    429 (Gemini's quota, or over 60 clips a minute from one address, or 300
    from loopback; its own bucket). X-TTS-Reason says which, for the page to
    tell the player: "no key", "upstream", "quota" (with Retry-After when
    Gemini says when) or "rate". Gemini failures are logged as `[tts] FAIL`.
    """
    if _tts is None:
        return "TTS module unavailable", 503
    if not _token_ok():
        return "Forbidden", 403
    ip = request.remote_addr or "?"
    limit = _TTS_RATE_MAX_LOCAL if ip in _LOCAL_IPS else _TTS_RATE_MAX
    if not _rate_ok(ip, _tts_rate_buckets, limit):
        return Response("Rate limited", status=429, headers={"X-TTS-Reason": "rate"})
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    voice = (data.get("voice") or _tts.DEFAULT_VOICE).strip()
    if not text:
        return "empty text", 400
    if len(text) > _tts.MAX_TEXT_CHARS:
        text = text[: _tts.MAX_TEXT_CHARS]
    if voice not in _tts.VALID_VOICES:
        voice = _tts.DEFAULT_VOICE
    if _tts.key_source() == "unset":
        return Response("TTS not configured (see docs/SKILL-tts.md)", status=503,
                        headers={"X-TTS-Reason": "no key"})
    try:
        pcm = _tts.synthesize_strict(text, voice)
    except _tts.TtsError as e:
        reason = "quota" if e.kind == "quota" else "upstream"
        # The page tells the player the log says why, so say it here.
        print(f"[tts] FAIL reason={reason} voice={voice} chars={len(text)}: {e}",
              file=sys.stderr, flush=True)
        if reason == "quota":
            hdrs = {"X-TTS-Reason": "quota"}
            if e.retry_after:
                hdrs["Retry-After"] = str(e.retry_after)
            return Response(f"TTS quota: {e}", status=429, headers=hdrs)
        return Response(f"TTS upstream: {e}", status=502,
                        headers={"X-TTS-Reason": "upstream"})
    return Response(
        pcm,
        mimetype="audio/L16;codec=pcm;rate=24000",
        headers={
            "X-Audio-Chars": str(len(text)),
            "X-Audio-Voice": voice,
            "Cache-Control": "no-store",
        },
    )


@app.route("/voice", methods=["POST"])
def tts_voice():
    """Persist narrator voice selection for the active campaign.

    Body: {"voice": str}
    Response: {"voice": str, "persisted": bool}
    """
    if _tts is None:
        return jsonify({"voice": "", "persisted": False}), 503
    if not _token_ok():
        return "Forbidden", 403
    data = request.get_json(silent=True) or {}
    voice = (data.get("voice") or "").strip()
    if voice not in _tts.VALID_VOICES:
        return jsonify({"error": "invalid voice"}), 400
    ok = _write_narrator_voice(voice)
    return jsonify({"voice": voice, "persisted": ok}), 200


@app.route("/audio/sfx/<name>")
def audio_sfx(name):
    """Serve a synthesized SFX WAV for the given effect name."""
    if not _audio:
        return "Audio not available", 503
    wav = _audio.get_sfx_wav(name)
    if wav is None:
        return "Not found", 404
    return Response(wav, mimetype="audio/wav",
                    headers={"Cache-Control": "public, max-age=3600"})


@app.route("/clear", methods=["POST"])
def clear():
    """Wipe text log AND stats, broadcast clear to all connected browsers.

    Called on /dnd new (fresh campaign). Ensures sidebar shows no stale characters.
    """
    if not _token_ok():
        return "Forbidden", 403
    global _scene_buffer, _current_stats
    with _text_log_lock:
        _text_log.clear()
    with _stats_lock:
        _current_stats = {}
    _scene_buffer = []
    for path in (LOG_FILE, STATS_FILE):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
    _broadcast({"clear": True})
    return "", 204


@app.route("/help-request", methods=["POST"])
def help_request():
    """Spawn dm_help.py to generate and send an on-demand DM hint.

    Protected by an O_EXCL lock file — concurrent requests return 409
    so multiple players clicking the button never duplicates execution.
    Lock is released by dm_help.py in its finally block.
    """
    if not _token_ok():
        return "Forbidden", 403

    # Atomic lock: O_EXCL fails if file already exists — no race condition
    try:
        fd = os.open(HELP_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        return "Already running", 409

    # Read active campaign name
    try:
        campaign = open(CAMP_FILE, encoding="utf-8").read().strip()
    except FileNotFoundError:
        os.unlink(HELP_LOCK)
        return "No active campaign", 400

    if not campaign:
        os.unlink(HELP_LOCK)
        return "No active campaign", 400

    dm_help_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dm_help.py")
    subprocess.Popen(
        [sys.executable, dm_help_py, "--campaign", campaign],
        close_fds=True,
        start_new_session=True,
    )
    return "", 202


@app.route("/player-input", methods=["POST"])
def player_input():
    """Queue a player action submitted from the display companion.

    Body: {"character": "Mira", "text": "I draw my rapier", "hold": false}
    Broadcasts pending_input event to all connected browsers.
    """
    if not _token_ok():
        return "Forbidden", 403

    import time
    data = request.get_json(force=True, silent=True) or {}
    character = str(data.get("character", "Party"))[:50]
    text = str(data.get("text", ""))[:500]
    hold = bool(data.get("hold", False))

    # Strip shell metacharacters — input is player dialogue/action, not commands
    text = re.sub(r"[`\\$]", "", text).strip()
    if not text:
        return "empty", 400

    entry = {
        "character": character,
        "text": text,
        "hold": hold,
        "timestamp": time.time(),
    }

    with _input_lock:
        _input_queue.append(entry)
        current = list(_input_queue)

    _persist_input_queue()
    _broadcast({"pending_input": current})
    return "", 204


@app.route("/player-input/dice", methods=["POST"])
def player_dice():
    """Server-side dice roll submitted from a player's phone.

    Body: {"character": "Piper", "spec": "1d20", "modifier": 5,
           "advantage": "normal" | "advantage" | "disadvantage",
           "label": "Stealth check"  (optional),
           "hold": true  (optional: the phone sends its "id" with the next move)}

    Rolls server-side (secrets.randbelow → uniform, non-spoofable), broadcasts
    a dice-typed entry on the feed, and returns the result so the phone can
    finish its slot-machine animation on the real value. A roll that answers
    no pending /dice-request also goes to the DM's queue at once as
    `[<Character>] (roll): <text>`.
    """
    if not _token_ok():
        return "Forbidden", 403

    data = request.get_json(force=True, silent=True) or {}
    character = re.sub(r"[`\\$]", "", str(data.get("character", "Player"))[:50]).strip() or "Player"
    spec      = str(data.get("spec", "1d20")).strip().lower()
    modifier  = int(data.get("modifier", 0) or 0)
    adv       = str(data.get("advantage", "normal")).strip().lower()
    # The roll text can go into the DM's input (the queue, or a --dice-request
    # --wait), so the label is cleaned exactly like a typed action's text.
    label     = _sanitize_input(str(data.get("label", ""))[:60])
    req_id    = str(data.get("request_id", "")).strip()[:24]
    # "Send with my next message": the phone keeps the roll and sends it with
    # the player's next move (/player-input/stage "rolls"), so it isn't queued.
    # A roll answering a dice request is never held: the DM is waiting for it.
    hold      = data.get("hold") is True and not req_id
    # The phone's name field is free text: use the party's spelling, matched in
    # any case as a request roll is, so the roll reads and queues under it.
    with _stats_lock:
        known = {p["name"] for p in _current_stats.get("players", [])}
    character = next((k for k in known if k.lower() == character.lower()), character)

    m = re.fullmatch(r"(\d{1,2})d(\d{1,3})", spec)
    if not m:
        return jsonify({"error": "bad spec"}), 400
    n_dice, n_sides = int(m.group(1)), int(m.group(2))
    if not (1 <= n_dice <= 20 and 2 <= n_sides <= 100):
        return jsonify({"error": "out of range"}), 400
    modifier = max(-100, min(100, modifier))

    def _roll_once() -> list[int]:
        return [secrets.randbelow(n_sides) + 1 for _ in range(n_dice)]

    if adv in ("advantage", "disadvantage") and spec == "1d20":
        r1, r2 = _roll_once(), _roll_once()
        chosen = max(r1[0], r2[0]) if adv == "advantage" else min(r1[0], r2[0])
        rolls  = [chosen]
        kept   = [chosen]
        both   = [r1[0], r2[0]]
    else:
        rolls = _roll_once()
        kept  = rolls
        both  = None

    subtotal = sum(kept)
    total    = subtotal + modifier
    mod_str  = (f"+{modifier}" if modifier > 0 else (str(modifier) if modifier < 0 else ""))
    breakdown = f"[{', '.join(str(r) for r in (both or rolls))}]"
    if both is not None:
        breakdown += f" → keep {kept[0]} ({adv})"
    if modifier:
        breakdown += f" {mod_str}"
    suffix = f" — {label}" if label else ""
    text   = f"{character} rolls {spec}{mod_str}: {breakdown} = {total}{suffix}"

    result = {
        "character": character,
        "spec": spec,
        "modifier": modifier,
        "advantage": adv,
        "rolls": rolls,
        "kept": kept,
        "both": both,
        "subtotal": subtotal,
        "total": total,
        "text": text,
    }

    payload   = {"text": text, "dice": True}
    # Who rolled it: a phone's roll, unlike a DM's dice line. A held roll
    # waits in the log for the move the phone sends its id with.
    log_entry = {"text": text, "dice": True, "character": character}
    if hold:
        log_entry["held"] = True

    camp = _append_log(log_entry, payload)   # stamped with its campaign there
    _persist_log()
    _persist_tail()

    # Correlate against any pending DM request. Case-insensitive match on the
    # character name — drop them from the request's expected-rollers set and
    # keep the roll for the DM's GET /dice-request/<id>.
    pending_changed = False
    if req_id:
        with _dice_pending_lock:
            entry = _dice_pending.get(req_id)
            if entry is not None:
                ci = character.lower()
                matched = next((c for c in entry["chars"] if c.lower() == ci), None)
                if matched is not None:
                    entry["chars"].discard(matched)
                    entry["results"].append(result)
                    pending_changed = True
                    if not entry["chars"]:
                        _dice_pending.pop(req_id, None)
                        _dice_done[req_id] = entry["results"]
                        while len(_dice_done) > _DICE_DONE_KEEP:
                            _dice_done.pop(next(iter(_dice_done)))
    if pending_changed:
        _broadcast({"dice_pending": _dice_pending_snapshot()})

    # A roll that answered a pending request already reaches the DM through
    # the request's wait; any other roll goes to the DM's queue at once, where
    # it wakes the autorun wait like a move. ("any" requests aren't tracked,
    # so their rolls come this way.)
    # It goes into the DM's input, so it passes the checks a typed action
    # passes (the name too, or the wrapper drops the queue), and it is one
    # party member's, never "Everybody": with no party pushed yet, nothing is
    # queued. A device queues at most _ROLL_RATE_MAX rolls a minute. The roll
    # is already on the feed, so a failed queue write must not turn it into an
    # error on the phone.
    member = bool(known) and _char_ok(character, known) and character != "Everybody"
    # The game log has only the rolls that reach the DM: one answering a
    # request, and one queued here. A held roll is logged when it goes with
    # its move (_check_auto_trigger), so one the phone drops never is.
    reaches_dm = pending_changed
    if (not pending_changed and not hold and member
            and _device_ok(request.headers.get("X-DND-Device", ""), request.remote_addr) == "approved"
            and _rate_ok(request.remote_addr or "?", _roll_rate_buckets, _ROLL_RATE_MAX)):
        try:
            _queue_append(f"[{character}] (roll): {text}")
            reaches_dm = True
        except OSError as e:
            print(f"[dice] could not queue the roll for the DM: {e}", file=sys.stderr)
    if reaches_dm:
        _game_log(f"{character} (roll)", text, camp)

    # The roll's log id: the phone sends it back to have a held roll go with
    # the player's next move.
    return jsonify(dict(result, request_id=req_id or None, id=log_entry["id"])), 200


@app.route("/dice-request", methods=["POST"])
def dice_request():
    """DM-initiated dice request — broadcast to player phones (no persistence).

    Body: {"character": "Piper" | "any",
           "spec": "1d20", "modifier": 5,
           "advantage": "normal" | "advantage" | "disadvantage",
           "label": "Stealth check"  (optional),
           "dc": 15  (optional, informational)}

    Phones bound to ?character=<name> match case-insensitively. "any" / ""
    targets every phone. No state stored — late-joining phones will not see
    requests issued before they connected.
    """
    if not _token_ok():
        return "Forbidden", 403

    import time
    data = request.get_json(force=True, silent=True) or {}
    raw_char  = data.get("characters") if "characters" in data else data.get("character", "any")
    if isinstance(raw_char, list):
        chars = [str(c).strip() for c in raw_char if str(c).strip()]
    else:
        chars = [c.strip() for c in re.sub(r"[`\\$]", "", str(raw_char))[:200].split(",") if c.strip()]
    if not chars:
        chars = ["any"]

    spec      = str(data.get("spec", "1d20")).strip().lower()
    modifier  = int(data.get("modifier", 0) or 0)
    adv       = str(data.get("advantage", "normal")).strip().lower()
    label     = re.sub(r"[`\\$]", "", str(data.get("label", ""))[:60]).strip()
    dc        = data.get("dc")

    if not re.fullmatch(r"\d{1,2}d\d{1,3}", spec):
        return jsonify({"error": "bad spec"}), 400
    if adv not in ("normal", "advantage", "disadvantage"):
        adv = "normal"
    modifier = max(-100, min(100, modifier))
    dc_val   = int(dc) if isinstance(dc, (int, float)) else None

    request_id = secrets.token_hex(6)

    # Only register pending entries for explicit named targets. "any" is fire-and-forget.
    trackable = [c for c in chars if c.lower() != "any"]
    if trackable:
        with _dice_pending_lock:
            _dice_pending[request_id] = {
                "chars": set(trackable),
                "meta": {"spec": spec, "modifier": modifier, "advantage": adv, "label": label, "dc": dc_val},
                "started_at": time.time(),
                "results": [],
            }
        _broadcast({"dice_pending": _dice_pending_snapshot()})

    # Targets with no live phone bound → the main display should roll on-screen.
    onscreen_targets = [c for c in chars if c.lower() != "any" and not _phone_present(c)]
    payload = {
        "dice_request": {
            "request_id": request_id,
            "characters": chars,
            "character": chars[0] if len(chars) == 1 else "any",   # legacy single-target field
            "onscreen_targets": onscreen_targets,
            "spec": spec,
            "modifier": modifier,
            "advantage": adv,
            "label": label,
            "dc": dc_val,
        }
    }
    _broadcast(payload)
    return jsonify({
        "request_id": request_id,
        "pending": sorted(trackable),
        "complete": not trackable,
    }), 200


@app.route("/dice-request/<request_id>", methods=["GET"])
def dice_request_status(request_id):
    """Poll a dice request's completion state and the rolls made for it.

    Returns 200 with {complete, pending, results, label, started_at}. `results`
    holds one entry per roll received so far, shaped like the
    /player-input/dice response. A request that never existed (or was
    cancelled) reports complete=True with empty pending and results lists.
    """
    if not _token_ok():
        return "Forbidden", 403
    with _dice_pending_lock:
        entry = _dice_pending.get(request_id)
        if entry is None or not entry["chars"]:
            return jsonify({"complete": True, "pending": [],
                            "results": _dice_done.get(request_id, [])}), 200
        return jsonify({
            "complete": False,
            "pending": sorted(entry["chars"]),
            "results": entry["results"],
            "label": entry["meta"].get("label", ""),
            "started_at": entry["started_at"],
        }), 200


@app.route("/dice-request/<request_id>", methods=["DELETE"])
def dice_request_cancel(request_id):
    """Cancel a pending dice request (DM gave up waiting / moved on).

    Returns 200 with {results}: the rolls the request got before the cancel,
    so a roll that landed after the waiter's last poll is not lost.
    """
    if not _token_ok():
        return "Forbidden", 403
    with _dice_pending_lock:
        entry = _dice_pending.pop(request_id, None)
        results = list(entry["results"] if entry else _dice_done.get(request_id, []))
    _broadcast({"dice_pending": _dice_pending_snapshot(), "dice_request_cancelled": request_id})
    return jsonify({"results": results}), 200


def _active_campaign() -> str:
    """The active campaign's name from CAMP_FILE, or "" when there is none.

    Sanitised with the same allowlist + length cap as a character name.
    CAMP_FILE is writable by anyone inside the LAN+token trust boundary (via
    push_stats.py --set-campaign), so a malicious value here could pivot to
    arbitrary `<name>.md` reads via os.path.join.
    """
    try:
        camp = open(CAMP_FILE, encoding="utf-8").read().strip()
    except Exception:
        camp = ""
    return re.sub(r"[^A-Za-z0-9_-]", "", camp)[:50]


@app.route("/character/<character>", methods=["GET"])
def get_character_sheet(character):
    """Return the markdown content of a PC sheet for the active campaign.

    Used by the phone's Character tab. Resolves the active campaign from
    CAMP_FILE, then reads the first file that exists of:
        <DND_CAMPAIGN_ROOT>/campaigns/<campaign>/characters/<name>.md
    where <name> is the character as given ("Ann Lee"), then its hyphen slug
    (ann-lee), then the slug npc_rename.py gives a PC file (ann_lee).

    Falls back to the global roster at ~/.claude/dnd/characters/<name>.md,
    same names, if no campaign-side file exists — useful when the character
    was just imported but not yet replicated.

    Returns text/markdown so the phone can render in JS without server-side
    dependencies (no `markdown` lib required).
    """
    if not _token_ok():
        return "Forbidden", 403

    names = _file_stems(character)
    if not names:
        return "Bad character name", 400
    safe = names[0]
    camp = _active_campaign()

    root = os.environ.get("DND_CAMPAIGN_ROOT", os.path.expanduser("~/.claude/dnd"))
    candidates = []
    if camp:
        candidates += [os.path.join(root, "campaigns", camp, "characters", f"{n}.md") for n in names]
    candidates += [os.path.expanduser(f"~/.claude/dnd/characters/{n}.md") for n in names]

    for path in candidates:
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    body = f.read()
            except Exception as e:
                return f"Read error: {e}", 500
            return Response(body, mimetype="text/markdown; charset=utf-8")

    return f"No sheet found for '{safe}' in campaign '{camp}'", 404


# ─── Player journal ───────────────────────────────────────────────────────────
# <campaign>/journal/ holds the files players read on their phones. Visibility
# is a folder rule: the DM keeps hidden prep anywhere else, so only fixed file
# names inside journal/ are ever served, and a visible file can still hide a
# part of itself inside Obsidian comments (%% … %%).

# Every %% starts or ends a hidden part, code or not. The stripper parses no
# markdown, so it can't misjudge what is code: it may hide more than
# Obsidian's reading view, never less.
_HIDDEN_RE = re.compile(r"%%.*?(?:%%|\Z)", re.S)


def _strip_hidden(text: str) -> str:
    """Remove Obsidian comments (%% … %%), inline or across lines.

    An unclosed %% hides everything to the end of the file: a forgotten
    closing marker must hide too much, never show what was meant to be hidden.
    """
    return _HIDDEN_RE.sub("", text)


def _journal_file_ok(name: str) -> bool:
    """A bare markdown file name: a stem of letters, marks and digits in any
    script, spaces, "_" and "-", so no path separator and no dot in it."""
    stem, _, ext = name.rpartition(".")
    return (ext == "md" and bool(stem) and (unicodedata.category(stem[0])[0] in "LN" or stem[0] == "_")
            and all(unicodedata.category(c)[0] in "LMN" or c in " _-" for c in stem))

# Where the OS can, journal/ is opened once without following a link, and
# each file is opened inside that open folder, so swapping journal/ for a
# link mid-request changes nothing. Elsewhere (Windows) both are resolved
# with realpath, which also sees through a junction.
_JOURNAL_DIR_FD = (hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW")
                   and os.open in os.supports_dir_fd)


# A Windows link or junction is a "name surrogate" reparse point. Other
# reparse points, such as cloud files (OneDrive), are ordinary files here.
_LINK_REPARSE_TAGS = (getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
                      getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003))


def _is_link_stat(st) -> bool:
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) in _LINK_REPARSE_TAGS


def _read_journal_file(camp_dir: str, names: list):
    """Bytes of the first of `names` that is a regular file directly inside
    <camp_dir>/journal/, reached through no link; None if there is none.

    A missing file, a link or anything but a regular file (a FIFO is skipped
    without blocking) counts as absent and the next name is tried. A file
    that is there but can't be read raises OSError: the caller reports it
    rather than serve another file. A hard link is served like any file:
    making one is a deliberate act by the DM, unlike a stray link.
    """
    absent = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)
    journal = os.path.join(camp_dir, "journal")
    if _JOURNAL_DIR_FD:
        try:
            folder = os.open(journal, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except (OSError, ValueError):
            return None
        try:
            for name in names:
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
                except ValueError:
                    continue
                except OSError as e:
                    if e.errno in absent:
                        continue
                    raise
                try:
                    f = os.fdopen(fd, "rb")
                except BaseException:
                    os.close(fd)
                    raise
                with f:
                    if stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                        return f.read()
            return None
        finally:
            os.close(folder)
    # Without dir_fd: refuse a link or junction for journal/ or the file,
    # check by realpath that the file sits directly in the campaign's own
    # journal/, and make sure the file opened is the file checked (samestat
    # compares st_dev and st_ino as Python ints, so 128-bit file IDs too).
    try:
        if _is_link_stat(os.lstat(journal)):
            return None
    except (OSError, ValueError):
        return None
    real = os.path.normcase(os.path.realpath(journal))
    if real != os.path.normcase(os.path.join(os.path.realpath(camp_dir), "journal")):
        return None
    for name in names:
        path = os.path.join(journal, name)
        try:
            checked = os.lstat(path)
        except ValueError:
            continue
        except OSError as e:
            if e.errno in absent:
                continue
            raise
        if (_is_link_stat(checked) or not stat.S_ISREG(checked.st_mode)
                or os.path.normcase(os.path.dirname(os.path.realpath(path))) != real):
            continue
        with open(path, "rb") as f:
            if os.path.samestat(os.fstat(f.fileno()), checked):
                return f.read()
    return None


# A byte order mark says how the file is encoded, and is not served. UTF-32
# LE comes before UTF-16 LE: its mark starts with the same two bytes.
_JOURNAL_BOMS = ((codecs.BOM_UTF8, "utf-8-sig"),
                 (codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
                 (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"))


def _decode_journal(raw: bytes):
    """The text of a journal file: decoded by its byte order mark if it has
    one (Notepad's "Unicode" is UTF-16), else as UTF-8.

    None for a file without a mark that holds a NUL byte, most likely UTF-16
    or UTF-32 saved without one. Read as UTF-8 its "%%" would be "%\\0%\\0",
    so nothing in it would be hidden: it is refused, never guessed at.
    """
    for bom, encoding in _JOURNAL_BOMS:
        if raw.startswith(bom):
            return raw.decode(encoding, errors="replace")
    if b"\0" in raw:
        return None
    return raw.decode("utf-8", errors="replace")


def _serve_journal_file(names: list, missing: str):
    """Serve one fixed file from the active campaign's journal/ folder.

    Every journal route serves through this function, and nothing else in the
    campaign folder (state.md, npcs.md, world.md, dm/ — the DM's hidden prep)
    is reachable from it. `names` are bare file names the route builds, tried
    in order; the first regular file found is returned as text/markdown with
    its hidden parts (%% … %%) stripped, so they never leave the machine.
    Its line endings reach the phone as "\\n", whichever it was saved with.

    - A name with a path separator or a leading dot is refused.
    - No link is followed, neither journal/ nor the file: a link would
      publish a file kept outside the folder.

    Returns (`missing`, 404) when none of the names exists, and a 500 when
    one exists but can't be read or decoded reliably.
    """
    camp = _active_campaign()
    if not camp:
        return "No active campaign", 404
    try:
        raw = _read_journal_file(str(_campaign_dir(camp)),
                                 [n for n in names if _journal_file_ok(n)])
    except OSError:
        return "Read error", 500
    if raw is None:
        return missing, 404
    text = _decode_journal(raw)
    if text is None:
        return "Unsupported encoding", 500
    # Line endings first ("\r\n" from Notepad, a lone "\r" from an old Mac
    # editor), so the hidden parts are cut from the same text either way.
    text = re.sub(r"\r\n?", "\n", text)
    body = _strip_hidden(text)
    resp = Response(body, mimetype="text/markdown")   # Flask adds charset=utf-8
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


_LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]"}


def _journal_access_ok() -> bool:
    """The token check for a journal route, plus, in localhost mode (no
    token), a check that the request is addressed to this machine. A page on
    another site can point its own name at 127.0.0.1 (DNS rebinding); the
    browser then treats the display as that site, but the Host header still
    carries the other site's name."""
    if not _token_ok():
        return False
    if _lan_token is not None:
        return True
    host = request.host.lower()
    host = host[:host.index("]") + 1] if host.startswith("[") and "]" in host else host.split(":")[0]
    return host in _LOCAL_HOSTS


@app.route("/journal/notes/<character>", methods=["GET"])
def get_journal_notes(character):
    """Return a character's notes, journal/<name>-notes.md, as text/markdown.

    Used by the Journal tab of a phone opened as that character. <name> is
    found the way the Sheet tab finds a sheet: the name as given, then its
    slugs (Ann Lee -> ann-lee-notes.md). Devices aren't bound to characters,
    so any client with the token can read any character's notes; the docs
    tell the DM to keep secrets out of them.
    """
    if not _journal_access_ok():
        return "Forbidden", 403
    names = _file_stems(character)
    if not names:
        return "Bad character name", 400
    return _serve_journal_file([f"{n}-notes.md" for n in names], "No notes yet")


@app.route("/journal/events", methods=["GET"])
def get_journal_events():
    """Return journal/events.md, one line per event, newest last."""
    if not _journal_access_ok():
        return "Forbidden", 403
    return _serve_journal_file(["events.md"], "No events yet")


@app.route("/journal/prices", methods=["GET"])
def get_journal_prices():
    """Return journal/prices.md: prices for places visited or heard of."""
    if not _journal_access_ok():
        return "Forbidden", 403
    return _serve_journal_file(["prices.md"], "No prices yet")


# Maps the DM draws for the players, one folder per module or encounter.
# Only images under <campaign>/maps/ are listed or served: hidden maps live
# in dm/, and nothing beside the campaign files is picked up by its name.
_MAP_TYPES = {".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg",
              ".jpeg": "image/jpeg", ".webp": "image/webp"}


def _maps_dir():
    """(maps/, its real path) for the active campaign, or None.

    None when there is no campaign or no maps/ folder, and when maps/ is a
    link (a symlink, or a Windows junction) or resolves anywhere but
    <campaign>/maps.
    """
    camp = _active_campaign()
    if not camp:
        return None
    camp_dir = str(_campaign_dir(camp))
    top = os.path.join(camp_dir, "maps")
    try:
        st = os.lstat(top)
    except (OSError, ValueError):
        return None
    if _is_link_stat(st) or not stat.S_ISDIR(st.st_mode):
        return None
    real_top = os.path.realpath(top)
    if os.path.normcase(real_top) != os.path.normcase(os.path.join(os.path.realpath(camp_dir), "maps")):
        return None
    return top, real_top


# Characters that are no part of a name here: NUL everywhere; on Windows also
# the separators, the colon of a drive or a stream, and the characters no
# Windows name may hold. On Linux and macOS ":" and "\\" are ordinary.
_MAP_NAME_BAD = "\0" + ('\\/:*?"<>|' if os.name == "nt" else "")


def _map_path_ok(rel: str) -> bool:
    """True if `rel` has the shape of a listed map's path: names joined by
    "/", none empty or starting with a dot (so no "." or ".."), none holding
    a character that is no part of a name here (_MAP_NAME_BAD), and an
    image's extension. The listing and the map route both apply it."""
    parts = rel.split("/")
    return (all(p and not p.startswith(".") and not any(c in p for c in _MAP_NAME_BAD) for p in parts)
            and os.path.splitext(parts[-1])[1].lower() in _MAP_TYPES)


def _plain(path: str, real_top: str, want) -> bool:
    """True if `path` is no link (symlink or junction), is of the `want`
    kind (stat.S_ISDIR or stat.S_ISREG), and resolves inside maps/."""
    try:
        st = os.lstat(path)
    except (OSError, ValueError):
        return False
    if _is_link_stat(st) or not want(st.st_mode):
        return False
    real, top = os.path.normcase(os.path.realpath(path)), os.path.normcase(real_top)
    try:
        return os.path.commonpath([real, top]) == top
    except ValueError:              # another drive on Windows
        return False


def _list_maps() -> dict:
    """Every servable map: {path relative to maps/ (with "/"): absolute path}.

    Only images, never a dotfile or a dot-folder. Links are skipped (files
    and folders, maps/ itself included), and so is anything that resolves
    outside maps/, so no link can publish an image kept elsewhere, such as a
    hidden map in dm/.
    """
    where = _maps_dir()
    if not where:
        return {}
    top, real_top = where
    found = {}
    for folder, dirs, files in os.walk(top):
        dirs[:] = [d for d in dirs
                   if not d.startswith(".") and _plain(os.path.join(folder, d), real_top, stat.S_ISDIR)]
        for name in files:
            path = os.path.join(folder, name)
            rel = os.path.relpath(path, top).replace(os.sep, "/")
            if _map_path_ok(rel) and _plain(path, real_top, stat.S_ISREG):
                found[rel] = path
    return found


# What "no such map" looks like when opening one: nothing there, a name no
# disk could hold, or no regular file. A name no disk could hold is
# ENAMETOOLONG on Linux and macOS (EINVAL on a disk that refuses a
# character), and ERROR_INVALID_NAME on Windows (see _map_absent); a path
# too long as a whole is ENOENT there. O_NOFOLLOW on a link fails with ELOOP
# on Linux and macOS, EMLINK on FreeBSD and EFTYPE on NetBSD; opening a
# socket fails with ENXIO, or EOPNOTSUPP on FreeBSD.
_MAP_ABSENT = tuple(getattr(errno, n) for n in ("ENOENT", "ENOTDIR", "ENAMETOOLONG", "ELOOP",
                                                 "EMLINK", "EFTYPE", "ENXIO", "EOPNOTSUPP")
                    if hasattr(errno, n))
_WIN_INVALID_NAME = 123     # ERROR_INVALID_NAME, e.g. a name over 255 characters


def _map_absent(e: Exception) -> bool:
    """True if `e`, raised opening a part of a map's path, means "no such
    map": an errno in _MAP_ABSENT; a ValueError, which Python raises for a
    name it can't hand the OS at all (one with an accent where file names
    are ASCII, as under a C locale); or EINVAL for a name the disk refuses.

    CPython gives every Windows error code its table lacks errno EINVAL, a
    dropped network share among them, so on Windows EINVAL counts only with
    the code ERROR_INVALID_NAME; any other is an error, not a missing map.
    """
    if isinstance(e, ValueError):
        return True
    if e.errno == errno.EINVAL:
        winerror = getattr(e, "winerror", None)
        if winerror is not None or os.name == "nt":
            return winerror == _WIN_INVALID_NAME
        return True
    return e.errno in _MAP_ABSENT


def _read_map(top: str, real_top: str, rel: str):
    """The bytes of the map at `rel` (a path _map_path_ok accepts); None if
    there is none: a regular file reached through no link.

    Only `rel` is read, never the whole tree. Where the OS can, the reader
    opens maps/ without following a link and walks down one folder at a
    time inside the folder it holds open (O_DIRECTORY |
    O_NOFOLLOW), so a folder swapped for a link is refused, then opens the
    file O_NOFOLLOW | O_NONBLOCK (a named pipe can't hold up the request)
    and checks with fstat that it is a regular file. Elsewhere (Windows)
    every part of the path is checked for a link or junction, the file must
    resolve inside maps/, and the file opened must be the file checked.
    Only what _map_absent accepts reads as "no map" (nothing there, a
    name no disk could hold, a link, no regular file); any other error
    raises OSError, so the route reports it rather than serve anything else.
    """
    parts = rel.split("/")
    if _JOURNAL_DIR_FD:
        try:
            folder = os.open(top, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except (OSError, ValueError) as e:
            if _map_absent(e):
                return None
            raise
        try:
            for part in parts[:-1]:
                try:
                    inner = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
                except (OSError, ValueError) as e:
                    if _map_absent(e):
                        return None
                    raise
                os.close(folder)
                folder = inner
            try:
                fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            except (OSError, ValueError) as e:
                if _map_absent(e):
                    return None
                raise
            # A folder opens too (maps/<name>.svg/ is a folder, not a map),
            # so the kind is checked before Python wraps it, which would
            # raise IsADirectoryError for one.
            try:
                f = os.fdopen(fd, "rb") if stat.S_ISREG(os.fstat(fd).st_mode) else None
            except BaseException:
                os.close(fd)
                raise
            if f is None:
                os.close(fd)
                return None
            with f:
                return f.read()
        finally:
            os.close(folder)
    path = top
    for part in parts:
        path = os.path.join(path, part)
        try:
            checked = os.lstat(path)
        except (OSError, ValueError) as e:
            if _map_absent(e):
                return None
            raise
        if _is_link_stat(checked):
            return None
    if not stat.S_ISREG(checked.st_mode) or not _plain(path, real_top, stat.S_ISREG):
        return None
    with open(path, "rb") as f:
        return f.read() if os.path.samestat(os.fstat(f.fileno()), checked) else None


@app.route("/journal/maps", methods=["GET"])
def get_journal_maps():
    """List the maps as JSON: [{"path", "name", "mtime"}], sorted by path.

    `path` is relative to maps/, so its folders are the tree the journal's
    Maps view shows; `mtime` tells a client that an image changed.
    """
    if not _journal_access_ok():
        return "Forbidden", 403
    items = []
    for rel, path in _list_maps().items():
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            continue
        name = os.path.splitext(rel.rsplit("/", 1)[-1])[0]
        items.append({"path": rel, "name": name, "mtime": mtime})
    items.sort(key=lambda m: m["path"].lower())
    resp = jsonify(items)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/journal/map/<path:rel>", methods=["GET"])
def get_journal_map(rel):
    """Serve one map image: only a path /journal/maps could list.

    The path must have a listed map's shape (_map_path_ok), and the reader
    walks it down from maps/, refusing links and anything but a regular
    file, so nothing outside maps/ is reached and no folder is listed per
    image. The campaign is resolved once, so the folder checked is the
    folder read. An SVG opened on its own is a document that could run
    script, so the policy forbids everything but its own inline styles and
    data: images, and sandboxes it in an opaque origin. Only the display's
    own pages may load a map: without a token the Host check passes for any
    page the DM has open, and another site's <img> could tell from its load
    or error which map names exist.
    """
    if not _journal_access_ok():
        return "Forbidden", 403
    where = _maps_dir() if _map_path_ok(rel) else None
    try:
        data = _read_map(*where, rel) if where else None
    except OSError:
        return "Read error", 500
    if data is None:
        return "No such map", 404
    resp = Response(data, mimetype=_MAP_TYPES[os.path.splitext(rel)[1].lower()])
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox")
    resp.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    return resp


@app.route("/device/approve", methods=["POST"])
def device_approve():
    """DM approves a pending device. Body: {"id": "<device_id>"}"""
    if not _token_ok():
        return "Forbidden", 403
    device_id = str((request.get_json(force=True, silent=True) or {}).get("id", ""))
    with _devices_lock:
        _pending_devices.pop(device_id, None)
        _approved_devices.add(device_id)
    _persist_approved_devices()
    _persist_pending_devices()
    _broadcast({"device_approved": device_id})
    return "", 204


@app.route("/device/deny", methods=["POST"])
def device_deny():
    """DM denies a pending device. Body: {"id": "<device_id>"}"""
    if not _token_ok():
        return "Forbidden", 403
    device_id = str((request.get_json(force=True, silent=True) or {}).get("id", ""))
    with _devices_lock:
        _pending_devices.pop(device_id, None)
        _denied_devices.add(device_id)
    _persist_pending_devices()
    _broadcast({"device_denied": device_id})
    return "", 204


_MOVE_ROLLS_MAX = 5     # the phone keeps its newest five


def _held_rolls(character: str, ids: list, deliver: bool = False) -> list:
    """The rolls among `ids` (log ids) that the display made for `character`
    (in any case; for "Everybody", any party member's) on a phone that holds
    them, and the DM hasn't had yet, as {"id", "text"} in the order given.
    `deliver` marks them delivered: a resent id finds nothing.

    The text is the display's own, from its log, never the phone's, so a
    number a phone makes up can't reach the DM labelled as a roll.
    """
    # The dice pad rolls under the player's name, matched to the party's
    # spelling once the party is known; the Move box starts on "Everybody".
    if character == "Everybody":
        with _stats_lock:
            names = {str(p.get("name", "")).lower() for p in _current_stats.get("players", [])}
    else:
        names = {character.lower()}

    found = []
    with _text_log_lock:
        held = {e["id"]: e for e in _text_log if isinstance(e, dict) and e.get("held")
                and str(e.get("character", "")).lower() in names}
        for i in ids:
            entry = held.pop(i, None)
            if entry is not None:
                if deliver:
                    # Set, not deleted: a replay or a log write may be
                    # serialising this dict outside the lock, and a dict
                    # that changes size under json.dumps raises.
                    entry["held"] = False
                found.append({"id": entry["id"], "text": entry["text"]})
    if deliver and found:
        _persist_log()   # so a restarted display still knows
    return found


def _roll_texts(character: str, ids: list) -> list:
    """The display's text of the rolls a phone held and sent with a move."""
    return [r["text"] for r in _held_rolls(character, ids, deliver=True)]


@app.route("/player-input/stage", methods=["POST"])
def stage_input():
    """Stage a player action for review. Broadcasts staged_inputs to all displays.

    Body: {"character": "Mira", "text": "draws her rapier",
           "rolls": [1765400000123]  (optional)}
    "rolls" are the log ids of rolls the phone held for this move ("Send with
    my next message"); they reach the queue with it, just before the action,
    as lines the display writes from its log.
    Returns 204, or 200 with {"rolls": [{"id", "text"}, ...]}: rolls held
    under another name, which the phone holds again.
    """
    if not _token_ok():
        return "Forbidden", 403
    if not _rate_ok(request.remote_addr):
        return "Too Many Requests", 429

    device_id = request.headers.get("X-DND-Device", "")
    status    = _device_ok(device_id, request.remote_addr)
    if status == "denied":
        return "Forbidden", 403
    if status == "pending":
        return jsonify({"status": "pending"}), 202

    data      = request.get_json(force=True, silent=True) or {}
    character = str(data.get("character", ""))[:50].strip()
    text      = _sanitize_input(str(data.get("text", "")))

    if not character or not text:
        return "Bad Request", 400

    with _stats_lock:
        known = {p["name"] for p in _current_stats.get("players", [])}
    if not _char_ok(character, known):
        return "Forbidden", 403

    # In solo mode (1 expected player), skip the manual Ready step and auto-trigger.
    solo = (_expected_count == 1)

    sent  = data.get("rolls") if isinstance(data.get("rolls"), list) else []
    sent  = [i for i in sent if type(i) is int]
    rolls = [r["id"] for r in _held_rolls(character, sent)]
    # A roll held under another name goes back to the phone, for that name's
    # move; one that can't go any more (delivered, gone from the log) doesn't.
    back  = _held_rolls("Everybody", [i for i in sent if i not in rolls])

    with _staged_lock:
        # The phone let go of the rolls it sent with a move this one replaces:
        # they stay with the character's move.
        # A resent move (a retry after a lost answer) doesn't repeat them.
        kept = _staged.get(character, {}).get("rolls", [])
        _staged[character] = {
            "text":      text,
            "ready":     solo,
            "timestamp": _time.time(),
            "rolls":     (kept + [t for t in rolls if t not in kept])[-_MOVE_ROLLS_MAX:],
            "device":    device_id,   # where a withdrawn move's rolls go back to
        }
        snap = _staged_snapshot()

    _broadcast({"staged_inputs": snap})

    if solo:
        _check_auto_trigger()

    if back:
        return jsonify({"rolls": back}), 200
    return "", 204


@app.route("/player-input/ready", methods=["POST"])
def ready_input():
    """Toggle the ready flag for a staged character.

    Body: {"character": "Mira", "ready": true}
    Triggers auto-fire when all expected players are ready.
    """
    if not _token_ok():
        return "Forbidden", 403
    if not _rate_ok(request.remote_addr):
        return "Too Many Requests", 429

    device_id = request.headers.get("X-DND-Device", "")
    status    = _device_ok(device_id, request.remote_addr)
    if status == "denied":
        return "Forbidden", 403
    if status == "pending":
        return jsonify({"status": "pending"}), 202

    data      = request.get_json(force=True, silent=True) or {}
    character = str(data.get("character", ""))[:50].strip()
    ready     = bool(data.get("ready", True))

    with _staged_lock:
        if character not in _staged:
            return "Not Found", 404
        _staged[character]["ready"] = ready
        snap = _staged_snapshot()

    _broadcast({"staged_inputs": snap})

    if ready:
        _check_auto_trigger()

    return "", 204


@app.route("/player-input/unstage", methods=["POST"])
def unstage_input():
    """Remove a character's staged action (e.g. player wants to edit it).

    Body: {"character": "Mira"}
    Returns {"rolls": [{"id", "text"}, ...]}: the rolls the phone sent with
    the move, which the phone holds again for the next one.
    """
    if not _token_ok():
        return "Forbidden", 403

    device_id = request.headers.get("X-DND-Device", "")
    if _device_ok(device_id, request.remote_addr) != "approved":
        return "Forbidden", 403

    data      = request.get_json(force=True, silent=True) or {}
    character = str(data.get("character", ""))[:50].strip()

    with _staged_lock:
        removed = _staged.pop(character, None) or {}
        snap = _staged_snapshot()

    _broadcast({"staged_inputs": snap})
    # Its rolls go back to the phone that sent them, held again for its next
    # move; withdrawn from another display, they'd go with someone else's.
    back = removed.get("rolls", []) if removed.get("device") == device_id else []
    return jsonify({"rolls": _held_rolls(character, back)}), 200


@app.route("/player-input/skip", methods=["POST"])
def skip_input():
    """Skip a character's turn — stages a 'skips their turn' entry marked ready.

    Counts toward the auto-trigger threshold and fires auto-trigger if threshold met.
    Body: {"character": "Mira"}
    """
    if not _token_ok():
        return "Forbidden", 403

    device_id = request.headers.get("X-DND-Device", "")
    if _device_ok(device_id, request.remote_addr) != "approved":
        return "Forbidden", 403

    data      = request.get_json(force=True, silent=True) or {}
    character = str(data.get("character", ""))[:50].strip()
    if not character:
        return "Bad Request", 400

    with _stats_lock:
        known = {p["name"] for p in _current_stats.get("players", [])}
    if not _char_ok(character, known):
        return "Forbidden", 403

    with _staged_lock:
        replaced = _staged.get(character, {})
        _staged[character] = {
            "text":      "skips their turn",
            "ready":     True,
            "timestamp": _time.time(),
            "rolls":     replaced.get("rolls", []),   # as a replaced move's
            "device":    replaced.get("device"),
        }
        snap = _staged_snapshot()

    _broadcast({"staged_inputs": snap})
    _check_auto_trigger()
    return "", 204


@app.route("/queue/consumed", methods=["POST"])
def queue_consumed():
    """Called by wrapper.py after it injects .input_queue into the PTY.

    Clears the server-side queue_status and broadcasts to all clients so
    the 'Queued — fires on DM Enter' indicator disappears on every display.
    Token required (called from localhost by the wrapper, but checked for
    consistency).
    """
    if not _token_ok():
        return "Forbidden", 403
    with _queue_status_lock:
        _queue_status.clear()
    _broadcast({"queue_status": [], "dm_processing": True})
    return "", 204


@app.route("/player-input/submit-now", methods=["POST"])
def submit_now():
    """Promote .input_queue → .input_trigger for immediate injection.

    Called by the DM or Claude when they want to process queued player actions
    right now rather than waiting for the DM's next CLI Enter press.
    Token required (DM-only action).
    """
    if not _token_ok():
        return "Forbidden", 403
    # Under the queue's lock, so no roll or move this process appends lands
    # between the read and the unlink, in a file about to be deleted.
    with _queue_file_lock:
        try:
            content = open(QUEUE_FILE, encoding="utf-8").read()
            os.unlink(QUEUE_FILE)
        except FileNotFoundError:
            return "No queue", 204
        except Exception:
            return "Error", 500
        try:
            with open(TRIGGER_FILE, "w", encoding="utf-8") as f:
                f.write(content)
        except Exception:
            return "Error", 500
    return "", 204


@app.route("/player-input/drain", methods=["POST"])
def drain_player_input():
    """Read and clear the player input queue. Called by check_input.py at turn start.

    Returns the drained entries as JSON, then broadcasts pending_input: [] to
    clear the indicator on all connected displays.
    """
    if not _token_ok():
        return "Forbidden", 403

    with _input_lock:
        drained = list(_input_queue)
        _input_queue.clear()

    _persist_input_queue()
    _broadcast({"pending_input": []})
    return jsonify(drained), 200


@app.route("/stream")
def stream():
    q: queue.Queue = queue.Queue(maxsize=256)

    # Replay recent entries so late-connecting / reconnecting browsers catch up.
    # _text_log is the durable session record (maxlen=2000); replay only the
    # last 200 chunks — the browser renders this batch on join, not the whole
    # log, so a late joiner isn't shown sessions 1..N rendered at them.
    # Sent even when empty: the page then knows it has the whole log, and a
    # feed left from before a /clear it slept through is cleared.
    # Registered and snapshotted under the log lock (as _append_log sends):
    # each line reaches this page once, in the replay or live after it.
    with _text_log_lock:
        with _clients_lock:
            _clients.append(q)
            # Register this client's bound character (phones pass ?character=/?char=);
            # the main display passes neither. Drives dice-request phone-vs-screen routing.
            _ch = (request.args.get("character") or request.args.get("char") or "").strip().lower()[:48]
            if _ch:
                _client_chars[q] = _ch
        # The current scene first, so the browser starts with the right
        # background even mid-session; taken after registering, so a scene
        # change from here on arrives live.
        initial_scene = SCENES[_current_scene_name] | {"name": _current_scene_name}
        q.put_nowait({"scene": initial_scene})
        # With the server's clock, which times each line's `ts`.
        q.put_nowait({"replay_batch": list(_text_log)[-200:],
                      "now": int(_time.time() * 1000)})

    # Send current stats so the sidebar is populated immediately on (re)connect.
    with _stats_lock:
        if _current_stats:
            q.put_nowait({"stats": dict(_current_stats)})

    # Send current input queue so the pending indicator is accurate on reconnect.
    with _input_lock:
        if _input_queue:
            q.put_nowait({"pending_input": list(_input_queue)})

    # Send current staged inputs so the panel reflects live state on reconnect.
    with _staged_lock:
        if _staged:
            q.put_nowait({"staged_inputs": _staged_snapshot()})

    # Send current queue status so the 'Queued' indicator survives page reload.
    with _queue_status_lock:
        if _queue_status:
            q.put_nowait({"queue_status": list(_queue_status)})

    # Send current pending dice requests so the "Waiting on…" badge survives reload.
    snap = _dice_pending_snapshot()
    if snap:
        q.put_nowait({"dice_pending": snap})

    # Replay every active dice_request so phones that connected *after* a DM
    # broadcast still pre-fill their pad and store the request_id. Without this,
    # a late-joining or reloaded phone rolls without a request_id, the roll logs
    # but the pending set never drains, and the "Waiting on…" banner gets stuck.
    with _dice_pending_lock:
        active = [(rid, dict(e["meta"]), sorted(e["chars"])) for rid, e in _dice_pending.items() if e["chars"]]
    for rid, meta, chars in active:
        q.put_nowait({"dice_request": {
            "request_id": rid,
            "characters": chars,
            "character": chars[0] if len(chars) == 1 else "any",
            "onscreen_targets": [c for c in chars if c.lower() != "any" and not _phone_present(c)],
            "spec": meta.get("spec", "1d20"),
            "modifier": meta.get("modifier", 0),
            "advantage": meta.get("advantage", "normal"),
            "label": meta.get("label", ""),
            "dc": meta.get("dc"),
        }})

    # Replay autorun cycle so reconnecting clients resume the countdown from correct elapsed position.
    with _autorun_cycle_lock:
        if _autorun_cycle:
            q.put_nowait({"autorun_cycle": dict(_autorun_cycle)})

    # Replay threshold so the ready counter reflects the correct target on reconnect.
    if _autorun_threshold is not None:
        q.put_nowait({"autorun_threshold": _autorun_threshold})

    # Send any pending device approval requests so the DM sees them on reconnect.
    with _devices_lock:
        for dev in list(_pending_devices.values()):
            q.put_nowait({"device_request": {"id": dev["id"], "ip": dev["ip"]}})

    def generate():
        try:
            while True:
                try:
                    payload = q.get(timeout=5)
                    yield f"data: {json.dumps(payload)}\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"   # prevent proxy timeout
        except GeneratorExit:
            with _clients_lock:
                try:
                    _clients.remove(q)
                except ValueError:
                    pass
                _client_chars.pop(q, None)

    resp = Response(
        generate(),
        mimetype="text/event-stream",
        # No Transfer-Encoding here: the server chunks a response without a
        # Content-Length and says so itself, so setting it sent it twice.
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
    # Force a single authoritative Connection header — Werkzeug otherwise
    # emits both keep-alive (ours) and close (its default), which confuses
    # transparent proxies (e.g. eero mesh routing) into buffering the stream.
    resp.headers["Connection"] = "keep-alive"
    return resp


# ─── Main ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    # Wire audio SFX broadcast now that _broadcast is defined
    if _audio:
        _audio.set_broadcast(_broadcast)

    host = "0.0.0.0" if _LAN_MODE else "localhost"
    # TLS — only enabled when --tls is explicitly passed; HTTP is the default.
    # Certs are runtime state (persist across plugin updates) → rt(); .scheme is a
    # launch-time marker read by simple shell commands → stays in the code dir.
    _display_dir = os.path.dirname(os.path.abspath(__file__))
    _cert = rt("cert.pem")
    _key  = rt("key.pem")
    ssl_ctx = (_cert, _key) if (_TLS_MODE and os.path.exists(_cert) and os.path.exists(_key)) else None
    scheme  = "https" if ssl_ctx else "http"

    # Write .scheme so push_stats.py / send.py / autorun_wait.py know which to use
    try:
        with open(os.path.join(_display_dir, ".scheme"), "w", encoding="utf-8") as _sf:
            _sf.write(scheme)
    except OSError:
        pass

    if _LAN_MODE:
        print(f"DnD DM Display — LAN mode (0.0.0.0:{PORT}) [{scheme.upper()}]")
        print(f"  Local:  {scheme}://localhost:{PORT}")
        print("  Token stored at:", TOKEN_FILE)
        print("  POST endpoints require X-DND-Token header (send.py/push_stats.py handle this automatically)")
        print()
    else:
        print(f"DnD DM Display — Flask server starting on {scheme}://localhost:{PORT}")
        print(f"Open {scheme}://localhost:{PORT} in your browser, then Chromecast the tab.")
        print()
    app.run(host=host, port=PORT, threaded=True, debug=False, ssl_context=ssl_ctx)
