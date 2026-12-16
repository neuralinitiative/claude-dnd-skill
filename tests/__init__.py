"""Keep the test suite away from any running display.

Scripts under test (tracker.py, calendar.py, ...) post to the display through
send.py and push_stats.py, which follow DND_DISPLAY_PORT. Point it, for the
whole run, at a port nothing listens on, overriding the user's own value: a
display on 5001, or on the port the user set, may be running a game. A test
that needs a display gives its scripts a port of its own (a stub server, or
DISPLAY_PORT in test_badge_render.py).
"""
import os
import socket


def _unused_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


os.environ["DND_DISPLAY_PORT"] = str(_unused_port())
