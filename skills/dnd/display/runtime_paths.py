"""runtime_paths.py — resolve the writable runtime-state directory for the
display companion (tokens, queues, device approvals, TLS certs, logs).

These files are deliberately kept OUT of the code directory: a plugin's code
dir is refreshed on `/plugin update` (which would wipe device approvals + certs)
and may be read-only. They live under the data root instead — see
scripts/paths.py `runtime_dir()`. Every display script imports `rt()` from here
so writers and readers always agree on the location.

Process-management files (app.pid, app.log, .cert-server.pid, .scheme) are NOT
runtime state — they are recreated on every launch and stay in the code dir.
"""
import os
import sys
import pathlib

_HERE = os.path.dirname(os.path.abspath(__file__))

# Prefer the canonical resolver in scripts/paths.py; fall back to an identical
# computation if that import fails, so writers/readers never diverge. The
# display's port (DND_DISPLAY_PORT, default 5001) comes from the same place, so
# display scripts import display_port() from here together with rt().
sys.path.insert(0, os.path.join(_HERE, os.pardir, "scripts"))
try:
    from paths import runtime_dir as _runtime_dir, display_port
    RT = str(_runtime_dir())
except Exception:
    def display_port() -> int:
        """Stand-in for paths.display_port(); keep the two identical."""
        raw = os.environ.get("DND_DISPLAY_PORT", "").strip()
        if not raw:
            return 5001
        if not (raw.isascii() and raw.isdigit() and 1 <= int(raw) <= 65535):
            raise ValueError(f"DND_DISPLAY_PORT must be a port number from 1 to 65535, got {raw!r}")
        return int(raw)

    _raw = os.environ.get("DND_RUNTIME_DIR", "").strip()
    if _raw:
        _base = pathlib.Path(_raw).expanduser()
    else:
        _data_root = os.environ.get("DND_CAMPAIGN_ROOT", "").strip() or "~/.claude/dnd"
        _base = pathlib.Path(_data_root).expanduser() / ".runtime"
    try:
        _base.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    RT = str(_base)


def rt(name: str) -> str:
    """Absolute path to a runtime-state file by name (e.g. rt('.token'))."""
    return os.path.join(RT, name)
