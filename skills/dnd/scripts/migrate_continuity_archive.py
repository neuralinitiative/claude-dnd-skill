#!/usr/bin/env python3
"""
migrate_continuity_archive.py — the opt-in cold archive (`cold_archive: on|off`).

`/dm:dnd load` reads state.md in full, and the session-log archival step adds
3–5 bullets per archived session to `state.md → ## Continuity Archive`. That
is the DM's long memory, and it costs more at every load. A table can trade
some recall for a lighter load: with `cold_archive: on` in `## Session
Flags`, the entries live in `continuity-archive.md`, read on demand, and
state.md keeps a pointer plus one `### Session N — date — label` heading per
archived session, so the DM still sees what the file holds. Off is the
default, and nothing moves while it is off.

  * --on writes the flag and moves the entries; --off moves them back and
    writes the flag off. Each backs up the files it changes first, under
    <file>.backup-pre-continuity-archive-<stamp>, never overwriting one;
  * with the flag on, a plain run (what /dm:dnd save calls) moves entries
    written under the heading since and rebuilds the index. It keeps one
    rolling backup per file (...-last), not a dated pair per save;
  * every entry and note moves word for word; nothing is summarised. Only
    the pointer, the index rows and the state template's own placeholder
    lines (`*(none yet)*`) stay behind;
  * the rest of state.md is kept byte for byte, line endings included;
  * entries are merged, never overwritten: session order, one already there
    word for word is not added twice, and a session that ends up with two
    differing entries is reported rather than either copy being dropped;
  * each npcs.md table row and world.md place whose name an entry mentions
    or links is tagged `(archive: S4, S9)`: at the end of the row, or on the
    line under a place heading. Rewritten on every run; sessions only join a
    tag, so ones the DM adds by hand stay. --off removes the tags;
  * it is idempotent: a second run is a no-op.

Usage:
    python3 migrate_continuity_archive.py <campaign-name> --on --yes
    python3 migrate_continuity_archive.py <campaign-name> --off --yes
    python3 migrate_continuity_archive.py <campaign-name> --yes   # after a save, flag on
    python3 migrate_continuity_archive.py <campaign-name> --check
        # exit 0 = off or nothing to do, 1 = entries to move, a stale index
        # or stale tags, 2 = no state.md
    Without --yes it asks first; no answer (closed stdin) cancels.

Exit codes otherwise: 0 done or nothing to do, 2 refused or a write error
(the message names any backups written), 3 cancelled.
"""

from __future__ import annotations

import argparse
import datetime
import re
import shutil
import sys
from pathlib import Path
from urllib.parse import unquote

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
# What state.md keeps in place of the archive, above the index rows.
POINTER = ("*cold_archive is on: each heading below is an archived session whose "
           "bullets are in `continuity-archive.md`. Read that entry when its past "
           "event matters; never at load.*")

_SECTION_RE = re.compile(r"^##[ \t]+Continuity Archive\b", re.IGNORECASE)
_NEXT_SECTION_RE = re.compile(r"^##[ \t]")
_ENTRY_RE = re.compile(r"^###[ \t]")
_SESSION_NO_RE = re.compile(r"^###[ \t]+Session[ \t]+(\d+)", re.IGNORECASE)
_ITALIC_NOTE_RE = re.compile(r"^\*\(.*\)\*$")
_FLAGS_RE = re.compile(r"^##[ \t]+Session Flags[ \t]*$", re.IGNORECASE)
_FLAG_RE = re.compile(r"^([ \t]*(?:[-*][ \t]+)?)cold_archive[ \t]*:[ \t]*(\S*)", re.IGNORECASE)


def _placeholders() -> set[str]:
    """The template's own `*(none yet)*`-style placeholder lines.

    Only these are scaffolding. Any other line under the heading, even one
    shaped like them (`*(S5: the keeper lied)*`), is archive text and moves.
    If the template cannot be read, nothing counts as a placeholder: a stray
    placeholder in the archive costs a line, a dropped note costs the note.
    """
    try:
        text = (skill_root() / "templates" / "state.md").read_text(encoding="utf-8")
    except OSError:
        return set()
    return {line.strip() for line in text.split("\n") if _ITALIC_NOTE_RE.match(line.strip())}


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


def _flags_span(lines: list[str]) -> tuple[int, int] | None:
    """(heading index, end index) of `## Session Flags`, or None."""
    for i, line in enumerate(lines):
        if _FLAGS_RE.match(line.rstrip("\r\n")):
            end = i + 1
            while end < len(lines) and not _NEXT_SECTION_RE.match(lines[end]):
                end += 1
            return i, end
    return None


def _cold_archive_on(lines: list[str]) -> bool:
    """`cold_archive: on` in `## Session Flags`. Absent means off, so a
    campaign keeps its archive in state.md until the table asks otherwise."""
    span = _flags_span(lines)
    if span is None:
        return False
    for line in lines[span[0] + 1:span[1]]:
        m = _FLAG_RE.match(line)
        if m:
            return m.group(2).strip("*`").lower() in ("on", "true", "yes")
    return False


def _with_flag(text: str, value: str) -> str:
    """state.md text with `cold_archive: <value>` in `## Session Flags`.

    An existing flag line is updated in place; otherwise the line joins the
    section's other flags, in their bullet style. Every other line is kept
    byte for byte, and the new line uses the file's line ending.
    """
    lines = _keep_ends(text)
    eol = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    span = _flags_span(lines)
    if span is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += eol
        return "".join(lines) + f"{eol}## Session Flags{eol}cold_archive: {value}{eol}"
    start, end = span
    for i in range(start + 1, end):
        m = _FLAG_RE.match(lines[i])
        if m:
            ending = lines[i][len(lines[i].rstrip("\r\n")):]
            lines[i] = f"{m.group(1)}cold_archive: {value}{ending}"
            return "".join(lines)
    filled = [i for i in range(start + 1, end) if lines[i].strip()]
    last = filled[-1] if filled else start
    # The marker of the last bulleted flag (`- ` or `* `); none if no flag is
    # bulleted. An italic `*(...)*` note has no space after its star.
    marks = [m.group(1) for m in (re.match(r"^[ \t]*([-*][ \t]+)", lines[i]) for i in filled) if m]
    bullet = marks[-1] if marks else ""
    if not lines[last].endswith("\n"):
        lines[last] += eol
    lines.insert(last + 1, f"{bullet}cold_archive: {value}{eol}")
    return "".join(lines)


def _is_pointer(line: str) -> bool:
    # Only the exact pointer stays behind. Anything else under the heading,
    # even a note that mentions the file, is archive text and is moved.
    return line.strip() == POINTER


def _headings(text: str) -> list[str]:
    """The `###` heading of every entry in archive-file text, in file order."""
    return [block[0].rstrip() for block in _blocks(_bare(text))[1]]


def _index_rows(lines: list[str], spans: list[tuple[int, int]], existing: str | None) -> set[int]:
    """Positions of the index rows under the heading: a `###` heading with
    nothing under it, whose entry the archive file holds (same heading, or
    the same session number after a label was fixed in the file). They are
    derived from the file, so they are rewritten, never moved."""
    if existing is None:
        return set()
    headings = _headings(existing)
    sessions = {_session_no([h]) for h in headings} - {None}
    placeholders = _placeholders()

    def indexed(line: str) -> bool:
        return line.rstrip() in headings or _session_no([line]) in sessions

    def filler(line: str) -> bool:
        return not line.strip() or _is_pointer(line) or line.strip() in placeholders

    rows = set()
    for start, end in spans:
        for i in range(start + 1, end):
            if not (_ENTRY_RE.match(lines[i]) and indexed(lines[i])):
                continue
            j = i + 1
            while j < end and filler(lines[j]):
                j += 1
            if j == end or _ENTRY_RE.match(lines[j]):
                rows.add(i)
    return rows


def _to_move(lines: list[str], spans: list[tuple[int, int]],
             skip: frozenset[int] | set[int] = frozenset()) -> list[str]:
    """Every line under the archive headings except the pointer, the
    template's placeholders and the index rows in `skip`: those are
    scaffolding, not archive text."""
    placeholders = _placeholders()
    moved: list[str] = []
    for start, end in spans:
        moved += [line for i, line in enumerate(lines[start + 1:end], start + 1)
                  if i not in skip and not _is_pointer(line)
                  and line.strip() not in placeholders] + [""]
    return moved


def _plan(lines: list[str], existing: str | None,
          campaign: str) -> tuple[str | None, str, dict[int, int]]:
    """What a move writes: (archive text, state text, doubled sessions).

    The archive text is None when the file needs no write. The state text has
    the pointer and one index row per entry in the file, so it equals the
    current text once state.md is up to date: that is what makes a second
    run a no-op, and what keeps the index current after a save adds entries.
    """
    spans = _find_sections(lines)
    moved = _to_move(lines, spans, _index_rows(lines, spans, existing))
    if any(line.strip() for line in moved):
        base = existing if existing is not None else _new_archive(campaign)
        archive_text, doubled = _merge(base, moved)
        new_archive: str | None = archive_text
    elif existing is not None:
        archive_text, new_archive, doubled = existing, None, {}
    else:
        return None, "".join(lines), {}  # nothing archived yet, nothing to index
    headings = _headings(archive_text)
    body = [POINTER] + ([""] + headings if headings else [])
    return new_archive, _state_with_section(lines, spans, body), doubled


def _state_with_section(lines: list[str], spans: list[tuple[int, int]],
                        body: list[str]) -> str:
    """state.md with the first archive section's content replaced by `body`
    (lines without endings) and any later section removed; every other line
    stays byte for byte. With no section yet, one is added at the end.

    `lines` keep their own endings (see _keep_ends); the inserted lines use the
    heading's, so a CRLF file stays CRLF.
    """
    if not spans:
        eol = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
        text = "".join(lines)
        if text and not text.endswith("\n"):
            text += eol
        return text + eol.join(["", "## Continuity Archive", ""] + body) + eol
    first, first_end = spans[0]
    heading = lines[first]
    eol = "\r\n" if heading.endswith("\r\n") else "\n"
    out = lines[:first] + [heading.rstrip("\r\n") + eol]
    if body:
        out += [eol] + [line + eol for line in body]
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


def _backup_path(path: Path, stamp: str) -> Path:
    """A backup name not taken yet: turning the flag on and off again within
    one second must not overwrite the first backup with the second."""
    bak = path.with_name(f"{path.name}.backup-pre-continuity-archive-{stamp}")
    n = 1
    while bak.exists():
        n += 1
        bak = path.with_name(f"{path.name}.backup-pre-continuity-archive-{stamp}-{n}")
    return bak


def _backup(path: Path, stamp: str | None) -> Path:
    """Copy `path` aside before it is written. With no stamp, the copy is the
    one rolling backup a save's move keeps (`...-last`): a move runs at every
    save while the flag is on, and one dated copy per save would pile up."""
    if stamp is None:
        bak = path.with_name(f"{path.name}.backup-pre-continuity-archive-last")
    else:
        bak = _backup_path(path, stamp)
    shutil.copy2(path, bak)
    return bak


_TITLE_RE = re.compile(r"^#[ \t]+Continuity Archive\b", re.IGNORECASE)


def _backup_names(names: list[str], suffix: str) -> str:
    return ", ".join(f"{n}.backup-pre-continuity-archive-{suffix}" for n in names)


def _file_body(text: str, campaign: str) -> list[str]:
    """The archive file's lines without its title and the template's note,
    which belong to the file, not to the archive. Both are recognised by
    shape, not exact text: the title may spell the campaign another way, and
    the note may come from an older template (same opening sentence)."""
    template = [line.strip() for line in _new_archive(campaign).split("\n") if line.strip()]
    notes = [line.split(". ", 1)[0] + "." for line in template
             if line.startswith("*") and not line.startswith("*(") and ". " in line]

    def scaffolding(line: str) -> bool:
        line = line.strip()
        return (line in template or bool(_TITLE_RE.match(line))
                or any(line.startswith(note) for note in notes))

    pre, entries = _blocks(_bare(text))
    pre = [line for line in pre if not scaffolding(line)]
    return pre + [line for block in entries for line in block]


# ── Archive tags on NPC rows and places ──────────────────────────────────
# With the flag on, each `npcs.md` table row and each place in `world.md`
# whose name an archived entry mentions is tagged `(archive: S4, S9)`. Both
# files are read at every load, so the tag sits where the NPC or place comes
# back into play: a local reminder to open those entries, rather than a
# search the DM has to think of. Sessions only ever join a tag, so a session
# the DM adds by hand (an alias the name match cannot see) stays.

ROW_FILES = ("npcs.md", "world.md")
_TAG_RE = re.compile(r"[ \t]*\(archive:[ \t]*([^()]*)\)$", re.IGNORECASE)
_TAG_ITEM_RE = re.compile(r"^S(\d+)(?:[ \t]*[-–][ \t]*S?(\d+))?$", re.IGNORECASE)
_TABLE_RULE_RE = re.compile(r"^[ \t|:-]*-{3,}[ \t|:-]*$")


def _is_table_rule(line: str) -> bool:
    """`|---|---|`, not a bare `---` horizontal rule under the table."""
    return "|" in line and bool(_TABLE_RULE_RE.match(line.rstrip("\r\n")))
_LINK_RE = re.compile(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]|\[([^\]]*)\]\([^)]*\)")


def _split_row(line: str, table: bool) -> tuple[str, str, str | None]:
    """(text, rest, tag body): the row's text without a trailing tag, what
    follows it (padding, a table's closing pipe, the line ending), and the
    tag's body or None. text + rest is the row with the tag cut out."""
    body = line.rstrip("\r\n")
    core = body.rstrip()
    rest = body[len(core):] + line[len(body):]
    if table and core.endswith("|") and len(core) > 1:
        core, rest = core[:-1], "|" + rest
    text = core.rstrip()
    rest = core[len(text):] + rest
    m = _TAG_RE.search(text)
    if m:
        return text[:m.start()], rest, m.group(1)
    return text, rest, None


# A range wider than this is a typo, not a campaign (`S1-S99999`).
_MAX_RANGE = 500


def _tag_sessions(body: str) -> set[int] | None:
    """Session numbers in a tag body (`S4, S9`, `S1-S3`); None if any item
    is not one, or a range spans more than _MAX_RANGE sessions, so a tag the
    DM wrote some other way is left alone (and reported)."""
    nums: set[int] = set()
    for item in body.split(","):
        item = item.strip()
        if not item:
            continue
        m = _TAG_ITEM_RE.match(item)
        if not m:
            return None
        lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
        if hi < lo or hi - lo >= _MAX_RANGE:
            return None
        nums.update(range(lo, hi + 1))
    return nums


def _format_tag(nums: set[int]) -> str:
    """` (archive: S1-S3, S5)`: runs of three or more become a range."""
    runs: list[list[int]] = []
    for n in sorted(nums):
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    parts = []
    for lo, hi in runs:
        parts += [f"S{lo}-S{hi}"] if hi - lo >= 2 else [f"S{n}" for n in range(lo, hi + 1)]
    return " (archive: " + ", ".join(parts) + ")"


def _clean_name(text: str) -> str:
    text = _LINK_RE.sub(lambda m: m.group(1) if m.group(1) is not None else m.group(2), text)
    return re.sub(r"\*\*|__|[*`]", "", text).strip()


def _npc_rows(lines: list[str]) -> list[tuple[int, str]]:
    """(line index, name) of each `npcs.md` table row; the name is the first
    cell, which is also what name_registry.py reads, so the tag goes last."""
    rows = []
    for i, line in enumerate(lines):
        if not line.lstrip().startswith("|") or _is_table_rule(line):
            continue
        if i + 1 < len(lines) and _is_table_rule(lines[i + 1]):
            continue  # the header row
        cells = re.split(r"(?<!\\)\|", _split_row(line, True)[0].strip())
        name = _clean_name(cells[1]) if len(cells) > 1 else ""
        if name:
            rows.append((i, name))
    return rows


_PLACES_SECTION_RE = re.compile(r"^##[ \t].*\b(places|locations)\b", re.IGNORECASE)
_SETTLEMENT_RE = re.compile(r"^##[ \t]+The Settlement[ \t]+[—–-][ \t]+(.+)$", re.IGNORECASE)
_LOCATIONS_KEY_RE = re.compile(r"^([ \t]*)[-*][ \t]+\*\*[^*]*\blocations?\b[^*]*\*\*", re.IGNORECASE)
# `<Name>: ...`, `**<Name>**: ...` or `**<Name>:** ...` in a nested list.
_PLACE_ITEM_RE = re.compile(r"^[ \t]+[-*][ \t]+(?:\*\*([^*:]+?):?\*\*:?|([^:*\s][^:]*):)")


def _place_rows(lines: list[str]) -> list[tuple[int, str, bool]]:
    """(line index, name, is a heading) of each place in `world.md`, in the
    template's shapes: the `## The Settlement — <Name>` heading, a `### <Name>`
    heading under a `## ` section about places or locations, and a
    `<Name>: ...` item, bold or not, under a `**...Locations:**` bullet."""
    rows = []
    in_places = False
    item_indent: int | None = None
    for i, line in enumerate(lines):
        text = _split_row(line, False)[0]
        if re.match(r"^#{1,2}[ \t]", text):
            in_places, item_indent = bool(_PLACES_SECTION_RE.match(text)), None
            m = _SETTLEMENT_RE.match(text)
            if m:
                rows.append((i, _clean_name(m.group(1)), True))
            continue
        if re.match(r"^###[ \t]", text):
            item_indent = None
            if in_places:
                rows.append((i, _clean_name(text[3:]), True))
            continue
        if item_indent is not None and text.strip():
            if len(text) - len(text.lstrip(" \t")) <= item_indent:
                item_indent = None
            else:
                m = _PLACE_ITEM_RE.match(text)
                if m:
                    rows.append((i, _clean_name(m.group(1) or m.group(2)), False))
                continue
        m = _LOCATIONS_KEY_RE.match(text)
        if m:
            item_indent = len(m.group(1))
    return [row for row in rows if row[1]]


def _rows(name: str, lines: list[str]) -> list[tuple[int, str, bool]]:
    if name == "npcs.md":
        return [(i, row, False) for i, row in _npc_rows(lines)]
    return _place_rows(lines)


def _session_texts(archive_text: str) -> dict[int, str]:
    texts: dict[int, str] = {}
    for block in _blocks(_bare(archive_text))[1]:
        n = _session_no(block)
        if n is not None:
            texts[n] = texts.get(n, "") + "\n" + "\n".join(block)
    return texts


_WIKILINK_TARGET_RE = re.compile(r"\[\[([^\]|]*)[^\]]*\]\]")
_MDLINK_TARGET_RE = re.compile(r"\[[^\]]*\]\((?:<([^>]*)>|([^)\s]*))")


def _norm(name: str) -> str:
    return re.sub(r"[\s_-]+", " ", name).strip().casefold()


def _link_targets(text: str) -> set[str]:
    """What the entry's links point at, normalised like _norm. For
    `[[target#heading|alias]]` and `[text](target.md#fragment)` both the
    target, as a file name without folder or `.md`, and the heading or
    fragment count: `npcs.md#sallow-penn` names Sallow Penn. A linked alias
    ("the ferryman") then still names the row the link points to."""
    found = [m.group(1) for m in _WIKILINK_TARGET_RE.finditer(text)]
    found += [m.group(1) or m.group(2) or "" for m in _MDLINK_TARGET_RE.finditer(text)]
    targets = set()
    for link in found:
        target, _, heading = unquote(link.strip().rstrip("\\")).partition("#")
        target = target.replace("\\", "/").rsplit("/", 1)[-1]
        if target.lower().endswith(".md"):
            target = target[:-3]
        targets |= {_norm(target), _norm(heading)}
    return targets - {""}


# Words that can lead a name without being the part an entry repeats.
_LEADS = {
    "the", "sir", "dame", "lady", "lord", "mayor", "captain", "master", "mistress",
    "brother", "sister", "father", "mother", "doctor", "dr", "professor", "king",
    "queen", "prince", "princess", "duke", "duchess", "baron", "baroness", "count",
    "countess", "elder", "magistrate", "guildmaster",
}


def _name_forms(name: str) -> tuple[list[re.Pattern], set[str]]:
    """(patterns that find the name in an entry, link keys that name it).

    A note in brackets is not part of the name ("Hesk Varlow (the ferryman)").
    The full name matches as whole words in any case. A leading "The" or
    title may be dropped: "Mayor Aldric Brandt" also matches "Aldric Brandt".
    When that leaves one word it must be capitalised ("Ruel" for "Captain
    Ruel"), and after "The" it must also follow "the": "The Well" matches
    "by the Well", never "it went well"."""
    name = re.sub(r"\s*\([^)]*\)", "", name).strip()
    words = name.split()
    keys = {_norm(name)}

    def any_case(form: str) -> re.Pattern:
        return re.compile(r"(?<!\w)" + re.escape(form) + r"(?!\w)", re.IGNORECASE)

    lead = words[0].lower().rstrip(".") if words else ""
    if len(words) >= 2 and lead in _LEADS:
        rest = " ".join(words[1:])
        keys.add(_norm(rest))
        if len(words) > 2:
            return [any_case(name), any_case(rest)], keys
        if lead == "the":
            return [re.compile(r"(?<!\w)[Tt]he\s+" + re.escape(rest) + r"(?!\w)")], keys
        return [any_case(name), re.compile(r"(?<!\w)" + re.escape(rest) + r"(?!\w)")], keys
    return ([any_case(name)] if len(name) >= 2 else []), keys


def _mentions(name: str, texts: dict[int, str]) -> set[int]:
    """Sessions whose entry names `name` (see _name_forms), or links it."""
    pats, keys = _name_forms(name)
    return {s for s, text in texts.items()
            if any(p.search(text) for p in pats) or keys & _link_targets(text)}


_TAG_LINE_RE = re.compile(r"^[ \t]*\(archive:[ \t]*([^()]*)\)[ \t]*$", re.IGNORECASE)


def _tag_line(lines: list[str], i: int) -> str | None:
    """The tag body on the line under heading i, or None. A heading keeps its
    own text: graph_extract_deterministic.py reads place names from world.md
    headings, and a heading link (`[[world#Gull Ford]]`) targets the text."""
    if i + 1 < len(lines):
        m = _TAG_LINE_RE.match(lines[i + 1].rstrip("\r\n"))
        if m:
            return m.group(1)
    return None


def _retagged(name: str, text: str, texts: dict[int, str]) -> tuple[str, list[str]]:
    """The file's text with every row's tag listing the sessions that name
    it, plus any already there. Rows nothing names are left as they are."""
    lines = _keep_ends(text)
    table = name == "npcs.md"
    warnings = []
    # Bottom up, so a tag line inserted under a heading moves no row above it.
    for i, row, heading in reversed(_rows(name, lines)):
        if heading:
            tag = _tag_line(lines, i)
        else:
            body, rest, tag = _split_row(lines[i], table)
        have = _tag_sessions(tag) if tag is not None else set()
        if have is None:
            warnings.append(f"{name}: left the tag on '{row}' as written: "
                            f"'(archive: {tag})' is not a list like S4, S9, or a range "
                            f"spans more than {_MAX_RANGE} sessions")
            continue
        want = have | _mentions(row, texts)
        if not heading:
            lines[i] = body + (_format_tag(want) if want else "") + rest
        elif want:
            eol = "\r\n" if lines[i].endswith("\r\n") else "\n"
            if not lines[i].endswith("\n"):
                lines[i] += eol
            new = _format_tag(want).strip() + eol
            if tag is None:
                lines.insert(i + 1, new)
            else:
                lines[i + 1] = new[:-len(eol)] + lines[i + 1][len(lines[i + 1].rstrip("\r\n")):]
    return "".join(lines), warnings


def _untagged(name: str, text: str) -> str:
    """The file's text without its tags: the tag at the end of a row, and the
    tag line under a place heading. Only tags in the shape the script writes
    are removed, and only on rows, so other text is never touched."""
    lines = _keep_ends(text)
    for i, _, heading in reversed(_rows(name, lines)):
        if heading:
            tag = _tag_line(lines, i)
            if tag is not None and _tag_sessions(tag) is not None:
                del lines[i + 1]
        else:
            body, rest, tag = _split_row(lines[i], name == "npcs.md")
            if tag is not None and _tag_sessions(tag) is not None:
                lines[i] = body + rest
    return "".join(lines)


def _tag_plan(rows: dict[Path, str],
              archive_text: str | None) -> tuple[dict[Path, str], list[str]]:
    """{file: new text} for the row files whose tags change, and warnings."""
    if archive_text is None:
        return {}, []
    texts = _session_texts(archive_text)
    changed, warnings = {}, []
    for path, text in rows.items():
        new, warns = _retagged(path.name, text, texts)
        warnings += warns
        if new != text:
            changed[path] = new
    return changed, warnings


# Words too common to tell one NPC from another, even at five letters.
_ROLE_STOPWORDS = {
    "about", "after", "among", "before", "elder", "former", "independent", "local",
    "other", "secret", "secretly", "their", "there", "these", "those", "under",
    "unknown", "where", "which", "while", "young",
}


def _role_terms(role: str) -> list[str]:
    """What an entry might call the NPC instead of the name: each part of the
    Role cell between commas, as a phrase when it has several words, or as
    one word of five letters or more that is not a stopword."""
    terms = []
    for part in re.split(r"[,;/()]", _clean_name(role)):
        part = part.strip()
        if " " in part or (len(part) >= 5 and part.lower() not in _ROLE_STOPWORDS):
            terms.append(part)
    return terms


def _alias_hints(npcs_text: str, texts: dict[int, str]) -> list[str]:
    """One line for each untagged npcs.md row whose role an archived entry
    uses: the entry probably means that NPC by another name, so the DM can
    link the alias or tag the row. Reports only; nothing is written."""
    lines = _keep_ends(npcs_text)
    role_at = 2
    for i, line in enumerate(lines[:-1]):
        if line.lstrip().startswith("|") and _is_table_rule(lines[i + 1]):
            header = [_clean_name(c).lower() for c in re.split(r"(?<!\\)\|", line.strip())]
            role_at = header.index("role") if "role" in header else 2
            break
    hints = []
    for i, name in _npc_rows(lines):
        body, _, tag = _split_row(lines[i], True)
        if tag is not None:
            continue
        cells = re.split(r"(?<!\\)\|", body.strip())
        found = []
        for term in _role_terms(cells[role_at] if role_at < len(cells) else ""):
            pat = re.compile(r"(?<!\w)" + re.escape(term) + r"(?!\w)", re.IGNORECASE)
            hits = sorted(n for n, text in texts.items() if pat.search(text))
            if hits:
                found.append(f"'{term}' ({', '.join(f'S{n}' for n in hits)})")
        if found:
            hints.append(f"npcs.md: '{name}' has no archive tag, but entries use its role: "
                         f"{', '.join(found)}. If that is {name}, link it in the entry "
                         f"([[{name}|...]]) or add the session to the row by hand.")
    return hints


def _read(campaign: str):
    """(state.md path, archive path, state.md lines, archive text or None,
    {row file: text}, warnings for row files left alone), or an exit code
    after printing why.

    Both files are read before anything is written: a file that is not valid
    UTF-8 or GBK is refused whole rather than written back with replacement
    characters (utf8io transcodes legacy GBK losslessly).
    """
    camp = find_campaign(campaign)
    state, archive = camp / "state.md", camp / ARCHIVE_FILE
    if not state.exists():
        print(f"[migrate_continuity_archive] No state.md at {state}", file=sys.stderr)
        return 2
    try:
        lines = _keep_ends(read_text(state))
        existing = read_text(archive) if archive.exists() else None
    except (OSError, TextDecodeError) as e:
        print(f"[migrate_continuity_archive] {e} — refusing to touch {camp}", file=sys.stderr)
        return 2
    # The row files only carry tags: one that can't be read is left alone and
    # reported, and the archive still moves.
    rows, skipped = {}, []
    for n in ROW_FILES:
        if (camp / n).exists():
            try:
                rows[camp / n] = read_text(camp / n)
            except (OSError, TextDecodeError) as e:
                skipped.append(f"{n}: not tagged, since it can't be read ({e})")
    if existing is None and any(_is_pointer(line) for start, end in _find_sections(lines)
                                for line in lines[start + 1:end]):
        # The index rows are all that is left of the entries: moving them
        # would rebuild an archive of bare headings and hide the loss.
        print(f"[migrate_continuity_archive] {ARCHIVE_FILE} is missing, but state.md points "
              f"to it. Restore it (backups: {ARCHIVE_FILE}.backup-pre-continuity-archive-*) "
              f"and run again; nothing was changed.", file=sys.stderr)
        return 2
    return state, archive, lines, existing, rows, skipped


def _confirm(summary: str) -> bool:
    print(summary)
    try:
        ans = input("Proceed? [Y/n] ").strip().lower()
    except EOFError:
        # No one to answer (closed or empty stdin): that is not a yes.
        ans = "n"
    if ans and ans not in ("y", "yes"):
        print("[migrate_continuity_archive] Cancelled.")
        return False
    return True


def _write_failed(error: OSError, *backups: Path | None) -> int:
    saved = ", ".join(str(b) for b in backups if b is not None) or "none written"
    print(f"[migrate_continuity_archive] could not write: {error}\n"
          f"  Backups: {saved}", file=sys.stderr)
    return 2


def _warn_doubled(doubled: dict[int, int], where: str) -> None:
    for n, count in sorted(doubled.items()):
        print(f"  Warning: Session {n} now has {count} entries in {where} "
              f"with different text; nothing was dropped, keep the right one.",
              file=sys.stderr)


def _warn(messages: list[str]) -> None:
    for message in messages:
        print(f"  Warning: {message}", file=sys.stderr)


def cmd_check(campaign: str) -> int:
    state = find_campaign(campaign) / "state.md"
    if not state.exists():
        print(f"[migrate_continuity_archive] No state.md at {state}", file=sys.stderr)
        return 2
    lines = _keep_ends(state.read_text(encoding="utf-8", errors="replace"))
    if not _cold_archive_on(lines):
        print("off")
        return 0
    archive = state.with_name(ARCHIVE_FILE)
    existing = (archive.read_text(encoding="utf-8", errors="replace")
                if archive.exists() else None)
    new_archive, new_state, _ = _plan(lines, existing, campaign)
    camp = state.parent
    rows = {}
    for n in ROW_FILES:
        if (camp / n).exists():
            try:
                rows[camp / n] = read_text(camp / n)
            except (OSError, TextDecodeError) as e:
                _warn([f"{n}: not tagged, since it can't be read ({e})"])
    archive_text = new_archive if new_archive is not None else existing
    tags, _ = _tag_plan(rows, archive_text)
    npcs = camp / "npcs.md"
    if archive_text is not None and npcs in rows:
        _warn(_alias_hints(tags.get(npcs, rows[npcs]), _session_texts(archive_text)))
    if new_archive is not None or new_state != "".join(lines) or tags:
        print("needs-migration")
        return 1
    print("migrated")
    return 0


def cmd_migrate(campaign: str, assume_yes: bool, turn_on: bool = False) -> int:
    """Move the archive out of state.md. Runs only with `cold_archive: on`,
    or with turn_on (`--on`), which also writes the flag."""
    read = _read(campaign)
    if isinstance(read, int):
        return read
    state, archive, lines, existing, rows, skipped = read
    _warn(skipped)
    was_on = _cold_archive_on(lines)
    if not (was_on or turn_on):
        print("[migrate_continuity_archive] cold_archive is off: nothing moved. "
              "Turn it on with --on.")
        return 0
    new_archive, new_state, doubled = _plan(lines, existing, campaign)
    if not was_on:
        # The flag goes in the same write as the moved section, so state.md
        # never says on while still holding the archive, or the reverse.
        new_state = _with_flag(new_state, "on")
    tags, tag_warnings = _tag_plan(rows, new_archive if new_archive is not None else existing)
    if new_archive is None and new_state == "".join(lines) and not tags:
        print("[migrate_continuity_archive] Nothing to move.")
        _warn(tag_warnings)
        return 0
    suffix = "last" if was_on else "<timestamp>"
    if not assume_yes and not _confirm(
            f"\nCampaign '{campaign}': "
            f"{'turn on cold_archive' if not was_on else 'cold_archive is on'}.\n"
            f"  Action: move the Continuity Archive word for word to {archive}"
            f"{' (merged into the existing file)' if existing is not None else ''},\n"
            f"          leaving a pointer and one heading per session in state.md"
            + (f";\n          update the archive tags in {', '.join(sorted(p.name for p in tags))}"
               if tags else "") + ".\n"
            f"  Backup: {_backup_names(['state.md'] + sorted(p.name for p in tags), suffix)}\n"):
        return 3

    # Turning the flag on keeps dated backups; a save's move keeps one rolling copy.
    stamp = None if was_on else datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = archive_bak = None
    row_baks: list[Path] = []
    try:
        bak = _backup(state, stamp)
        if new_archive is not None:
            archive_bak = _backup(archive, stamp) if existing is not None else None
            # The archive is written first: if the run stops before state.md is
            # rewritten, a re-run finds the entries already in the file and skips them.
            archive.write_text(new_archive, encoding="utf-8")
        # newline="" writes the endings exactly as they are in `lines`.
        state.write_text(new_state, encoding="utf-8", newline="")
        for path, text in tags.items():
            row_baks.append(_backup(path, stamp))
            path.write_text(text, encoding="utf-8", newline="")
    except OSError as e:
        return _write_failed(e, bak, archive_bak, *row_baks)

    if not was_on:
        print("[migrate_continuity_archive] cold_archive: on")
    if tags:
        print(f"[migrate_continuity_archive] Archive tags updated in "
              f"{', '.join(sorted(p.name for p in tags))}")
    if new_archive is not None:
        print(f"[migrate_continuity_archive] OK — moved to {archive}")
    print(f"  Backup: {bak}\n"
          f"  Revert: cp '{bak}' '{state}'")
    if archive_bak is not None:
        print(f"  Archive backup: {archive_bak}")
    _warn_doubled(doubled, ARCHIVE_FILE)
    _warn(tag_warnings)
    return 0


def cmd_off(campaign: str, assume_yes: bool) -> int:
    """Turn cold_archive off: put the archive back under `state.md →
    ## Continuity Archive`, where load reads it, and write the flag off.

    The file leaves the campaign as its own backup, so nothing is deleted and
    there are never two homes for the same entries. Entries written to
    state.md since the last move are kept and merged in session order.
    """
    read = _read(campaign)
    if isinstance(read, int):
        return read
    state, archive, lines, existing, rows, skipped = read
    _warn(skipped)
    if not _cold_archive_on(lines) and existing is None:
        print("[migrate_continuity_archive] cold_archive is already off: nothing to do.")
        return 0
    # The tags point into the file; with the archive back in state.md they go.
    untagged = {path: _untagged(path.name, text) for path, text in rows.items()}
    untagged = {path: text for path, text in untagged.items() if text != rows[path]}
    changed = ["state.md"] + sorted(p.name for p in untagged)
    if not assume_yes and not _confirm(
            f"\nCampaign '{campaign}': turn off cold_archive.\n"
            f"  Action: move the entries in {archive} back to state.md → ## Continuity Archive,\n"
            f"          where /dm:dnd load reads them again"
            + (f";\n          remove the archive tags in {', '.join(changed[1:])}" if untagged else "")
            + ".\n"
            f"  Backup: {_backup_names(changed + ([ARCHIVE_FILE] if existing is not None else []), '<timestamp>')}\n"):
        return 3

    spans = _find_sections(lines)
    leftover = [line.rstrip("\r\n")
                for line in _to_move(lines, spans, _index_rows(lines, spans, existing))]
    from_file = _file_body(existing, campaign) if existing is not None else []
    merged, doubled = _merge("\n".join(leftover), from_file)
    body = merged.rstrip("\n").split("\n") if merged.strip() else []
    new_state = _with_flag(_state_with_section(lines, spans, body), "off")

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = archive_bak = None
    row_baks: list[Path] = []
    try:
        bak = _backup(state, stamp)
        # newline="" writes the endings exactly as they are in `lines`.
        state.write_text(new_state, encoding="utf-8", newline="")
        for path, text in untagged.items():
            row_baks.append(_backup(path, stamp))
            path.write_text(text, encoding="utf-8", newline="")
        # The file goes last: if the run stops before this, a re-run finds
        # its entries already in state.md and does not add them twice.
        if existing is not None:
            archive_bak = _backup_path(archive, stamp)
            archive.replace(archive_bak)
    except OSError as e:
        return _write_failed(e, bak, archive_bak, *row_baks)

    print(f"[migrate_continuity_archive] cold_archive: off — the archive is back in {state}\n"
          f"  Backup: {bak}")
    if archive_bak is not None:
        print(f"  {ARCHIVE_FILE} kept as: {archive_bak}")
    _warn_doubled(doubled, "state.md")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("campaign", help="Campaign name (directory under campaigns root)")
    p.add_argument("--check", action="store_true",
                   help="Exit 0=off or nothing to do, 1=entries to move, a stale index or "
                        "stale tags, 2=no state.md. Also names untagged NPC rows whose role "
                        "an entry uses. No write.")
    p.add_argument("--yes", action="store_true",
                   help="Skip the confirmation prompt.")
    toggle = p.add_mutually_exclusive_group()
    toggle.add_argument("--on", action="store_true",
                        help="Turn cold_archive on: write the flag and move the archive.")
    toggle.add_argument("--off", action="store_true",
                        help="Turn cold_archive off: move the archive back into state.md.")
    args = p.parse_args(argv)
    if args.check:
        return cmd_check(args.campaign)
    if args.off:
        return cmd_off(args.campaign, args.yes)
    return cmd_migrate(args.campaign, args.yes, turn_on=args.on)


if __name__ == "__main__":
    sys.exit(main())
