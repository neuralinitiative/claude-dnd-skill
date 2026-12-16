#!/usr/bin/env python3
"""
migrate_continuity_archive.py — move `## Continuity Archive` out of state.md.

`/dm:dnd load` reads state.md in full, and the session-log archival step used
to append 3–5 bullets per archived session to `state.md → ## Continuity
Archive`. Every session made every later load bigger. The archive now lives in
its own hidden file, `continuity-archive.md`, read on demand and never at load;
state.md keeps a one-line pointer in its place.

This script moves an existing campaign's archive once, at /dm:dnd load:

  * every entry and note is copied word for word; nothing is summarised.
    Only the pointer and `*(none yet)*`-style placeholders stay behind;
  * the rest of state.md is kept byte for byte, line endings included;
  * state.md is backed up to state.md.backup-pre-continuity-archive-<stamp>
    before any write (and an existing continuity-archive.md likewise);
  * an existing continuity-archive.md is merged into, never overwritten:
    entries go in session order, one already there word for word is not
    added twice, and a session that ends up with two differing entries is
    reported rather than either copy being dropped;
  * it is idempotent: once state.md holds only the pointer, a run is a no-op.

Usage:
    # Interactive — asks before writing; no answer (closed stdin) cancels
    python3 migrate_continuity_archive.py <campaign-name>

    # Non-interactive — used by /dm:dnd load
    python3 migrate_continuity_archive.py <campaign-name> --yes
    python3 migrate_continuity_archive.py <campaign-name> --check
        # exit 0 = nothing to move, 1 = needs migration, 2 = no state.md

Exit codes when moving: 0 done or nothing to do, 2 refused or a write
error (the message names any backups written), 3 cancelled.
"""

from __future__ import annotations

import argparse
import datetime
import re
import shutil
import sys
from pathlib import Path

# Allow running directly from the scripts dir
sys.path.insert(0, str(Path(__file__).resolve().parent))
from paths import find_campaign, skill_root  # noqa: E402
from utf8io import read_text, TextDecodeError  # noqa: E402

# Windows UTF-8 fix: default piped stdout is cp936/GBK, which mangles Chinese
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass


ARCHIVE_FILE = "continuity-archive.md"
# What state.md keeps in place of the archive.
POINTER = ("*Archived session summaries live in `continuity-archive.md`: "
           "read on demand, never at load.*")

_SECTION_RE = re.compile(r"^##[ \t]+Continuity Archive\b", re.IGNORECASE)
_NEXT_SECTION_RE = re.compile(r"^##[ \t]")
_ENTRY_RE = re.compile(r"^###[ \t]")
_SESSION_NO_RE = re.compile(r"^###[ \t]+Session[ \t]+(\d+)", re.IGNORECASE)
# The `*(none yet)*` style placeholder every template section uses.
_PLACEHOLDER_RE = re.compile(r"^\*\(.*\)\*$")


def _keep_ends(text: str) -> list[str]:
    """Lines with their own endings, split at "\n" only.

    str.splitlines() would also split at U+2028, form feeds and the like, and
    drop each line's ending, so rewriting state.md would change sections the
    move never touches (and turn CRLF into LF).
    """
    return re.split(r"(?<=\n)(?!\Z)", text) if text else []


def _bare(text: str) -> list[str]:
    """Lines without their endings, split at "\n" only (archive-file text)."""
    return [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]


def _find_sections(lines: list[str]) -> list[tuple[int, int]]:
    """(heading index, end index) of every `## Continuity Archive` section.

    Usually there is one. A second can appear when a DM, writing by habit,
    starts a fresh section instead of using the pointer one. A section ends at
    the next `## ` heading; fences are not tracked, so an unclosed code fence
    can only end a section early (leaving text in state.md), never late.
    """
    spans = []
    i = 0
    while i < len(lines):
        if _SECTION_RE.match(lines[i]):
            end = i + 1
            while end < len(lines) and not _NEXT_SECTION_RE.match(lines[end]):
                end += 1
            spans.append((i, end))
            i = end
        else:
            i += 1
    return spans


def _is_pointer(line: str) -> bool:
    # Only the exact pointer stays behind. Anything else under the heading,
    # even a note that mentions the file, is archive text and is moved.
    return line.strip() == POINTER


def _to_move(lines: list[str], spans: list[tuple[int, int]]) -> list[str]:
    """Every line under the archive headings except the pointer and
    placeholders, which are template scaffolding rather than archive text."""
    moved: list[str] = []
    for start, end in spans:
        moved += [line for line in lines[start + 1:end]
                  if not _is_pointer(line) and not _PLACEHOLDER_RE.match(line.strip())] + [""]
    return moved


def _state_with_pointer(lines: list[str], spans: list[tuple[int, int]]) -> str:
    """state.md with the first archive section reduced to the pointer and any
    later one removed; every other line stays byte for byte.

    `lines` keep their own endings (see _keep_ends); the inserted lines use the
    heading's, so a CRLF file stays CRLF.
    """
    first, first_end = spans[0]
    heading = lines[first]
    eol = "\r\n" if heading.endswith("\r\n") else "\n"
    out = lines[:first] + [heading.rstrip("\r\n") + eol, eol, POINTER + eol]
    if first_end < len(lines):
        out.append(eol)
    prev = first_end
    for start, end in spans[1:]:
        out += lines[prev:start]
        prev = end
    out += lines[prev:]
    if len(spans) > 1 and spans[-1][1] == len(lines):
        # A removed section ended the file: drop the blank lines it leaves.
        while out and not out[-1].strip():
            out.pop()
        out[-1] = out[-1].rstrip("\r\n") + eol
    return "".join(out)


def _blocks(lines: list[str]) -> tuple[list[str], list[list[str]]]:
    """Split archive text into its preamble and one block per `###` entry."""
    preamble: list[str] = []
    entries: list[list[str]] = []
    for line in lines:
        if _ENTRY_RE.match(line):
            entries.append([line])
        elif entries:
            entries[-1].append(line)
        else:
            preamble.append(line)
    return preamble, entries


def _key(block: list[str]) -> str:
    return "\n".join(line.rstrip() for line in block).strip()


def _session_no(block: list[str]) -> int | None:
    m = _SESSION_NO_RE.match(block[0])
    return int(m.group(1)) if m else None


def _slot(block: list[str], entries: list[list[str]]) -> int:
    """Index of the first existing entry the moved one should go before."""
    n = _session_no(block)
    if n is None:
        return 0
    for i, entry in enumerate(entries):
        m = _session_no(entry)
        if m is not None and m > n:
            return i
    return len(entries)


def _merge(existing: str, moved: list[str]) -> tuple[str, dict[int, int]]:
    """Put the moved lines into an archive file's text without losing any of it.

    The file keeps its own preamble (title, notes) on top. Each moved entry
    goes in session order among the file's entries, which keep their own
    order; one without a session number goes before them, since state.md
    held the archive first. An entry the file already holds word for word is
    not added again, so a run interrupted between its two writes can simply
    be re-run. One with the same session number but other text is kept too,
    since dropping either copy would lose text; those sessions are returned
    as {session number: entries} so the caller can report them.
    """
    pre, entries = _blocks(_bare(existing))
    moved_pre, moved_entries = _blocks([line.rstrip("\r\n") for line in moved])
    have = {_key(block) for block in entries}
    have_lines = {line.strip() for line in pre if line.strip()}
    moved_pre = [line for line in moved_pre if line.strip() not in have_lines]
    moved_entries = [block for block in moved_entries if _key(block) not in have]
    slots = [_slot(block, entries) for block in moved_entries]
    chunks = [pre, moved_pre]
    for i in range(len(entries) + 1):
        chunks += [block for block, slot in zip(moved_entries, slots) if slot == i]
        if i < len(entries):
            chunks.append(entries[i])
    parts = ["\n".join(chunk).strip("\n") for chunk in chunks]
    counts: dict[int, int] = {}
    for block in entries + moved_entries:
        n = _session_no(block)
        if n is not None:
            counts[n] = counts.get(n, 0) + 1
    moved_nos = {_session_no(block) for block in moved_entries}
    doubled = {n: c for n, c in counts.items() if c > 1 and n in moved_nos}
    return "\n\n".join(part for part in parts if part) + "\n", doubled


def _new_archive(campaign: str) -> str:
    """Text of a fresh archive file: the template, titled for this campaign."""
    template = skill_root() / "templates" / ARCHIVE_FILE
    try:
        text = template.read_text(encoding="utf-8")
    except OSError:
        text = "# Continuity Archive — <campaign-name>\n"
    return text.replace("<campaign-name>", campaign)


def _backup(path: Path, stamp: str) -> Path:
    bak = path.with_name(f"{path.name}.backup-pre-continuity-archive-{stamp}")
    shutil.copy2(path, bak)
    return bak


def cmd_check(campaign: str) -> int:
    state = find_campaign(campaign) / "state.md"
    if not state.exists():
        print(f"[migrate_continuity_archive] No state.md at {state}", file=sys.stderr)
        return 2
    lines = _keep_ends(state.read_text(encoding="utf-8", errors="replace"))
    if any(line.strip() for line in _to_move(lines, _find_sections(lines))):
        print("needs-migration")
        return 1
    print("migrated")
    return 0


def cmd_migrate(campaign: str, assume_yes: bool) -> int:
    camp = find_campaign(campaign)
    state = camp / "state.md"
    archive = camp / ARCHIVE_FILE
    if not state.exists():
        print(f"[migrate_continuity_archive] No state.md at {state}", file=sys.stderr)
        return 2
    # Both files are read before anything is written: a file that is not
    # valid UTF-8 or GBK is refused whole rather than written back with
    # replacement characters (utf8io transcodes legacy GBK losslessly).
    try:
        lines = _keep_ends(read_text(state))
        existing = read_text(archive) if archive.exists() else None
    except (OSError, TextDecodeError) as e:
        print(f"[migrate_continuity_archive] {e} — refusing to touch {camp}", file=sys.stderr)
        return 2
    spans = _find_sections(lines)
    moved = _to_move(lines, spans)
    if not any(line.strip() for line in moved):
        print("[migrate_continuity_archive] Nothing to move.")
        return 0

    if not assume_yes:
        print(
            f"\nCampaign '{campaign}' keeps its Continuity Archive in state.md.\n"
            f"  Action: move it word for word to {archive}"
            f"{' (merged into the existing file)' if existing is not None else ''},\n"
            f"          leaving a one-line pointer in state.md.\n"
            f"  Backup: state.md.backup-pre-continuity-archive-<timestamp>\n"
        )
        try:
            ans = input("Proceed? [Y/n] ").strip().lower()
        except EOFError:
            # No one to answer (closed or empty stdin): that is not a yes.
            ans = "n"
        if ans and ans not in ("y", "yes"):
            print("[migrate_continuity_archive] Cancelled.")
            return 3

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = archive_bak = None
    try:
        bak = _backup(state, stamp)
        archive_bak = _backup(archive, stamp) if existing is not None else None
        # The archive is written first: if the run stops before state.md is
        # rewritten, a re-run finds the entries already in the file and skips them.
        base = existing if existing is not None else _new_archive(campaign)
        merged, doubled = _merge(base, moved)
        archive.write_text(merged, encoding="utf-8")
        # newline="" writes the endings exactly as they are in `lines`.
        state.write_text(_state_with_pointer(lines, spans), encoding="utf-8", newline="")
    except OSError as e:
        saved = ", ".join(str(b) for b in (bak, archive_bak) if b is not None) or "none written"
        print(f"[migrate_continuity_archive] could not write: {e}\n"
              f"  Backups: {saved}", file=sys.stderr)
        return 2

    print(f"[migrate_continuity_archive] OK — moved to {archive}\n"
          f"  Backup: {bak}\n"
          f"  Revert: cp '{bak}' '{state}'")
    if archive_bak is not None:
        print(f"  Archive backup: {archive_bak}")
    for n, count in sorted(doubled.items()):
        print(f"  Warning: Session {n} now has {count} entries in {ARCHIVE_FILE} "
              f"with different text; nothing was dropped, keep the right one.",
              file=sys.stderr)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("campaign", help="Campaign name (directory under campaigns root)")
    p.add_argument("--check", action="store_true",
                   help="Exit 0=nothing to move, 1=needs migration, 2=missing. No write.")
    p.add_argument("--yes", action="store_true",
                   help="Skip the confirmation prompt (used by /dm:dnd load).")
    args = p.parse_args(argv)
    if args.check:
        return cmd_check(args.campaign)
    return cmd_migrate(args.campaign, args.yes)


if __name__ == "__main__":
    sys.exit(main())
