"""Catch the DM re-describing the same scene, and quote it back.

A model shown its own recent replies finds a description it already wrote the
easiest text to write again, and every repeat makes the next one likelier: the
same gesture, the same smell, the same NPC catchphrase closing every line,
reply after reply, while the player's actions land in a sentence each.
Telling a model in general terms not to repeat itself does little; quoting the
exact phrases it keeps writing works far better. So this does not describe the
problem: it finds the phrases, in any language, and names them.

It reads the display's own log (`text_log.json` in the runtime folder), splits
it into the DM's replies at the player's lines (each turn starts with
`send.py --player`), and looks for 7-word phrases that appear in at least 2 of
the last 3 replies. check_input.py and autorun_wait.py hand the result to the
DM at the start of the next turn as a `[[...]]` directive. Pure apart from
`directive()`, which reads the log; no model, no word lists.
"""
from __future__ import annotations

import json
import os
import re
import sys

#: Words in a phrase, the replies looked back over, and how many of them a
#: phrase must appear in. Seven words clears proper names ("the Temple of the
#: Hearth" is five), so a phrase seen in two replies is enough.
N = 7
WINDOW = 3
MIN_TURNS = 2
MAX_PHRASES = 6

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from runtime_paths import rt  # noqa: E402  writable runtime dir (update-safe)

LOG_FILE = rt("text_log.json")
CAMP_FILE = rt(".campaign")

_WORD = re.compile(r"\w+", re.UNICODE)
# Log entries that are not the DM's prose: rolls, tutor notes and feed cards.
_NOT_PROSE = ("dice", "tutor", "xp_award", "inspiration_award", "milestone_award",
              "milestone_spend", "effect_expired", "effect_start", "effect_end")


def _words(text: str) -> list[str]:
    return [w.casefold() for w in _WORD.findall(text or "")]


def _grams(words: list[str], n: int = N) -> set[tuple[str, ...]]:
    return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}


def repeated_phrases(replies: list[str], *, n: int = N, window: int = WINDOW,
                     min_turns: int = MIN_TURNS, max_phrases: int = MAX_PHRASES) -> list[str]:
    """Phrases that appear in at least `min_turns` of the last `window`
    replies (oldest first), as written in the most recent reply that has them.

    Overlapping n-grams are merged into the longest run, so one recycled
    clause comes back as one quote rather than several fragments of it."""
    recent = [t for t in replies if (t or "").strip()][-window:]
    if len(recent) < min_turns:
        return []
    counts: dict[tuple[str, ...], int] = {}
    for grams in (_grams(_words(t), n) for t in recent):
        for gram in grams:
            counts[gram] = counts.get(gram, 0) + 1
    hot = {g for g, c in counts.items() if c >= min_turns}
    if not hot:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for text in reversed(recent):
        tokens = list(_WORD.finditer(text))
        words = [m.group(0).casefold() for m in tokens]
        i = 0
        while i <= len(words) - n:
            if tuple(words[i:i + n]) not in hot:
                i += 1
                continue
            j = i + n
            while j < len(words) and tuple(words[j - n + 1:j + 1]) in hot:
                j += 1
            key = " ".join(words[i:j])
            # Two words of five or more letters: a run of function words ("on
            # the other side of the") recurs in any prose and is not a
            # recycled description.
            if sum(1 for w in words[i:j] if len(w) >= 5) >= 2 and \
                    not any(key in s or s in key for s in seen):
                seen.add(key)
                out.append(text[tokens[i].start():tokens[j - 1].end()])
                if len(out) >= max_phrases:
                    return out
            i = j
    return out


def dm_replies(log: list, campaign: str | None = None) -> list[str]:
    """The DM's replies in the display log, one string per reply: the run of
    narration and NPC lines between two player lines. Rolls and feed cards are
    left out; NPC lines stay in, because an NPC's catchphrase repeated every
    reply is one of the habits this catches. Lines stamped with another
    campaign are skipped."""
    replies: list[str] = []
    cur: list[str] = []
    for e in log or []:
        if not isinstance(e, dict):
            continue
        if campaign and e.get("_camp") not in (None, campaign):
            continue
        if e.get("player") or e.get("action"):
            if cur:
                replies.append(" ".join(cur))
            cur = []
            continue
        if any(e.get(k) for k in _NOT_PROSE):
            continue
        t = str(e.get("text") or "").strip()
        if t:
            cur.append(t)
    if cur:
        replies.append(" ".join(cur))
    return replies


def directive_for(phrases: list[str]) -> str:
    """The one-line `[[...]]` directive naming the phrases, or '' for none."""
    if not phrases:
        return ""
    quoted = "; ".join(f'"{p}"' for p in phrases)
    return ("[[Your last replies repeated these lines almost word for word: " + quoted +
            ". Do not write them again and do not reword them: the players have read them "
            "several times. This turn the scene moves: the action changes something, an NPC "
            "does or says something new, or new information arrives. Describe only what is "
            "new, and say an NPC's catchphrase once in a scene, not every line.]]")


def directive(log_file: str = LOG_FILE, camp_file: str = CAMP_FILE) -> str:
    """The directive for the display log on disk, or '' (none, or no log)."""
    try:
        with open(log_file, encoding="utf-8") as f:
            log = json.load(f)
    except (OSError, ValueError):
        return ""
    try:
        with open(camp_file, encoding="utf-8") as f:
            campaign = f.read().strip() or None
    except OSError:
        campaign = None
    return directive_for(repeated_phrases(dm_replies(log if isinstance(log, list) else [], campaign)))


if __name__ == "__main__":
    print(directive())
