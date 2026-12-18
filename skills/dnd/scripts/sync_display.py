#!/usr/bin/env python3
"""
sync_display.py — rebuild the display's character cards from the sheets.

Why this exists:
  Every number on a card has two copies, the character sheet and the display.
  During play the display gets deltas (`--stat-slot-use`, `--inventory-add`,
  `--hp`), and nothing ever reconciles the two: one missed call, or a context
  compaction that loses track of which calls went out, and a card stays wrong
  for the rest of the session. The sheet is the record; this script makes the
  display a view of it again by pushing absolute values read from the sheets.

What it pushes, per `characters/*.md` (read by session_recap's sheet parser):
  level, HP and temp HP, XP, hit dice, spell slots, coin (`**Coin:**`),
  class-feature uses (`## Resources`), and Inspiration when the sheet has an
  `**Inspiration:**` line. A value the sheet doesn't record (no Temp HP line,
  no Resources table it can read) is left as the display has it; a spell-slot
  level the sheet has no slots for is pushed as max 0, which the card doesn't
  draw, because the display merges slots level by level. Conditions, concentration and timed effects are not touched:
  they live in tracker.json and arrive with the narration's `--stat-*` flags.

  Only cards already on the display are pushed. The display merges cards by
  exact name, so a push under any other name would add a second card; a sheet
  without a card is named in the output instead.

CLI:
  python3 sync_display.py --campaign NAME --from-sheet [--dry-run]
      Print each value the display shows that differs from the sheet
      (`Mira: HP 12/27 → 18/27`), then push every card whole. --dry-run only
      prints. Exit 1, dry run included, if the display can't be reached or
      there are no sheets.

The display is found as push_stats.py finds it: DND_DISPLAY_PORT (default
5001), the scheme it was started with, and its LAN token. Its cards are read
from the stats.json it keeps in the runtime dir (DND_RUNTIME_DIR), once
/ping shows it is up, since the file outlives the display.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import ssl
import sys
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
        if snap["coin"] is not None:
            card["coin"] = snap["coin"]
        if snap["resources"] is not None:
            card["resources"] = snap["resources"]
        if snap["inspiration"] is not None:
            card["inspiration"] = snap["inspiration"]
        cards.append(card)
    return cards


def _shown_cards() -> dict:
    """The cards the display holds, by exact name. The display writes them to
    stats.json in the runtime dir after every update."""
    try:
        data = json.loads((runtime_dir() / "stats.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {p["name"]: p for p in (data.get("players") or [])
            if isinstance(p, dict) and p.get("name")}


def _fields(card: dict) -> dict:
    """A card's values as the diff names them: {label: text}."""
    out = {}
    if card.get("level") is not None:
        out["level"] = str(card["level"])
    hp = card.get("hp") or {}
    if "current" in hp:
        out["HP"] = f"{hp.get('current')}/{hp.get('max')}"
    if "temp" in hp:
        out["temp HP"] = str(hp.get("temp") or 0)
    xp = card.get("xp") or {}
    if xp.get("current") is not None:
        out["XP"] = f"{xp['current']}/{xp.get('next')}"
    hd = card.get("hit_dice") or {}
    if hd.get("die"):
        out["hit dice"] = f"{hd.get('remaining')}/{hd.get('max')} {hd['die']}"
    if "inspiration" in card:
        out["Inspiration"] = "yes" if card["inspiration"] else "no"
    slots = card.get("spell_slots") or {}
    for lvl in sorted(slots, key=lambda k: (len(str(k)), str(k))):
        slot = slots[lvl] or {}
        out[f"level {lvl} slots used"] = f"{slot.get('used', 0)}/{slot.get('max', 0)}"
    if card.get("coin") is not None:
        out["coin"] = str(card["coin"])
    for res in card.get("resources") or []:
        out[f"{res.get('name')} used"] = f"{res.get('used', 0)}/{res.get('max', 0)}"
    return out


def settle(shown: dict, card: dict) -> dict:
    """The card to push over the one shown. The display merges spell_slots
    level by level, so a level the sheet no longer has is pushed as no slots
    (max 0, which the card doesn't draw) rather than left behind."""
    if not card.get("spell_slots") or not isinstance(shown.get("spell_slots"), dict):
        return card
    slots = dict(card["spell_slots"])
    for lvl in shown["spell_slots"]:
        slots.setdefault(str(lvl), {"used": 0, "max": 0})
    return {**card, "spell_slots": slots}


def diff_lines(shown: dict, card: dict) -> list:
    """What the display shows that the sheet doesn't, one line per value."""
    before, after = _fields(shown), _fields(card)
    if "resources" in card:
        # The push replaces the whole list: a counter the sheet no longer
        # has leaves the card.
        for res in shown.get("resources") or []:
            after.setdefault(f"{res.get('name')} used", "—")
    return [f"{card['name']}: {label} {before.get(label, '—')} → {value}"
            for label, value in after.items() if before.get(label, "—") != value]


def _read(path: pathlib.Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _open(path: str, body: bytes | None = None) -> None:
    """GET (or, with a body, POST) a path on the display, as push_stats.py
    does: the same port (DND_DISPLAY_PORT), scheme and LAN token."""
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
    urllib.request.urlopen(req, timeout=TIMEOUT, context=ctx).close()


def push(cards: list) -> None:
    """POST the cards to the display's /stats."""
    _open("/stats", json.dumps({"players": cards}).encode("utf-8"))


def _unreachable(exc: OSError) -> int:
    print(f"sync_display: display not reachable on port {display_port()} "
          f"({getattr(exc, 'reason', exc)}); nothing pushed.", file=sys.stderr)
    return 1


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="sync_display",
                                description="Rebuild the display's character cards from the sheets.")
    p.add_argument("--campaign", required=True, help="campaign name")
    p.add_argument("--from-sheet", action="store_true", required=True,
                   help="rebuild every card from characters/*.md")
    p.add_argument("--dry-run", action="store_true", help="print the diff; push nothing")
    args = p.parse_args(argv)

    campaign_dir = find_campaign(args.campaign)
    sheets = build_cards(campaign_dir)
    if not sheets:
        print(f"sync_display: no character sheets in {campaign_dir / 'characters'}.",
              file=sys.stderr)
        return 1
    try:
        # The cards come from the stats.json the display keeps, which outlives
        # it: check the display is up before trusting the file, dry run or not.
        _open("/ping")
    except OSError as exc:                 # URLError, HTTPError, a refused connection
        return _unreachable(exc)
    shown = _shown_cards()
    cards = []
    for card in sheets:
        # Only cards already on the display: the display merges cards by exact
        # name, so a push under any other name would add a second card.
        if card["name"] not in shown:
            print(f"No card on the display named {card['name']!r}; not pushed. "
                  f"Cards shown: {', '.join(map(str, shown)) or 'none'}.")
            continue
        card = settle(shown[card["name"]], card)
        print("\n".join(diff_lines(shown[card["name"]], card))
              or f"{card['name']}: matches the sheet")
        cards.append(card)
    if args.dry_run:
        print("Dry run: nothing pushed.")
    elif cards:
        try:
            push(cards)
        except OSError as exc:
            return _unreachable(exc)
        print(f"Pushed {len(cards)} card{'s' if len(cards) != 1 else ''} from the sheets.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
