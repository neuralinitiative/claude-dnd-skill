"""
name_registry.py — persistent cache of every character name ever used
across all campaigns under this account.

Storage: <DND_CAMPAIGN_ROOT>/.name_registry.json (defaults to
~/.claude/dnd/.name_registry.json).

Purpose:
    1. Detect duplicate-name proposals at /dnd new, /dnd character new,
       /dnd npc <new> time (consumed by Piece 2 — uniqueness check).
    2. Power the random-name path of /dnd npc rename (Piece 3) — never
       pick a name already in the registry.
    3. Auditable footprint of who's been used where.

Schema per entry (keyed by slug):
    {
        "name": "Aldric Voss",
        "slug": "aldric_voss",
        "type": "npc" | "pc",
        "first_campaign": "campaign-name",
        "first_session": 1,
        "first_used": "YYYY-MM-DD",
        "currently_active_in": ["campaign-1", "campaign-2"],
        "retired_from": [
            {"campaign": "campaign-name", "replaced_by": "new_slug",
             "date": "YYYY-MM-DD"}
        ]
    }

CLI:
    python3 name_registry.py rebuild           # scan all campaigns
    python3 name_registry.py list [--campaign C] [--type npc|pc]
    python3 name_registry.py lookup <name>     # case-insensitive
    python3 name_registry.py add --name N --type T --campaign C --session N
    python3 name_registry.py retire --name N --campaign C [--replaced-by NEW]
    python3 name_registry.py clashes [--campaign C]   # NPCs sharing a PC's first name
"""
from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import re
import sys
import unicodedata

from paths import campaigns_dir, characters_dir, _root
from utf8io import read_text, TextDecodeError
from script_ranges import NO_DELIMITER_SCRIPT

# Windows UTF-8 fix: default piped stdout is cp936/GBK, which mangles Chinese
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass


def _registry_path() -> pathlib.Path:
    return _root() / ".name_registry.json"


def _today() -> str:
    return datetime.date.today().isoformat()


def _name_char(ch: str) -> bool:
    """A letter, a combining mark or a digit, in any script. Marks count:
    Devanagari and Thai vowel signs are marks, and dropping them changes the
    name (किरण, Kiran, would become करण, Karan)."""
    return unicodedata.category(ch)[0] in "LMN"


def _lower(text: str) -> str:
    """str.lower(), which keeps a Greek final sigma (ΣΟΦΙΑΣ -> σοφιας),
    without the one mark lowering adds: "İ" lowers to "i" plus a combining
    dot, which would otherwise end up in the slug."""
    return text.replace("\u0130", "i").lower()


def slug(name: str) -> str:
    """Lowercase, snake_case slug. Drop punctuation; collapse whitespace.

    Strips parenthetical content first so 'Vedra Ceth (V.C.)' and
    'Vedra Ceth' produce the same slug. Strips trailing/leading whitespace.
    """
    s = name.strip().lower()
    s = re.sub(r"\s*\([^)]*\)\s*", " ", s)  # drop parenthetical asides
    s = re.sub(r"[^\w\s]", "", s)            # drop remaining punctuation
    s = re.sub(r"\s+", "_", s).strip("_")    # collapse whitespace to _
    return s


def _snake_slug(name: str) -> str:
    """slug() that keeps combining marks (and normalizes to NFC): the file
    lookup's own snake form, so a name such as किरण keeps its vowel sign.
    slug() itself stays as it is: it keys the name registry."""
    s = _lower(unicodedata.normalize("NFC", name).strip())
    s = re.sub(r"\s*\([^)]*\)\s*", " ", s)
    s = "".join(ch for ch in s if _name_char(ch) or ch.isspace() or ch == "_")
    return re.sub(r"\s+", "_", s).strip("_")


def _given_name(name: str) -> str:
    """The name as given, kept to letters, marks and digits in any script,
    spaces, "_" and "-": nothing that can form a path (no separator, no dot)."""
    name = unicodedata.normalize("NFC", name)
    return "".join(ch for ch in name if _name_char(ch) or ch in " _-").strip()[:50]


def hyphen_slug(name: str) -> str:
    """Lowercase, hyphenated slug that keeps letters in any script:
    "Ann Lee" -> ann-lee, "Zoë Hart" -> zoë-hart, "İpek" -> ipek. The form
    the DM is told to give a player's notes file (journal/<slug>-notes.md)."""
    s = "".join(ch if _name_char(ch) else "-" for ch in _lower(_given_name(name)))
    return re.sub(r"-+", "-", s).strip("-")


def file_stems(name: str) -> list[str]:
    """File-name stems a character's own files may go by, in lookup order.

    A character file (characters/<stem>.md) or notes file
    (journal/<stem>-notes.md) is asked for by display name ("Ann Lee") but is
    often saved under a slug. The stems are the name as given ("Ann Lee"),
    its hyphen slug (ann-lee) and its snake slug (ann_lee), all keeping
    letters and combining marks in any script, so "Zoë Hart" never turns
    into another character's "Zo Hart", nor Kiran (किरण) into Karan (करण).
    For a name without marks the snake slug is slug(), the name
    npc_rename.py --type pc gives a sheet. None of the stems can hold a path
    separator or a dot. Returns [] for a name with nothing usable in it.
    """
    given = _given_name(name)
    if not given:
        return []
    stems = []
    for s in (given, hyphen_slug(name), _snake_slug(name[:100])):
        if s and s not in stems:
            stems.append(s)
    return stems


def _load() -> dict:
    p = _registry_path()
    if not p.exists():
        return {"version": 1, "updated": _today(), "entries": {}}
    try:
        # Lossless read: a GBK registry from the pre-sweep plugin decodes
        # cleanly and migrates on the next save; anything undecodable falls
        # back to the loud "starting fresh" path below.
        return json.loads(read_text(p))
    except (TextDecodeError, json.JSONDecodeError):
        sys.stderr.write(f"name_registry: {p} is corrupt; starting fresh\n")
        return {"version": 1, "updated": _today(), "entries": {}}


def _save(data: dict) -> None:
    data["updated"] = _today()
    p = _registry_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False),
                 encoding="utf-8")


# ── Scanners ──────────────────────────────────────────────────────────────

_NPCS_TABLE_ROW = re.compile(r"^\|\s*([^|]+?)\s*\|", re.MULTILINE)
_NPCS_FULL_HEADER = re.compile(r"^### \s*([^\n]+?)\s*$", re.MULTILINE)
_NPC_HEADER = re.compile(r"^## \s*([^\n]+?)\s*$", re.MULTILINE)
_CHARACTER_H1 = re.compile(r"^#\s+([^\n]+?)\s*$", re.MULTILINE)
_SESSION_COUNT = re.compile(r"\*\*Session count:\*\*\s*(\d+)")
_LAST_SESSION = re.compile(r"\*\*Last session:\*\*\s*(\d{4}-\d{2}-\d{2})")
_CREATED = re.compile(r"\*\*Created:\*\*\s*(\d{4}-\d{2}-\d{2})")


def _campaign_session_count(camp_dir: pathlib.Path) -> int:
    state = camp_dir / "state.md"
    if not state.exists():
        return 0
    m = _SESSION_COUNT.search(state.read_text(encoding="utf-8", errors="replace"))
    return int(m.group(1)) if m else 0


def _scan_campaign_npcs(camp_dir: pathlib.Path) -> list[str]:
    """Read npcs.md table column 1 + npcs-full.md ### headers; return names."""
    names: list[str] = []
    npcs = camp_dir / "npcs.md"
    if npcs.exists():
        for row in _NPCS_TABLE_ROW.finditer(npcs.read_text(encoding="utf-8", errors="replace")):
            cell = row.group(1).strip()
            # Skip header rows ("Name" / "名字") and divider rows ("---")
            if not cell or cell.lower() in {"name", "名字", "姓名"} or set(cell) <= {"-", " ", ":"}:
                continue
            names.append(cell)
    full = camp_dir / "npcs-full.md"
    if full.exists():
        for h in _NPCS_FULL_HEADER.finditer(full.read_text(encoding="utf-8", errors="replace")):
            names.append(h.group(1).strip())
        for h in _NPC_HEADER.finditer(full.read_text(encoding="utf-8", errors="replace")):
            names.append(h.group(1).strip())
    return names


def _scan_campaign_pcs(camp_dir: pathlib.Path) -> list[str]:
    """Read characters/*.md H1 line; return PC names."""
    pcs: list[str] = []
    char_dir = camp_dir / "characters"
    if not char_dir.exists():
        return pcs
    for f in sorted(char_dir.glob("*.md")):
        text = f.read_text(encoding="utf-8", errors="replace")
        m = _CHARACTER_H1.search(text)
        if m:
            pcs.append(m.group(1).strip())
    return pcs


def _scan_campaign_graph(camp_dir: pathlib.Path) -> list[tuple[str, str]]:
    """Read graph.json node names + types — returns [(name, type), ...]."""
    g = camp_dir / "graph.json"
    if not g.exists():
        return []
    try:
        data = json.loads(g.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return []
    out = []
    for node in data.get("nodes", []):
        name = node.get("name") or node.get("label")
        ntype = node.get("type", "npc")
        # Only collect npc/pc nodes — places/factions/threads aren't characters
        if name and ntype in {"npc", "pc"}:
            out.append((name, ntype))
    return out


# ── Operations ────────────────────────────────────────────────────────────

def _ensure_entry(entries: dict, name: str, ntype: str,
                  campaign: str, session: int) -> dict:
    s = slug(name)
    if s in entries:
        e = entries[s]
        # Update active list
        if campaign not in e.get("currently_active_in", []):
            e.setdefault("currently_active_in", []).append(campaign)
        return e
    entries[s] = {
        "name": name,
        "slug": s,
        "type": ntype,
        "first_campaign": campaign,
        "first_session": session,
        "first_used": _today(),
        "currently_active_in": [campaign],
        "retired_from": [],
    }
    return entries[s]


def rebuild() -> dict:
    """Walk every campaign and populate the registry from scratch.

    Existing retire-from history is preserved on a best-effort basis if
    the slug matches; otherwise rebuild starts fresh (use --keep-history
    to preserve all retire records — see CLI flag).
    """
    data = _load()
    old_entries = data.get("entries", {})
    new_entries: dict = {}

    cd = campaigns_dir()
    if not cd.exists():
        return {"campaigns": 0, "entries": 0}

    campaign_count = 0
    for camp in sorted(cd.iterdir()):
        if not camp.is_dir() or camp.name.startswith("."):
            continue
        if ".backup-" in camp.name:
            continue
        campaign_count += 1
        sess = _campaign_session_count(camp)

        for name in _scan_campaign_npcs(camp):
            _ensure_entry(new_entries, name, "npc", camp.name, sess)
        for name in _scan_campaign_pcs(camp):
            _ensure_entry(new_entries, name, "pc", camp.name, sess)
        for name, ntype in _scan_campaign_graph(camp):
            _ensure_entry(new_entries, name, ntype, camp.name, sess)

    # Preserve retire-from history from old registry where slug matches
    for s, old_e in old_entries.items():
        if s in new_entries and old_e.get("retired_from"):
            new_entries[s]["retired_from"] = old_e["retired_from"]

    data["entries"] = new_entries
    _save(data)
    return {"campaigns": campaign_count, "entries": len(new_entries)}


def add(name: str, ntype: str, campaign: str, session: int) -> dict:
    data = _load()
    entry = _ensure_entry(data["entries"], name, ntype, campaign, session)
    _save(data)
    return entry


def retire(name: str, campaign: str, replaced_by: str | None = None) -> dict | None:
    data = _load()
    s = slug(name)
    if s not in data["entries"]:
        return None
    e = data["entries"][s]
    e["currently_active_in"] = [c for c in e.get("currently_active_in", []) if c != campaign]
    e.setdefault("retired_from", []).append({
        "campaign": campaign,
        "replaced_by": slug(replaced_by) if replaced_by else None,
        "date": _today(),
    })
    _save(data)
    return e


def lookup(name: str) -> dict | None:
    data = _load()
    return data["entries"].get(slug(name))


def list_entries(campaign: str | None = None,
                 ntype: str | None = None,
                 source: str | None = None) -> list[dict]:
    data = _load()
    out = []
    for e in data["entries"].values():
        if campaign and campaign not in e.get("currently_active_in", []):
            continue
        if ntype and e.get("type") != ntype:
            continue
        if source and e.get("source", "canonical") != source:
            continue
        out.append(e)
    return sorted(out, key=lambda x: x["name"].lower())


def all_taken_slugs() -> set[str]:
    """Used by random-name path to exclude every name ever seen."""
    data = _load()
    return set(data["entries"].keys())


# ── First-name clashes with player characters ──────────────────────────────

#: Titles stripped before comparing first names, so "Lady Willa Torne" is
#: compared as "Willa". Lower-case, without the trailing full stop.
HONORIFICS = {
    "lady", "lord", "sir", "dame", "master", "mistress", "madam", "madame",
    "mr", "mrs", "ms", "miss", "dr", "doctor", "captain", "capt", "commander",
    "lieutenant", "sergeant", "general", "admiral", "father", "mother",
    "brother", "sister", "elder", "saint", "st", "king", "queen", "prince",
    "princess", "duke", "duchess", "baron", "baroness", "count", "countess",
    "old", "young", "high", "archmage", "magister", "maester",
}


def first_name(name: str) -> str | None:
    """The given name, honorifics stripped and casefolded; None if unknowable.

    A name written without spaces in a script that has no word delimiters
    (田中太郎, 李明) has no recoverable first-name boundary, so it is not
    compared rather than compared wrongly.
    """
    n = re.sub(r"\s*\([^)]*\)\s*", " ", name or "").strip()
    words = [w.strip(".,;:") for w in n.split()]
    words = [w for w in words if w]
    while len(words) > 1 and words[0].casefold() in HONORIFICS:
        words = words[1:]
    if not words:
        return None
    if len(words) == 1 and NO_DELIMITER_SCRIPT.search(words[0]) and len(words[0]) > 1:
        return None
    return words[0].casefold()


def first_name_clashes(name: str, campaign: str | None = None,
                       entries: dict | None = None) -> list[str]:
    """PC names that share `name`'s first name ("Lady Willa Torne" vs "Willa Finch").

    Two characters answering to the same name is the confusion a table notices
    first: the player hears their own name in an NPC's dialogue. An identical
    full name is the duplicate check's job; this is the near-miss it lets by.
    """
    fn = first_name(name)
    if not fn:
        return []
    entries = entries if entries is not None else _load().get("entries", {})
    out = []
    for e in entries.values():
        if e.get("type") != "pc" or slug(e["name"]) == slug(name):
            continue
        if campaign and campaign not in e.get("currently_active_in", []):
            continue
        if first_name(e["name"]) == fn:
            out.append(e["name"])
    return sorted(out)


def all_first_name_clashes(campaign: str | None = None) -> list[tuple[str, list[str]]]:
    """Every NPC entry whose first name matches a PC's: [(npc, [pcs])]."""
    entries = _load().get("entries", {})
    out = []
    for e in sorted(entries.values(), key=lambda x: x["name"].lower()):
        if e.get("type") != "npc":
            continue
        if campaign and campaign not in e.get("currently_active_in", []):
            continue
        pcs = first_name_clashes(e["name"], campaign, entries)
        if pcs:
            out.append((e["name"], pcs))
    return out


def check(name: str) -> dict:
    """Check whether a proposed name collides with the registry.

    Returns:
        {
            "name": str,                # the proposed name (as given)
            "is_duplicate": bool,
            "entry": dict | None,       # the existing entry if duplicate
            "severity": "none" | "warn" | "strict",
            "message": str,             # human-readable summary
        }

    Severity is read from `<DND_CAMPAIGN_ROOT>/.name_registry_config.json`
    (key `severity`); defaults to `"warn"`. `"none"` skips the check entirely
    (returns is_duplicate=False even when dup); `"warn"` reports but allows;
    `"strict"` reports and recommends abort.
    """
    cfg_path = _root() / ".name_registry_config.json"
    severity = "warn"
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            severity = cfg.get("severity", "warn")
        except (json.JSONDecodeError, OSError):
            pass

    if severity == "none":
        return {"name": name, "is_duplicate": False, "entry": None,
                "severity": severity, "message": "registry check disabled",
                "first_name_clash": []}

    clash = first_name_clashes(name)
    clash_msg = (f"; first name matches player character {', '.join(clash)}"
                 if clash else "")
    e = lookup(name)
    if not e:
        return {"name": name, "is_duplicate": False, "entry": None,
                "severity": severity, "first_name_clash": clash,
                "message": (f"'{name}' is unique{clash_msg}" if clash
                            else f"'{name}' is unique — safe to use")}

    where = ", ".join(e.get("currently_active_in", [])) or "(retired everywhere)"
    src = e.get("source", "canonical")
    msg = (f"'{name}' was first used in {e['first_campaign']} S{e['first_session']} "
           f"({src}); currently active in: {where}{clash_msg}")
    return {"name": name, "is_duplicate": True, "entry": e,
            "severity": severity, "message": msg, "first_name_clash": clash}


# ── Prose scan (--include-prose) ──────────────────────────────────────────

# Candidate proper nouns are runs of 2-3 capitalized words. This was
# `[A-Z][a-z]+`, which is ASCII-only: "Élodie Marchand", "Søren Halvik" and
# "Дмитрий Орлов" never matched, so the scan was blind to every accented,
# Cyrillic or Greek name. Words are now tokenised as Unicode letters and
# tested with str.isupper / str.islower.
_PROSE_WORD = re.compile(r"[^\W\d_]+(?:['’-][^\W\d_]+)*")


def _is_title_word(w: str) -> bool:
    return len(w) >= 2 and w[0].isupper() and w[1:].replace("'", "").replace(
        "’", "").replace("-", "").islower()


# Han, Kana and Hangul have no case, so capitalization finds nothing in them.
# A name there is found by the honorific that follows it: a run of two to four
# Han or Katakana characters directly before さん/様/殿/先生/くん/ちゃん/氏, or
# before 先生/小姐/大人/夫人/姑娘/公子, and a Hangul word before 씨/님. The run
# must be the WHOLE run of those characters -- 你看到李明先生 is not cut down to
# 李明, because nothing in unspaced Chinese says where the name starts, and a
# wrong cut invents a name.
_CJK_HONORIFIC_NAME = re.compile(
    r"(?<![\u3400-\u4dbf\u4e00-\u9fff\u30a0-\u30ff])"
    r"([\u3400-\u4dbf\u4e00-\u9fff\u30a0-\u30ff]{2,4})"
    r"(?:さん|様|さま|殿|先生|くん|君|ちゃん|氏|小姐|大人|夫人|姑娘|公子)")
_HANGUL_HONORIFIC_NAME = re.compile(r"(?<![\uac00-\ud7af])([\uac00-\ud7af]{2,4})(?:씨|님)")


def _prose_name_candidates(text: str) -> list[str]:
    """Runs of 2-3 capitalized words, plus honorific-marked CJK names.

    The cased-script half reproduces the old regex's grouping exactly -- a run
    of four capitalized words yields its first three -- with Unicode letters.
    """
    out: list[str] = []
    run: list = []          # match objects of consecutive capitalized words
    last_end = None

    def flush():
        i = 0
        while len(run) - i >= 2:
            take = run[i:i + 3]
            out.append(text[take[0].start():take[-1].end()])
            i += len(take)
        run.clear()

    for m in _PROSE_WORD.finditer(text):
        gap = text[last_end:m.start()] if last_end is not None else None
        contiguous = gap is not None and gap != "" and gap.strip() == ""
        if _is_title_word(m.group(0)):
            if run and not contiguous:
                flush()
            run.append(m)
        else:
            flush()
        last_end = m.end()
    flush()
    out.extend(m.group(1) for m in _CJK_HONORIFIC_NAME.finditer(text))
    out.extend(m.group(1) for m in _HANGUL_HONORIFIC_NAME.finditer(text))
    return out

# Bigram/trigram stopwords — common phrases that look like names but aren't.
# Add more as you encounter false positives.
_PROSE_STOP_PHRASES = {
    "Pale Court", "Muted Order", "Tithe Ledger", "Three Wells",
    "Marble Stairs", "Ennis Lane", "Coffin Lane", "Carver Lane",
    "Tannerway Lane", "Felk Lane", "Wick Lane", "Maret Street",
    "Coppergate Letter", "Speak with Dead", "Detect Magic",
    "Fog Cloud", "Wild Shape", "Hand of the Tower", "Bell and Hardrock",
    "Sand Bell", "Hit Dice", "Long Rest", "Short Rest",
    "Day Six", "Day Seven", "Day Eight", "Lower Archive",
    "Highward District", "Pillar Quarter", "Ledger Quarter",
    "Veiled Stair", "Rennick Family", "Greengate", "Veldrath",
    "Plan A", "Plan B", "Plan C", "Three Names", "Three Truths",
    "World State", "Faction Moves", "Live State", "Continuity Archive",
    "Recent Events", "Active Quests", "Open Threads", "Session Flags",
    "Campaign Arc", "DM Notes", "DM Style", "Pale Court", "Wood Elf",
    "Circle of Spores", "Hand of the Tower", "Threadbare", "Hierarch Watch",
    "Hollins", "Erynn Vaude", "Vehn Dral",
}

# Single-word common-noun starts that masquerade as names — first word
# patterns to drop entirely.
_PROSE_STOP_FIRST_WORDS = {
    "The", "A", "An", "This", "That", "These", "Those",
    "Day", "Night", "Morning", "Evening", "Bell",
    "Plan", "Stage", "Phase", "Round", "Turn",
    "Chapter", "Section", "Step", "Beat", "Act",
    "Substitution", "Disruption", "Compact",
}


def _scan_prose(camp_dir: pathlib.Path,
                canonical_first_words: set[str]) -> list[str]:
    """Return candidate prose-only names from session-log files.

    Filtering layers (each cuts another category of false positives):
      - exact match against _PROSE_STOP_PHRASES
      - first word in _PROSE_STOP_FIRST_WORDS (sentence starts, structural)
      - first word matches a canonical PC's first name (catches "Theo
        Healing", "Mara Stealth" — skill-check patterns, not NPCs)
      - second word is a known D&D mechanic / spell / skill word
        (Healing, Insight, Stealth, Persuasion, Medicine, Wild, Detect,
        Fog, Speak, Shape, Word, Cure, Mass, etc.)
      - candidate appears in canonical entries (already known)
    """
    canonical_lower = {w.lower() for w in canonical_first_words}
    candidates: set[str] = set()
    for fname in ("session-log.md", "session-log-archive.md"):
        f = camp_dir / fname
        if not f.exists():
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        for cand in _prose_name_candidates(text):
            cand = cand.strip()
            if cand in _PROSE_STOP_PHRASES:
                continue
            words = cand.split()
            if len(words) == 1:
                # An honorific-marked CJK name: none of the Latin filters apply.
                candidates.add(cand)
                continue
            first, second = words[0], words[1]
            if first in _PROSE_STOP_FIRST_WORDS:
                continue
            # Skip "PC-name + skill/spell/mechanic" patterns
            if first.lower() in canonical_lower:
                continue
            if second in _DND_MECHANIC_WORDS:
                continue
            # Skip if any word looks like a roll outcome (digit-suffix)
            if any(w.endswith(tuple(str(d) for d in range(10))) for w in words):
                continue
            candidates.add(cand)
    return sorted(candidates)


# D&D mechanic words that appear capitalized but aren't NPC name parts.
# Used to filter out "Theo Healing Word", "Mara Stealth", "Theo Medicine 25" etc.
_DND_MECHANIC_WORDS = {
    "Healing", "Cure", "Detect", "Speak", "Wild", "Fog", "Mass", "Word",
    "Bless", "Bane", "Shield", "Hold", "Charm", "Sleep", "Sacred",
    "Insight", "Stealth", "Persuasion", "Medicine", "Investigation",
    "Perception", "Arcana", "History", "Religion", "Nature", "Survival",
    "Athletics", "Acrobatics", "Deception", "Intimidation", "Performance",
    "Sleight", "Animal", "Initiative", "Stealth", "Fog",
    "Long", "Short", "Hit", "Spell", "Cantrip", "Action", "Bonus",
    "Reaction", "Concentration", "Damage", "Saving",
    "Strength", "Dexterity", "Constitution", "Intelligence", "Wisdom", "Charisma",
    "STR", "DEX", "CON", "INT", "WIS", "CHA",
    # Common verbs/nouns that capitalize at sentence start
    "Briefed", "Cast", "Rolled", "Took", "Asked", "Told", "Said", "Made",
    "Walked", "Came", "Went", "Got", "Found", "Saw", "Knew", "Heard",
    "Both", "And", "But", "When", "Then", "Now", "Here", "There",
    "Bonus", "Crit", "Critical", "Combat", "Round", "Turn",
}


def _canonical_first_words(entries: dict) -> set[str]:
    """Return first-name set from canonical entries (used to filter prose scan)."""
    out: set[str] = set()
    for e in entries.values():
        if e.get("source", "canonical") != "canonical":
            continue
        parts = e["name"].split()
        if parts:
            out.add(parts[0])
    return out


def rebuild_with_prose() -> dict:
    """Like rebuild() but also scans session-log files for likely NPCs.

    Prose-found names are tagged `source: prose` to distinguish from
    canonical npcs.md / npcs-full.md / characters/ entries (`source:
    canonical`). When both sources surface the same name, canonical wins.
    """
    # Run the normal rebuild first to populate canonical entries
    canonical_result = rebuild()
    data = _load()
    entries = data.get("entries", {})

    # Mark all existing entries as canonical source
    for e in entries.values():
        e.setdefault("source", "canonical")

    cd = campaigns_dir()
    if not cd.exists():
        return canonical_result

    canonical_first_words = _canonical_first_words(entries)
    prose_added = 0
    for camp in sorted(cd.iterdir()):
        if not camp.is_dir() or camp.name.startswith(".") or ".backup-" in camp.name:
            continue
        sess = _campaign_session_count(camp)
        for cand in _scan_prose(camp, canonical_first_words):
            s = slug(cand)
            if not s:
                continue
            if s in entries:
                # Already canonical — record additional active-in but don't downgrade
                if camp.name not in entries[s].get("currently_active_in", []):
                    entries[s].setdefault("currently_active_in", []).append(camp.name)
                continue
            # New prose-only entry
            entries[s] = {
                "name": cand,
                "slug": s,
                "type": "npc",
                "first_campaign": camp.name,
                "first_session": sess,
                "first_used": _today(),
                "currently_active_in": [camp.name],
                "retired_from": [],
                "source": "prose",
            }
            prose_added += 1

    data["entries"] = entries
    _save(data)
    return {"campaigns": canonical_result["campaigns"],
            "entries": len(entries),
            "prose_added": prose_added}


# ── CLI ───────────────────────────────────────────────────────────────────

def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    pb = sub.add_parser("rebuild", help="scan all campaigns, populate registry")
    pb.add_argument("--include-prose", action="store_true",
                    help="also scan session-log.md / session-log-archive.md "
                         "for capitalized name-like sequences (tagged "
                         "source:prose to distinguish from canonical entries)")

    pl = sub.add_parser("list", help="list registry entries")
    pl.add_argument("--campaign", help="filter to this campaign's active set")
    pl.add_argument("--type", choices=["npc", "pc"], help="filter by type")
    pl.add_argument("--source", choices=["canonical", "prose"],
                    help="filter by source (canonical = npcs.md/characters/, "
                         "prose = session-log mentions)")

    pk = sub.add_parser("lookup", help="case-insensitive lookup by name")
    pk.add_argument("name")

    pc = sub.add_parser("check",
                        help="check if a proposed name collides with the registry; "
                             "exit 0 if unique, 1 if duplicate")
    pc.add_argument("name")
    pc.add_argument("--json", action="store_true",
                    help="emit JSON instead of human text")

    pcl = sub.add_parser("clashes",
                         help="list NPCs whose first name (honorifics stripped) "
                              "matches a player character's; exit 1 if any")
    pcl.add_argument("--campaign", help="limit to this campaign's active set")

    pa = sub.add_parser("add", help="record a new name")
    pa.add_argument("--name", required=True)
    pa.add_argument("--type", choices=["npc", "pc"], default="npc")
    pa.add_argument("--campaign", required=True)
    pa.add_argument("--session", type=int, default=1)

    pr = sub.add_parser("retire", help="mark a name as retired in a campaign")
    pr.add_argument("--name", required=True)
    pr.add_argument("--campaign", required=True)
    pr.add_argument("--replaced-by", help="slug of replacement entry")

    args = p.parse_args()

    if args.cmd == "rebuild":
        if args.include_prose:
            result = rebuild_with_prose()
            print(f"name_registry: scanned {result['campaigns']} campaigns; "
                  f"{result['entries']} unique names recorded "
                  f"({result['prose_added']} added from session-log prose scan)")
        else:
            result = rebuild()
            print(f"name_registry: scanned {result['campaigns']} campaigns; "
                  f"{result['entries']} unique names recorded")
        print(f"  registry: {_registry_path()}")
        return 0

    if args.cmd == "list":
        entries = list_entries(campaign=args.campaign, ntype=args.type,
                               source=args.source)
        for e in entries:
            active = ",".join(e.get("currently_active_in", [])) or "(retired everywhere)"
            src = e.get("source", "canonical")
            src_marker = "" if src == "canonical" else f" [{src}]"
            print(f"  {e['type']:3s}  {e['name']:30s}  first: {e['first_campaign']} S{e['first_session']}  active: {active}{src_marker}")
        print(f"\n  total: {len(entries)} entries")
        return 0

    if args.cmd == "lookup":
        e = lookup(args.name)
        if not e:
            print(f"  no entry for '{args.name}'")
            return 1
        print(json.dumps(e, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "check":
        result = check(args.name)
        if args.json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            if result["is_duplicate"]:
                marker = "WARN" if result["severity"] == "warn" else "STRICT"
                print(f"  [{marker}] DUPLICATE — {result['message']}")
            elif result.get("first_name_clash"):
                print(f"  [WARN] FIRST NAME — {result['message']}")
            else:
                print(f"  [OK] {result['message']}")
        return 1 if result["is_duplicate"] else 0

    if args.cmd == "clashes":
        found = all_first_name_clashes(args.campaign)
        for npc, pcs in found:
            print(f"  NPC {npc} shares a first name with PC {', '.join(pcs)}")
        if not found:
            print("  no NPC shares a first name with a player character")
        return 1 if found else 0

    if args.cmd == "add":
        e = add(args.name, args.type, args.campaign, args.session)
        print(json.dumps(e, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "retire":
        e = retire(args.name, args.campaign, args.replaced_by)
        if not e:
            print(f"  no entry for '{args.name}'")
            return 1
        print(json.dumps(e, indent=2, ensure_ascii=False))
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
