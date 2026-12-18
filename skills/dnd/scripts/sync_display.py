#!/usr/bin/env python3
"""
sync_display.py — check the display's character cards against the sheets.

Why this exists:
  Every number on a card has two copies, the character sheet and the display.
  During play the display gets deltas (`--stat-slot-use`, `--inventory-add`,
  `--hp`), and nothing reconciles the two: one missed call, or a context
  compaction that loses track of which calls went out, and a card stays wrong
  for the rest of the session. Either copy can be the stale one. After a fight
  the sheet often is: a wounded caster's card is right and her sheet still
  says full HP. So the script never overwrites a value the card shows without
  the DM's say.

What it does, per `characters/*.md` (read by session_recap's sheet parser),
for level, HP, temp HP, XP, hit dice, each spell-slot level, coin
(`**Coin:**`), each class-feature counter (`## Resources`), and Inspiration
when the sheet has an `**Inspiration:**` line:
  * a value the card doesn't show in any form is filled in from the sheet
    (a counter named in another case, hit dice without a die, "0 gp" for
    coin all count as shown; the template's untouched "0gp 0sp 0cp" fills
    nothing);
  * a value card and sheet both have, differently, is listed and not pushed
    (`Mira:hp — card 9/27, sheet 27/27`); --take NAME:FIELD pushes the
    sheet's value for the fields named. A slot level or counter the card
    shows and the sheet doesn't is a difference too (`sheet none`);
  * a value the sheet doesn't record (no Temp HP line, no Resources table it
    can read) is left alone, and so is one it can't read (a slot cell that
    isn't a number, a blank Left cell): the cell is named, and the card keeps
    its value. A Spell Slots row whose label names no level is named and
    skipped, and then no slot level is called missing. Pact Magic slots are
    checked at the level the card shows them at.
  Conditions, concentration and timed effects are not touched: they live in
  tracker.json and arrive with the narration's `--stat-*` flags.

  Only cards already on the display are checked. The display merges cards by
  exact name, so a push under any other name would add a second card; a sheet
  without a card is named in the output instead, with the values of each card
  that has no sheet.

CLI:
  python3 sync_display.py --campaign NAME --from-sheet [--take NAME:FIELD ...]
      Fill in what each card lacks, list each difference, push the fields
      --take names. Exit 2, nothing pushed, if --take names a field that isn't
      a listed difference; exit 1 if the display can't be reached, its cards
      can't be read, there are no sheets, or no card has a sheet's name.

The display is found as push_stats.py finds it: DND_DISPLAY_PORT (default
5001), the scheme it was started with, and its LAN token. Its cards are asked
of that same display (GET /stats), never read from a stats.json on disk,
which can be another display's.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import ssl
import sys
import urllib.error
import urllib.request

from paths import display_dir, display_port, find_campaign, runtime_dir
from session_recap import parse_character_sheet

TIMEOUT = 5.0

# Windows CJK fix: piped stdout defaults to the system codepage, which garbles
# or crashes on non-ASCII names — force UTF-8.
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass


def build_cards(campaign_dir: pathlib.Path) -> list:
    """One card per `characters/*.md`, holding the sheet's values as absolute
    numbers."""
    cards = []
    for sheet in sorted((pathlib.Path(campaign_dir) / "characters").glob("*.md")):
        text = sheet.read_text(encoding="utf-8")
        snap = parse_character_sheet(text)
        card = {"name": snap["name"] or sheet.stem}
        if snap["level"] is not None:
            card["level"] = snap["level"]
        if snap["current_hp"] is not None:
            card["hp"] = {"current": snap["current_hp"], "max": snap["max_hp"]}
            # The parser reads a missing Temp HP line as 0; a sheet without
            # one leaves the display's temp HP alone.
            if "**Temp HP:**" in text:
                card["hp"]["temp"] = snap["temp_hp"]
        if snap["xp"]:
            card["xp"] = snap["xp"]
        for die, remaining in snap["hit_dice_remaining"].items():
            card["hit_dice"] = {"die": die, "max": snap["hit_dice_max"][die],
                                "remaining": remaining}
        if snap["spell_slots"]:
            card["spell_slots"] = snap["spell_slots"]
        if snap["spell_slot_labels_unread"]:
            card["spell_slot_labels_unread"] = snap["spell_slot_labels_unread"]
        if snap["coin"] is not None:
            card["coin"] = snap["coin"]
        if snap["resources"] is not None:
            card["resources"] = snap["resources"]
        if snap["inspiration"] is not None:
            card["inspiration"] = snap["inspiration"]
        cards.append(card)
    return cards


def _shown_cards() -> dict:
    """The cards the display holds, by exact name, asked of the display the
    pushes go to (GET /stats): a stats.json on disk can be another
    display's, or left by one that has stopped."""
    data = json.loads(_open("/stats"))
    players = data.get("players", []) if isinstance(data, dict) else None
    if not isinstance(players, list):
        raise ValueError("no list of players")
    return {p["name"]: p for p in players if isinstance(p, dict) and p.get("name")}


def _fields(card: dict) -> dict:
    """A card's values by field name, as text: {"hp": "9/27", "slots-1":
    "3/4 used", "Wild Shape": "1/2 used", ...}. The names are the ones the
    output lists and --take accepts."""
    out = {}
    if card.get("level") is not None:
        out["level"] = str(card["level"])
    hp = card.get("hp") or {}
    if hp.get("current") is not None:
        out["hp"] = f"{hp['current']}/{hp.get('max')}"
    if hp.get("temp") is not None:
        out["temp-hp"] = str(hp["temp"])
    xp = card.get("xp") or {}
    if xp.get("current") is not None:
        out["xp"] = f"{xp['current']}/{xp.get('next')}"
    hd = card.get("hit_dice") or {}
    if hd.get("remaining") is not None or hd.get("max") is not None:
        out["hit-dice"] = f"{hd.get('remaining')}/{hd.get('max')}" + (f" {hd['die']}" if hd.get("die") else "")
    if card.get("inspiration") is not None:
        out["inspiration"] = "yes" if card["inspiration"] else "no"
    slots = card.get("spell_slots") or {}
    for lvl in sorted(slots, key=lambda k: (len(str(k)), str(k))):
        slot = slots[lvl] or {}
        if "unreadable" in slot or not slot.get("max"):
            continue                       # unknown; or no slots, which the card doesn't draw
        used = slot.get("used")
        if used is None:                   # the display also takes {max, remaining}
            used = (slot.get("max") or 0) - (slot.get("remaining") or 0)
        out[f"slots-{lvl}"] = f"{used}/{slot.get('max', 0)} used"
    if card.get("coin") is not None:
        out["coin"] = str(card["coin"])
    for res in card.get("resources") or []:
        if isinstance(res, dict) and res.get("name") and "unreadable" not in res:
            out[str(res["name"])] = f"{res.get('used', 0)}/{res.get('max', 0)} used"
    return out


def unreadable(sheet: dict) -> dict:
    """{field: what the sheet says of it} for each value the sheet has but
    that can't be read: unknown, so neither compared nor pushed."""
    cells = {f"slots-{lvl}": slot["unreadable"]
             for lvl, slot in (sheet.get("spell_slots") or {}).items()
             if isinstance(slot, dict) and "unreadable" in slot}
    cells.update((res["name"], res["unreadable"]) for res in sheet.get("resources") or []
                 if "unreadable" in res)
    return {field: (cell["why"] if "why" in cell else
                    f"the sheet's {cell['column']} cell is blank" if not cell["text"] else
                    f"the sheet's {cell['column']} cell \"{cell['text']}\" can't be read")
            for field, cell in cells.items()}


def with_pact_slots_as_shown(sheet: dict, shown: dict) -> dict:
    """The sheet's card with its Pact Magic slots under the level the card
    shows them at. A card holds them under their level, as `--slot-use 3`
    spends them, or under "pact": the sheet's level when its Pact row names
    one, else the one slot level the card shows that no other row of the
    sheet has. When that could be more than one, none is compared; when it
    is none, the row is skipped like a label naming no level: a row under
    "pact" is one `--slot-use`, which takes a level, could never spend."""
    slots = dict(sheet.get("spell_slots") or {})
    if "pact" not in slots:
        return sheet
    row = slots.pop("pact")
    pact = {k: v for k, v in row.items() if k not in ("level", "label")}
    level = row.get("level")
    on_card = shown.get("spell_slots") or {}
    others = [lvl for lvl, slot in on_card.items()
              if lvl not in slots and lvl != "pact" and isinstance(slot, dict) and slot.get("max")]
    if "pact" in on_card:
        slots["pact"] = pact
    elif level:
        slots[level if level not in slots else "pact"] = pact
    elif len(others) == 1:
        slots[others[0]] = pact
    elif not others:
        unread = (sheet.get("spell_slot_labels_unread") or []) + [row.get("label", "Pact")]
        return {**sheet, "spell_slots": slots, "spell_slot_labels_unread": unread}
    else:
        for lvl in others:
            slots[lvl] = {"unreadable": {"why": "the sheet's Pact row names no slot level, "
                                                "and the card has more than one it could be"}}
    return {**sheet, "spell_slots": slots}


def card_fields(shown: dict, sheet: dict) -> dict:
    """The card's values by field name, as _fields() gives them, with a
    counter named as on the sheet when the two names differ only in case or
    spacing: it is the same counter."""
    counters = _counter_names(shown)
    return {(_as_on_sheet(f, sheet) if f in counters else f): v for f, v in _fields(shown).items()}


def _as_on_sheet(counter: str, sheet: dict) -> str:
    """A counter's name as the sheet spells it, if the sheet has it."""
    return next((r["name"] for r in sheet.get("resources") or []
                 if r.get("name") and _key(r["name"]) == _key(counter)), counter)


def fills(shown: dict, sheet: dict) -> dict:
    """{field: sheet text} for each value the sheet records and the card
    doesn't show in any form. Coin of nothing ("0gp 0sp 0cp", the template's
    untouched line) isn't news to a card without coin."""
    on_card = card_fields(shown, sheet)
    return {f: v for f, v in _fields(sheet).items()
            if f not in on_card and not (f == "coin" and _coins(v) == {})}


def compare(shown: dict, sheet: dict) -> list:
    """[(field, card text, sheet text)] for each value the card shows that
    the sheet records differently, in the card's order."""
    card, record = card_fields(shown, sheet), _fields(sheet)
    # A slot level or counter the card shows and the sheet doesn't, when the
    # sheet keeps slots or a Resources table at all, is one it has none of.
    absent = set()
    # A row whose label names no level could be any of them.
    if sheet.get("spell_slots") and not sheet.get("spell_slot_labels_unread"):
        absent |= {f"slots-{lvl}" for lvl in shown.get("spell_slots") or {}}
    if "resources" in sheet:
        absent |= {_as_on_sheet(n, sheet) for n in _counter_names(shown)}
    for field in absent - record.keys() - unreadable(sheet).keys():
        record[field] = "none"
    return [(field, value, record[field]) for field, value in card.items()
            if field in record and not _same(field, value, record[field])]


_COIN = r"([0-9][0-9,]*)\s*(pp|gp|ep|sp|cp)\b"


def _coins(text: str):
    """{"gp": 14, "sp": 5} for coin written as amounts ("14 gp, 5sp"), zero
    amounts left out; None for anything else."""
    rest = re.sub(_COIN, " ", text, flags=re.IGNORECASE)
    if re.sub(r"[\s,;/&+]|\band\b", "", rest, flags=re.IGNORECASE):
        return None
    out: dict = {}
    for n, unit in re.findall(_COIN, text, flags=re.IGNORECASE):
        out[unit.lower()] = out.get(unit.lower(), 0) + int(n.replace(",", ""))
    return {unit: n for unit, n in out.items() if n}


def _same(field: str, on_card: str, on_sheet: str) -> bool:
    """Whether card and sheet say the same: coin by its amounts, so "14 gp
    5 sp" is "14gp, 5sp"."""
    if field == "coin":
        a, b = _coins(on_card), _coins(on_sheet)
        if a is not None and b is not None:
            return a == b
        return _key(on_card) == _key(on_sheet)
    return on_card == on_sheet


def _key(name) -> str:
    """A name as compared: case and spacing aside."""
    return " ".join(str(name or "").split()).casefold()


def _counter_names(card: dict) -> set:
    return {r["name"] for r in card.get("resources") or [] if isinstance(r, dict) and r.get("name")}


def patch(sheet: dict, shown: dict, fields) -> dict:
    """The update that sets `fields` on the card shown to the sheet's values
    and leaves every other value as the card has it. The display merges a
    pushed card into the one shown dict by dict (hp, spell_slots level by
    level) and replaces a list (resources) whole."""
    out = {"name": sheet["name"]}
    for field in fields:
        if field == "level":
            out["level"] = sheet["level"]
        elif field == "hp":
            out.setdefault("hp", {}).update(current=sheet["hp"]["current"],
                                            max=sheet["hp"]["max"])
        elif field == "temp-hp":
            out.setdefault("hp", {})["temp"] = sheet["hp"]["temp"]
        elif field == "xp":
            out["xp"] = sheet["xp"]
        elif field == "hit-dice":
            out["hit_dice"] = sheet["hit_dice"]
        elif field == "inspiration":
            out["inspiration"] = sheet["inspiration"]
        elif field == "coin":
            out["coin"] = sheet["coin"]
        elif field.startswith("slots-"):
            # A level the sheet has no slots for goes as max 0, which the
            # card doesn't draw: a level left out of the push would stay.
            lvl = field[len("slots-"):]
            out.setdefault("spell_slots", {})[lvl] = \
                (sheet.get("spell_slots") or {}).get(lvl) or {"used": 0, "max": 0}
    # Counters are matched as named, case and spacing aside.
    on_sheet = {_key(r["name"]): r for r in sheet.get("resources") or [] if "unreadable" not in r}
    shown_list = [r for r in shown.get("resources") or [] if isinstance(r, dict)]
    on_card = {_key(r.get("name")) for r in shown_list}
    named = [_key(f) for f in fields if _key(f) in on_card | on_sheet.keys()]
    if named:
        # The list goes whole: the card's own counters, each named one as the
        # sheet has it (or gone, if the sheet has none), then new ones.
        out["resources"] = (
            [on_sheet.get(_key(r.get("name")), r) if _key(r.get("name")) in named else r
             for r in shown_list if _key(r.get("name")) not in named or _key(r.get("name")) in on_sheet]
            + [on_sheet[k] for k in named if k not in on_card])
    return out


def _read(path: pathlib.Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _open(path: str, body: bytes | None = None) -> bytes:
    """GET (or, with a body, POST) a path on the display, as push_stats.py
    does: the same port (DND_DISPLAY_PORT), scheme and LAN token. Returns
    what the display answers."""
    scheme = _read(display_dir() / ".scheme") or "http"
    req = urllib.request.Request(
        f"{scheme}://localhost:{display_port()}{path}", data=body,
        headers={"Content-Type": "application/json"},
        method="POST" if body is not None else "GET")
    token = _read(runtime_dir() / ".token")
    if token:
        req.add_header("X-DND-Token", token)
    ctx = None
    if scheme == "https":                  # the display's self-signed certificate
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=ctx) as resp:
        return resp.read()


def push(cards: list) -> None:
    """POST the cards to the display's /stats."""
    _open("/stats", json.dumps({"players": cards}).encode("utf-8"))


def _unreachable(exc: OSError) -> int:
    print(f"sync_display: display not reachable on port {display_port()} "
          f"({getattr(exc, 'reason', exc)}); nothing pushed.", file=sys.stderr)
    return 1


def _unmatched(shown: dict, sheets: list) -> None:
    """Print the values of each card no sheet has the name of. A sheet
    without a card often means a card under another name: its values are
    what the DM settles against that sheet before replacing it."""
    names = {card["name"] for card in sheets}
    for name in [n for n in shown if n not in names]:
        values = ", ".join(f"{f} {v}" for f, v in _fields(shown[name]).items())
        print(f"Card {name!r} has no sheet by that name: {values or 'no values'}")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="sync_display",
                                description="Check the display's character cards against the sheets.")
    p.add_argument("--campaign", required=True, help="campaign name")
    p.add_argument("--from-sheet", action="store_true", required=True,
                   help="check every card against its sheet in characters/*.md")
    p.add_argument("--take", nargs="+", action="extend", default=[], metavar="NAME:FIELD",
                   help="push the sheet's value for these differences, named as listed")
    args = p.parse_args(argv)

    campaign_dir = find_campaign(args.campaign)
    sheets = build_cards(campaign_dir)
    if not sheets:
        print(f"sync_display: no character sheets in {campaign_dir / 'characters'}.",
              file=sys.stderr)
        return 1
    try:
        shown = _shown_cards()
    except urllib.error.HTTPError as exc:
        if exc.code not in (404, 405):
            return _unreachable(exc)
        print(f"sync_display: the display on port {display_port()} doesn't answer GET /stats "
              "with its cards; a display started from an older version needs a restart. "
              "Nothing pushed.", file=sys.stderr)
        return 1
    except OSError as exc:                 # URLError, a refused connection
        return _unreachable(exc)
    except ValueError as exc:
        print(f"sync_display: can't read the cards the display on port {display_port()} "
              f"sent ({exc}); nothing pushed.", file=sys.stderr)
        return 1
    if not any(card["name"] in shown for card in sheets):
        _unmatched(shown, sheets)
        print("sync_display: no card on the display has a sheet's name, so nothing was "
              f"checked. Cards shown: {', '.join(map(str, shown)) or 'none'}. "
              f"Sheets: {', '.join(card['name'] for card in sheets)}.", file=sys.stderr)
        return 1

    checked = []                           # (sheet, card shown, filled, differences)
    for card in sheets:
        # Only cards already on the display: the display merges cards by exact
        # name, so a push under any other name would add a second card.
        if card["name"] not in shown:
            print(f"No card on the display named {card['name']!r}; not pushed. "
                  f"Cards shown: {', '.join(map(str, shown)) or 'none'}.")
            continue
        was = shown[card["name"]]
        card = with_pact_slots_as_shown(card, was)
        checked.append((card, was, fills(was, card), compare(was, card)))
    if len(checked) < len(sheets):
        _unmatched(shown, sheets)

    # Every --take must name a difference listed: a typo must not pass for a
    # settled one, so a run with one pushes nothing.
    listed = {f"{card['name']}:{field}".casefold(): f"{card['name']}:{field}"
              for card, _, _, differences in checked for field, _, _ in differences}
    unknown = [t for t in args.take if t.strip().casefold() not in listed]
    if unknown:
        print(f"sync_display: --take {', '.join(unknown)}: no such difference between a card "
              f"and its sheet; nothing pushed. Differences: {', '.join(listed.values()) or 'none'}.",
              file=sys.stderr)
        return 2
    take = {t.strip().casefold() for t in args.take}

    updates, in_step = [], len(checked) == len(sheets)
    for card, was, filled, differences in checked:
        name = card["name"]
        fields = list(filled)
        for field, value in filled.items():
            print(f"{name}:{field} — filled in from the sheet: {value}")
        for field, on_card, on_sheet in differences:
            if f"{name}:{field}".casefold() in take:
                fields.append(field)
                print(f"{name}:{field} — card {on_card} → sheet {on_sheet}, pushed")
            else:
                print(f"{name}:{field} — card {on_card}, sheet {on_sheet}")
        for field, why in unreadable(card).items():
            on_card = card_fields(was, card).get(field)
            print(f"{name}:{field} — {why}; "
                  + (f"the card keeps {on_card}" if on_card else "not pushed"))
        for label in card.get("spell_slot_labels_unread") or []:
            print(f"{name}: the sheet's Spell Slots row \"{label}\" names no slot level; skipped")
        if not (fields or differences or unreadable(card) or card.get("spell_slot_labels_unread")):
            print(f"{name}: matches the sheet")
        else:
            in_step = False
        if fields:
            updates.append(patch(card, was, fields))
    left = sum(1 for *_, differences in checked for _ in differences) - len(take)
    if left:
        print(f"{left} difference{'s' if left != 1 else ''} not pushed. Settle each from what "
              "happened in play: --take NAME:FIELD, as listed, pushes the sheet's value; "
              "where the card is right, fix the sheet.")
    elif not take:
        print("No differences: every card matches its sheet." if in_step else
              "No differences to settle.")
    if updates:
        try:
            push(updates)
        except OSError as exc:
            return _unreachable(exc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
