#!/usr/bin/env python3
"""Pure-python autorun wait — TCC-safe replacement for autorun-wait.sh.

macOS TCC blocks shell-level file creation in ~/Documents, but python file
writes are permitted. autorun-wait.sh fails on its `echo > .autorun-session`
redirect; this script does the identical job (session-invalidation, countdown
broadcast, input-queue poll, /queue/consumed POST) using python I/O only.

Prints the queued player action(s) to stdout, or nothing on timeout (9 min).
A wait replaced by a newer one (another DM loop on the same display) prints
`[autorun] superseded by another DM loop` to stderr and exits 3.
"""
import os
import sys
import ssl
import time
import json
import secrets
import subprocess
import urllib.request

DISPLAY_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(DISPLAY_DIR, "..", "scripts"))
sys.path.insert(0, DISPLAY_DIR)
PUSH = os.path.join(DISPLAY_DIR, "push_stats.py")

try:
    from paths import runtime_dir, find_campaign
    RT = str(runtime_dir())
except Exception:
    RT = os.path.join(os.environ.get("DND_CAMPAIGN_ROOT", os.path.expanduser("~/.claude/dnd")), ".runtime")
os.makedirs(RT, exist_ok=True)

# Read the port before taking over the wait loop: a bad DND_DISPLAY_PORT stops
# here with its error instead of vanishing in the best-effort POST at the end.
from runtime_paths import display_port  # noqa: E402
PORT = display_port()

QFILE = os.path.join(RT, ".input_queue")
SESSION_FILE = os.path.join(RT, ".autorun-session")
TOKEN_FILE = os.path.join(RT, ".token")


def _read_token() -> str:
    """The LAN token, or "" in localhost mode, which writes no .token and checks none."""
    try:
        return open(TOKEN_FILE, encoding="utf-8").read().strip()
    except FileNotFoundError:
        return ""

# Invalidate any previous wait loop by writing a new session id (python write — TCC-ok)
my_session = secrets.token_hex(8)
with open(SESSION_FILE, "w", encoding="utf-8") as f:
    f.write(my_session)

# Resolve autorun interval from the active campaign's state.md (default 60s)
interval = 60
try:
    import re
    camp = open(os.path.join(RT, ".campaign"), encoding="utf-8").read().strip()
    txt = (find_campaign(camp) / "state.md").read_text(encoding="utf-8", errors="replace")
    m = re.search(r"autorun_interval:\s*(\d+)", txt)
    if m:
        interval = int(m.group(1))
except Exception:
    pass

subprocess.run([sys.executable, PUSH, "--autorun-waiting", "true", "--autorun-cycle", str(interval)],
               capture_output=True)

# Poll loop — exit when queue appears, session changes, or 9 minutes pass
content = ""
superseded = False
for _ in range(1800):  # 0.3s * 1800 = 9 min
    # Ownership first: a wait that has been replaced must leave the player's
    # action to the newer one instead of taking it.
    try:
        if open(SESSION_FILE, encoding="utf-8").read().strip() != my_session:
            superseded = True
            break
    except Exception:
        break
    if os.path.exists(QFILE):
        try:
            content = open(QFILE, encoding="utf-8").read()
            os.unlink(QFILE)
        except Exception:
            content = ""
        break
    time.sleep(0.3)

if superseded:
    # The session file, the waiting indicator and the queue now belong to the
    # newer wait: touch none of them. stderr, so a DM loop that captures stdout
    # never mistakes the notice for a player action.
    sys.stderr.write("[autorun] superseded by another DM loop\n")
    sys.exit(3)

# Clean up our session file if it's still ours
try:
    if open(SESSION_FILE, encoding="utf-8").read().strip() == my_session:
        os.unlink(SESSION_FILE)
except Exception:
    pass

subprocess.run([sys.executable, PUSH, "--autorun-waiting", "false"], capture_output=True)

# Clear the display queue indicator on success
if content:
    try:
        scheme_file = os.path.join(DISPLAY_DIR, ".scheme")
        scheme = open(scheme_file, encoding="utf-8").read().strip() if os.path.exists(scheme_file) else "http"
        token = _read_token()
        ctx = None
        if scheme == "https":
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        req = urllib.request.Request(f"{scheme}://localhost:{PORT}/queue/consumed",
                                     data=b"", method="POST",
                                     headers={"X-DND-Token": token} if token else {})
        urllib.request.urlopen(req, timeout=1, context=ctx)
    except Exception:
        pass

if content:
    # Phrases the DM's last replies repeated, quoted back before the move that
    # starts the next turn (display/narration_loop.py).
    try:
        from narration_loop import directive as _loop_directive
        _loop = _loop_directive()
        if _loop:
            content = _loop + "\n" + content
    except Exception:
        pass   # never let the check cost the turn its input

sys.stdout.write(content)
