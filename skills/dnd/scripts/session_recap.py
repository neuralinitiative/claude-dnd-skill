"""
session_recap.py — deterministic state-diff between two character snapshots.

Ported from the Neural Initiative engine's recap module, re-implemented in the
skill's idiom (plain Python + JSON + markdown character sheets, no Pydantic).

Why this exists (zero LLM):
  - Recaps are the #1 thing an LLM hallucinates — wrong HP, dropped facts,
    invented events. State diffs are pure data; the model should never compute
    them.
  - Replacing "tell me what happened to the party last session" with a
    precomputed one-paragraph summary saves a few hundred tokens at every
    `/dm:dnd load`.

What it snapshots, per character:
  HP (current/max/temp), level, hit dice remaining, death saves,
  conditions, concentration, exhaustion, inspiration, spell slots expended.

Sources:
  - character sheet markdown at `<campaign>/characters/<name>.md` (canonical
    persisted state — HP, level, slots, hit dice, death saves)
  - the campaign's `tracker.json` (live runtime state — conditions,
    concentration) is merged in when present, so a snapshot reflects the
    in-encounter picture too.

CLI:
  python3 session_recap.py snapshot --campaign NAME [--out FILE]
      Snapshot the party now. Default out: <campaign>/.recap/snapshot-<ts>.json
      and also updates <campaign>/.recap/last.json.

  python3 session_recap.py diff --campaign NAME [--before FILE] [--after FILE]
      Diff two snapshots into a plain-English summary. With no --before, uses
      the previous snapshot (<campaign>/.recap/prev.json); with no --after,
      snapshots the current state on the fly. Prints a summary line suitable to
      inject at session load.

  python3 session_recap.py diff-files A.json B.json
      Diff two snapshot files directly (no campaign needed).
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
import time

try:
    from paths import find_campaign
except ImportError:  # pragma: no cover - allow standalone import
    find_campaign = None  # type: ignore


# 5e SRD conditions, for normalizing condition tokens parsed from sheets.
_SRD_CONDITIONS = {
    "blinded", "charmed", "deafened", "exhausted", "frightened", "grappled",
    "incapacitated", "invisible", "paralyzed", "petrified", "poisoned",
    "prone", "restrained", "stunned", "unconscious",
}


# ── character-sheet parsing ──────────────────────────────────────────────────


def _first(pattern: str, text: str, flags: int = re.IGNORECASE):
    m = re.search(pattern, text, flags)
    return m if m else None


def parse_character_sheet(text: str) -> dict:
    """Parse a character-sheet markdown file into a snapshot dict.

    Tolerant of partially-filled sheets — missing fields default sensibly so a
    half-finished sheet still diffs cleanly. Returns:
      {name, level, current_hp, max_hp, temp_hp, hit_dice_remaining,
       death_saves: {successes, failures}, exhaustion, inspiration,
       concentration, conditions: [], spell_slots_expended: {level: n}}
    plus what `sync_display.py` checks a display card against:
      {xp: {current, next}, hit_dice_max: {die: n},
       spell_slots: {level: {used, max}}, spell_slot_labels_unread: [label],
       coin, resources: [{name, used, max}]}
    `xp`, `coin` and `resources`, and `inspiration`, are None when the sheet
    doesn't record them, so the sync leaves those values alone. A slot level
    or counter whose cell can't be read carries {"unreadable": {column, text}}
    instead of its counts. Slot levels are "1" to "9", and "pact" for a
    warlock's Pact Magic row ({used, max, label}, and level when the row
    names one); a row whose label names no level is skipped and listed in
    spell_slot_labels_unread.
    """
    snap: dict = {
        "name": "",
        "level": None,
        "current_hp": None,
        "max_hp": None,
        "temp_hp": 0,
        "xp": None,
        "hit_dice_remaining": {},
        "hit_dice_max": {},
        "death_saves": {"successes": 0, "failures": 0},
        "exhaustion": 0,
        "inspiration": None,   # None: the sheet has no Inspiration line
        "concentration": None,
        "conditions": [],
        "spell_slots_expended": {},
        "spell_slots": {},
        "spell_slot_labels_unread": [],
        "coin": None,
        "resources": None,
    }

    # Name: first H1.
    m = _first(r"^#\s+(.+?)\s*$", text, re.MULTILINE)
    if m:
        snap["name"] = m.group(1).strip().strip("<>")

    # Level: "**Level:** 3" anywhere (the Identity line packs several fields).
    m = _first(r"\*\*Level:\*\*\s*([0-9]+)", text)
    if m:
        snap["level"] = int(m.group(1))

    # HP: "**HP:** 18 / 30" — current / max.
    m = _first(r"\*\*HP:\*\*\s*([0-9]+)\s*/\s*([0-9]+)", text)
    if m:
        snap["current_hp"] = int(m.group(1))
        snap["max_hp"] = int(m.group(2))

    # Temp HP: "**Temp HP:** 5"
    m = _first(r"\*\*Temp HP:\*\*\s*([0-9]+)", text)
    if m:
        snap["temp_hp"] = int(m.group(1))

    # XP: "**XP:** 220 / 300" — current / next level. A fresh sheet's
    # "**XP:** / 300" has no current value, so it stays None.
    m = _first(r"\*\*XP:\*\*\s*([0-9]+)\s*/\s*([0-9]+)", text)
    if m:
        snap["xp"] = {"current": int(m.group(1)), "next": int(m.group(2))}

    # Hit Dice: "**Hit Dice:** 3d8 (remaining: 2)"
    m = _first(r"\*\*Hit Dice:\*\*\s*([0-9]+)d([0-9]+)\s*\(remaining:\s*([0-9]+)\)",
               text)
    if m:
        die = f"d{m.group(2)}"
        snap["hit_dice_remaining"][die] = int(m.group(3))
        snap["hit_dice_max"][die] = int(m.group(1))

    # Death Saves: "**Death Saves:** Successes: 1 | Failures: 2"
    m = _first(r"Successes:\s*([0-9]+)\s*\|\s*Failures:\s*([0-9]+)", text)
    if m:
        snap["death_saves"] = {
            "successes": int(m.group(1)),
            "failures": int(m.group(2)),
        }

    # Exhaustion: "**Exhaustion:** 2" (optional field).
    m = _first(r"\*\*Exhaustion:\*\*\s*([0-9]+)", text)
    if m:
        snap["exhaustion"] = int(m.group(1))

    # Inspiration: "**Inspiration:** yes/no/1/0" (optional field).
    m = _first(r"\*\*Inspiration:\*\*\s*(yes|no|true|false|1|0|✓|—)", text)
    if m:
        snap["inspiration"] = m.group(1).lower() in {"yes", "true", "1", "✓"}

    # Conditions: "**Conditions:** poisoned, prone" (optional inline field).
    m = _first(r"\*\*Conditions:\*\*\s*(.+)$", text, re.IGNORECASE | re.MULTILINE)
    if m:
        snap["conditions"] = _parse_conditions(m.group(1))

    # Concentration: "**Concentration:** Bless" (optional field).
    m = _first(r"\*\*Concentration:\*\*\s*(.+)$", text, re.IGNORECASE | re.MULTILINE)
    if m:
        val = m.group(1).strip()
        if val and val.lower() not in {"none", "—", "-", "n/a"}:
            snap["concentration"] = val

    # Coin: "**Coin:** 14 gp 5 sp", kept as written. Sheets made before the
    # template named it Coin call it "**Currency:**".
    m = _first(r"\*\*(?:Coin|Currency):\*\*[ \t]*(.*?)[ \t]*$", text,
               re.IGNORECASE | re.MULTILINE)
    if m and m.group(1) not in {"", "—", "-"}:
        snap["coin"] = m.group(1)

    # Spell slots: the "## Spell Slots" table — Level | Total | Used rows.
    snap["spell_slots_expended"].update(_parse_spell_slots(text))
    snap["spell_slots"] = _parse_spell_slot_totals(text)
    snap["spell_slot_labels_unread"] = [label for lvl, _, total, _, label in _spell_slot_rows(text)
                                        if lvl is None and total]
    snap["resources"] = _parse_resources(text)

    return snap


_ORDINAL_WORDS = {"first": "1", "second": "2", "third": "3", "fourth": "4", "fifth": "5",
                  "sixth": "6", "seventh": "7", "eighth": "8", "ninth": "9"}
_ONE_LEVEL = r"([1-9])(?:st|nd|rd|th)?|(" + "|".join(_ORDINAL_WORDS) + r")"


def _slot_level(label: str):
    """("3", None) for a row labelled "3rd", "3rd level", "Level 3" or "3";
    ("pact", "3" or None) for a warlock's Pact Magic row ("Pact", "Pact
    (3rd)", "Warlock 3rd"); None for a label that names no level."""
    words = " ".join(re.sub(r"[-,()]", " ", label.lower()).split())
    pact = re.fullmatch(r"(?:pact(?: magic)?|warlock)(?: slots?)?(.*)", words)
    if pact:
        m = re.search(rf"\b(?:{_ONE_LEVEL})\b", pact.group(1))
        return "pact", (m.group(1) or _ORDINAL_WORDS[m.group(2)]) if m else None
    m = re.fullmatch(rf"(?:level|lvl\.?) ([1-9])|(?:{_ONE_LEVEL})(?: level| lvl\.?)?", words)
    if not m:
        return None
    return m.group(1) or m.group(2) or _ORDINAL_WORDS[m.group(3)], None


def _spell_slot_rows(text: str):
    """Yield (level, pact_level, total_cell, used_cell, label) for each row
    of the Spell Slots table — Level | Total | Used. level is "1" to "9",
    "pact" (pact_level is the level a Pact row names, if any), or None for a
    label that names no level."""
    section = _first(r"##\s*Spell Slots.*?(?=\n##\s|\Z)", text,
                     re.IGNORECASE | re.DOTALL)
    if not section:
        return
    body = section.group(0)
    for row in re.finditer(r"^\|\s*([^|]+?)\s*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|",
                           body, re.MULTILINE):
        label = row.group(1).strip()
        total, used = row.group(2).strip(), row.group(3).strip()
        if (set(label) <= {"-", ":", " "} or total.lower() in {"total", "max", "slots"}
                or label.lower() in {"level", "slot level", "spell level", "lvl"}):
            continue                       # the header and the rule under it
        lvl, pact_level = _slot_level(label) or (None, None)
        yield lvl, pact_level, total, used, label


def _parse_spell_slots(text: str) -> dict:
    """Parse the Spell Slots table into {slot_level_str: used_count}.

    Only records levels with a non-zero, numeric Used cell.
    """
    out: dict = {}
    for lvl, _pact, _total, used_raw, _label in _spell_slot_rows(text):
        if lvl is None:
            continue
        try:
            used = int(used_raw)
        except ValueError:
            continue
        if used:
            out[lvl] = used
    return out


def _parse_spell_slot_totals(text: str) -> dict:
    """Parse the Spell Slots table into {slot_level_str: {"used", "max"}},
    the shape the display's card takes.

    Records every level with a non-zero Total; a blank Used is 0, and a blank
    Total means no slots. A level with a cell that isn't a number is
    {"unreadable": {"column", "text"}}: its slots are unknown, not none.
    Pact slots go under "pact", with the row's label and the level it names,
    if any; a row whose label names no level is left out.
    """
    out: dict = {}
    for lvl, pact_level, total_raw, used_raw, label in _spell_slot_rows(text):
        if not total_raw or lvl is None:
            continue
        if not _is_count(total_raw):
            out[lvl] = {"unreadable": {"column": "Total", "text": total_raw}}
        elif used_raw and not _is_count(used_raw):
            out[lvl] = {"unreadable": {"column": "Used", "text": used_raw}}
        elif int(total_raw):
            out[lvl] = {"used": int(used_raw or 0), "max": int(total_raw)}
        else:
            continue
        if lvl == "pact":
            out[lvl]["label"] = label
        if pact_level:
            out[lvl]["level"] = pact_level
    return out


def _is_count(raw: str) -> bool:
    """A cell holding a plain count: ASCII digits only ("²" passes isdigit()
    but not int())."""
    return raw.isascii() and raw.isdigit()


_RESOURCE_COLUMNS = {
    "name": {"name", "resource", "feature"},
    "used": {"used", "spent", "expended"},
    "left": {"left", "remaining", "current", "uses left"},
    "max": {"max", "maximum", "total"},
}


def _parse_resources(text: str):
    """Parse the "## Resources" table into [{"name", "used", "max"}], for
    class-feature uses and other counters.

    Columns are found by their header (the template's Name | Used | Max; a
    Left or Remaining column counts uses left instead). A count may carry its
    maximum, "2/3" (two of three), in place of a Max column. A blank Used is
    none spent; a blank Left, or a count that isn't a number, is unknown:
    {"name", "max", "unreadable": {"column", "text"}}. Rows without a name or
    a maximum are skipped. None when the sheet has no Resources section or
    its table has no such columns.
    """
    section = _first(r"^##[ \t]*Resources[ \t]*(?:\([^)\n]*\))?[ \t]*$.*?(?=\n##\s|\Z)",
                     text, re.IGNORECASE | re.DOTALL | re.MULTILINE)
    if not section:
        return None
    rows = [[c.strip() for c in line.strip().strip("|").split("|")]
            for line in section.group(0).splitlines() if line.strip().startswith("|")]
    if not rows:
        return None
    col = {}
    for i, head in enumerate(h.lower() for h in rows[0]):
        for key, names in _RESOURCE_COLUMNS.items():
            if head in names:
                col.setdefault(key, i)
    if "name" not in col or not ({"used", "left"} & col.keys()):
        return None
    counted = "used" if "used" in col else "left"

    def cell(row, key):
        return row[col[key]] if col.get(key, len(row)) < len(row) else ""

    out = []
    for row in rows[1:]:
        name = cell(row, "name")
        if not name or set(name) <= set("-: "):
            continue                       # the rule under the header, an empty row
        raw = cell(row, counted)
        m = re.fullmatch(r"([0-9]+)\s*(?:/\s*([0-9]+))?", raw)
        if _is_count(cell(row, "max")):
            total = int(cell(row, "max"))
        elif m and m.group(2):
            total = int(m.group(2))
        else:
            continue                       # no maximum: not a counter
        if m:
            count = int(m.group(1))
        elif counted == "used" and not raw:
            count = 0                      # nothing spent yet
        else:
            out.append({"name": name, "max": total,
                        "unreadable": {"column": rows[0][col[counted]], "text": raw}})
            continue
        used = count if counted == "used" else total - count
        out.append({"name": name, "used": min(max(used, 0), total), "max": total})
    return out


def _parse_conditions(raw: str) -> list:
    """Split a comma/space list of conditions and normalize to lowercase."""
    tokens = re.split(r"[,/]| and ", raw)
    out = []
    for tok in tokens:
        c = tok.strip().lower().strip(".")
        if not c or c in {"none", "—", "-", "n/a"}:
            continue
        out.append(c)
    return out


# ── tracker.json merge (live runtime state) ──────────────────────────────────


def _merge_tracker(snap: dict, tracker: dict) -> None:
    """Overlay live conditions/concentration/death saves from tracker.json
    onto a sheet-derived snapshot, matched by lowercased name."""
    if not snap.get("name"):
        return
    key = snap["name"].lower()
    entry = tracker.get(key)
    if not entry:
        return
    conds = entry.get("conditions")
    if conds:
        merged = set(snap.get("conditions") or []) | {c.lower() for c in conds}
        snap["conditions"] = sorted(merged)
    if entry.get("concentration"):
        snap["concentration"] = entry["concentration"]
    ds = entry.get("death_saves")
    if ds:
        snap["death_saves"] = {
            "successes": ds.get("successes", 0),
            "failures": ds.get("failures", 0),
        }


# ── party snapshot ───────────────────────────────────────────────────────────


def snapshot_party(campaign_dir: pathlib.Path) -> dict:
    """Build a full-party snapshot from <campaign>/characters/*.md, merging any
    live tracker.json state. Returns {"taken": ts, "characters": {name: snap}}.
    """
    chars: dict = {}
    char_dir = campaign_dir / "characters"
    if char_dir.is_dir():
        for sheet in sorted(char_dir.glob("*.md")):
            snap = parse_character_sheet(sheet.read_text(encoding="utf-8"))
            if not snap.get("name"):
                snap["name"] = sheet.stem
            chars[snap["name"]] = snap

    tracker_path = campaign_dir / "tracker.json"
    if tracker_path.exists():
        try:
            tracker = json.loads(tracker_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            tracker = {}
        for snap in chars.values():
            _merge_tracker(snap, tracker)

    return {"taken": int(time.time()), "characters": chars}


# ── diffing ──────────────────────────────────────────────────────────────────


def diff_character(before: dict, after: dict) -> list:
    """Compute ordered list of change dicts between two character snapshots.

    Each change: {"character", "kind", "before", "after", "detail"}.
    """
    name = after.get("name") or before.get("name") or "?"
    out: list = []

    def add(kind, b, a, detail=""):
        out.append({"character": name, "kind": kind, "before": b,
                    "after": a, "detail": detail})

    if before.get("current_hp") != after.get("current_hp"):
        add("hp", before.get("current_hp"), after.get("current_hp"))
    if before.get("max_hp") != after.get("max_hp"):
        add("max_hp", before.get("max_hp"), after.get("max_hp"))
    if (before.get("temp_hp") or 0) != (after.get("temp_hp") or 0):
        add("temp_hp", before.get("temp_hp") or 0, after.get("temp_hp") or 0)
    if before.get("level") != after.get("level"):
        add("level", before.get("level"), after.get("level"))
    if (before.get("exhaustion") or 0) != (after.get("exhaustion") or 0):
        add("exhaustion", before.get("exhaustion") or 0,
            after.get("exhaustion") or 0)
    if bool(before.get("inspiration")) != bool(after.get("inspiration")):
        add("inspiration", bool(before.get("inspiration")),
            bool(after.get("inspiration")))
    if before.get("concentration") != after.get("concentration"):
        add("concentration", before.get("concentration"),
            after.get("concentration"))

    before_conds = set(before.get("conditions") or [])
    after_conds = set(after.get("conditions") or [])
    for c in sorted(after_conds - before_conds):
        add("condition_added", None, c)
    for c in sorted(before_conds - after_conds):
        add("condition_removed", c, None)

    bslots = before.get("spell_slots_expended") or {}
    aslots = after.get("spell_slots_expended") or {}
    for lvl in sorted(set(bslots) | set(aslots), key=lambda x: str(x)):
        b = bslots.get(lvl, 0)
        a = aslots.get(lvl, 0)
        if b != a:
            add("spell_slot", b, a, detail=f"level {lvl}")

    bhd = before.get("hit_dice_remaining") or {}
    ahd = after.get("hit_dice_remaining") or {}
    for die in sorted(set(bhd) | set(ahd)):
        b = bhd.get(die, 0)
        a = ahd.get(die, 0)
        if b != a:
            add("hit_die", b, a, detail=die)

    bds = before.get("death_saves") or {}
    ads = after.get("death_saves") or {}
    if bds.get("successes", 0) != ads.get("successes", 0):
        add("death_save_success", bds.get("successes", 0),
            ads.get("successes", 0))
    if bds.get("failures", 0) != ads.get("failures", 0):
        add("death_save_failure", bds.get("failures", 0),
            ads.get("failures", 0))

    return out


def diff_party(before: dict, after: dict) -> list:
    """Diff two party snapshots (matched by character name). Characters present
    on only one side yield no diff — joins/leaves are tracked elsewhere."""
    bchars = before.get("characters", {})
    achars = after.get("characters", {})
    changes: list = []
    for name in sorted(bchars.keys() & achars.keys()):
        changes.extend(diff_character(bchars[name], achars[name]))
    return changes


# ── plain-English rendering ──────────────────────────────────────────────────


def _phrase(c: dict) -> str:
    kind = c["kind"]
    b, a, detail = c["before"], c["after"], c.get("detail", "")
    if kind == "hp":
        if b is None or a is None:
            return f"HP now {a}"
        delta = int(a) - int(b)
        if delta < 0:
            return f"took {abs(delta)} damage ({b}→{a} HP)"
        if delta > 0:
            return f"healed {delta} HP ({b}→{a})"
    if kind == "max_hp":
        return f"max HP {b}→{a}"
    if kind == "temp_hp":
        return f"temp HP {b}→{a}"
    if kind == "level":
        return f"levelled up to {a}"
    if kind == "exhaustion":
        delta = int(a) - int(b)
        if delta > 0:
            return f"gained {delta} exhaustion (now {a})"
        return f"recovered exhaustion (now {a})"
    if kind == "inspiration":
        return "gained Inspiration" if a else "spent Inspiration"
    if kind == "concentration":
        if a:
            return f"concentrating on {a}"
        return f"dropped concentration on {b}"
    if kind == "condition_added":
        return f"gained {a.capitalize()}"
    if kind == "condition_removed":
        return f"no longer {b.capitalize()}"
    if kind == "spell_slot":
        delta = int(a) - int(b)
        if delta > 0:
            return f"spent {delta} {detail} slot{'s' if delta != 1 else ''}"
        return f"recovered {abs(delta)} {detail} slot{'s' if abs(delta) != 1 else ''}"
    if kind == "hit_die":
        delta = int(a) - int(b)
        if delta < 0:
            return f"spent {abs(delta)} {detail} hit die"
        return f"recovered {delta} {detail} hit die"
    if kind == "death_save_success":
        return f"death-save successes {b}→{a}"
    if kind == "death_save_failure":
        return f"death-save failures {b}→{a}"
    return ""


def render_summary(changes: list) -> str:
    """One-paragraph plain-English summary, grouped by character. Empty string
    if nothing changed."""
    if not changes:
        return ""
    by_char: dict = {}
    for c in changes:
        by_char.setdefault(c["character"], []).append(c)
    lines = []
    for char, ch_list in by_char.items():
        phrases = [p for p in (_phrase(c) for c in ch_list) if p]
        if phrases:
            lines.append(f"{char}: {'; '.join(phrases)}.")
    return " ".join(lines)


# ── CLI ──────────────────────────────────────────────────────────────────────


def _recap_dir(campaign_dir: pathlib.Path) -> pathlib.Path:
    d = campaign_dir / ".recap"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _resolve_campaign(name: str) -> pathlib.Path:
    if find_campaign is None:
        raise RuntimeError("paths.find_campaign unavailable; run from skill scripts dir")
    return find_campaign(name)


def cmd_snapshot(args) -> int:
    campaign_dir = _resolve_campaign(args.campaign)
    snap = snapshot_party(campaign_dir)
    out_text = json.dumps(snap, indent=2, ensure_ascii=False)

    rdir = _recap_dir(campaign_dir)
    # Roll last → prev so a later `diff` can compare against the prior snapshot.
    last = rdir / "last.json"
    if last.exists():
        (rdir / "prev.json").write_text(last.read_text(encoding="utf-8"),
                                        encoding="utf-8")
    last.write_text(out_text, encoding="utf-8")
    ts_path = rdir / f"snapshot-{snap['taken']}.json"
    ts_path.write_text(out_text, encoding="utf-8")

    out = args.out
    if out:
        pathlib.Path(out).expanduser().write_text(out_text, encoding="utf-8")
    print(f"# snapshot of {len(snap['characters'])} characters "
          f"→ {ts_path}", file=sys.stderr)
    if args.print:
        print(out_text)
    return 0


def cmd_diff(args) -> int:
    campaign_dir = _resolve_campaign(args.campaign)
    rdir = _recap_dir(campaign_dir)

    last = rdir / "last.json"

    if args.before:
        before = json.loads(pathlib.Path(args.before).expanduser().read_text(encoding="utf-8"))
    else:
        if not last.exists():
            print("# no prior snapshot to diff against; run `snapshot` first",
                  file=sys.stderr)
            return 0
        before = json.loads(last.read_text(encoding="utf-8"))

    live = not args.after
    if args.after:
        after = json.loads(pathlib.Path(args.after).expanduser().read_text(encoding="utf-8"))
    else:
        after = snapshot_party(campaign_dir)

    changes = diff_party(before, after)
    summary = render_summary(changes)
    if args.json:
        print(json.dumps({"changes": changes, "summary": summary},
                         indent=2, ensure_ascii=False))
    else:
        print(summary if summary else "# no state changes since last snapshot")

    # Advance the baseline so consecutive `diff` calls chain turn-to-turn:
    # the live snapshot we just compared becomes the next diff's "before".
    # Skipped for ad-hoc diffs (--before/--after overrides) and under --no-roll.
    if live and not args.before and not getattr(args, "no_roll", False):
        if last.exists():
            (rdir / "prev.json").write_text(last.read_text(encoding="utf-8"),
                                            encoding="utf-8")
        last.write_text(json.dumps(after, indent=2, ensure_ascii=False),
                        encoding="utf-8")
    return 0


def cmd_diff_files(args) -> int:
    before = json.loads(pathlib.Path(args.before).expanduser().read_text(encoding="utf-8"))
    after = json.loads(pathlib.Path(args.after).expanduser().read_text(encoding="utf-8"))
    changes = diff_party(before, after)
    summary = render_summary(changes)
    if args.json:
        print(json.dumps({"changes": changes, "summary": summary},
                         indent=2, ensure_ascii=False))
    else:
        print(summary if summary else "# no state changes")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(prog="session_recap", description=__doc__.split("\n", 2)[1])
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("snapshot", help="snapshot the party's current state")
    sp.add_argument("--campaign", required=True)
    sp.add_argument("--out", help="also write the snapshot JSON to this path")
    sp.add_argument("--print", action="store_true", help="print snapshot to stdout")
    sp.set_defaults(func=cmd_snapshot)

    sp = sub.add_parser("diff", help="diff against the last snapshot and print a summary")
    sp.add_argument("--campaign", required=True)
    sp.add_argument("--before", help="explicit before-snapshot file (default: prev/last)")
    sp.add_argument("--after", help="explicit after-snapshot file (default: snapshot now)")
    sp.add_argument("--json", action="store_true", help="emit structured changes + summary")
    sp.add_argument("--no-roll", action="store_true",
                    help="don't advance the baseline (compare again next time against the same snapshot)")
    sp.set_defaults(func=cmd_diff)

    sp = sub.add_parser("diff-files", help="diff two snapshot files directly")
    sp.add_argument("before")
    sp.add_argument("after")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_diff_files)

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
