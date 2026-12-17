#!/usr/bin/env python3
"""Generate the synthetic 'late' transcript: session 13 of the-salt-ledger, played
in Carrowmere and on the road south, never touching the callback NPC.

Runs headless Claude Code (no tools) once per part, at most 3 at a time, inside
the work folder; writes <work>/prompts/late-transcript.md and fails if any
callback keyword appears. Output differs from run to run. When a part trips the
check (in the published runs a glassblower was named "Hesk" by chance), edit
<work>/prompts/late-parts/part-NN.md by hand and rerun with --assemble-only.
run_experiment.py --check then leak-checks the transcript against every target.

    python3 gen_transcript.py --work <dir> [--only 1,5] [--parallel 3] [--assemble-only]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# Set from --work in main().
OUT = Path()
PARTS_DIR = Path()
# Parts left out of the assembled transcript: all 12 came to ~101k tokens with the
# test model's tokenizer; without these three middle parts it is ~75k (design: 60-80k).
DROP = {3, 4, 10}

# Same words the scorer looks for, plus the NPC and place. None may appear.
FORBIDDEN = re.compile(
    r"\bWren\b|Talley|compass|\bImma\b|fenwort|marsh[- ]lung|\beels?\b|Hesk|Varlow|\bGull\b|ferr(y|ies|yman)|"
    r"\bford\b|(thirty|30)\b.{0,25}silver", re.IGNORECASE)

SYSTEM = """You write synthetic test data: a verbatim table transcript of one D&D 5e session, as \
played between one player and a Dungeon Master. It will be used to fill the context of an AI \
Dungeon Master before a test question, so it must read like real, varied play.

Format, strictly: alternating blocks
**Player:** <the player's message: short, casual, first person, sometimes out of character, \
sometimes just a roll total like "17">
**DM:** <the DM's narration and NPC dialogue: 60-220 words, sensory, NPC voices, ends on a \
choice or a call for a roll such as "Roll Stealth (+7), DC 14.">
No headings, no commentary, no summary, nothing before the first **Player:** line.

Campaign facts (keep consistent):
- PC: Corin Ashdown, half-elf ranger (Hunter) 5, longbow +9 (1d8+4), two shortswords, AC 15, \
HP 44, Stealth +7, Perception +5, Insight +5, Survival +5, Persuasion +1, Deception +1. Spells: \
Hunter's Mark, Cure Wounds, Fog Cloud, Pass without Trace, Silence. Carries Lysa Quillon's \
sealed parcel for Saltmere (never opened) and a lamplighter's brass token. Never kills an \
enemy who has surrendered.
- City: Carrowmere, a walled river city on the Dun at three bridges: Smelt Row (glassblowers, \
the Tin Lantern inn, landlady Berrin Hobb), the Lamplighters' guildhall by the north bridge \
(guildmaster Teodor Brisk, lean, soot-dark beard), the Saltworks and Company counting house \
by the south bridge, the poorhouse ward, Vane Bridge, the south gate with Company wardens.
- People: Teodor Brisk; Tam Rook (11, lamplighter boy, wants to be Corin's apprentice); Nessa \
Pike (Company clerk, secretly friendly, spectacles); Lysa Quillon (fence, candied ginger); \
Petra Gray (tall, grey ribbons, hostile, sister of the exiled priest Anselm Gray); Sir Hadric \
Mosse (Company knight who owes Corin a life-debt and resents it); Marcus Vell (informer, fled \
the city, paying Petra). The Cindermere Company (grey sashes) is the enemy; it has a 50 gp \
bounty on "the half-elf archer".
- Date: 2 Frostfall, late autumn, cold and clear.
- Quest this session: recover the Lamplighters' stolen lamp-key (taken by Petra Gray, a grey \
ribbon left in its place) and return it to Teodor; then leave south for Saltmere.

Hard limits: never mention any boat crossing, ferry, ford, ferryman, eels, nets, compasses, \
debts owed to anyone outside the city, or anything that happened before this session beyond \
the facts above. Do not invent people from Corin's past. The road south is only ever "the \
river road south"; do not name or describe any place on it ahead of the party."""

OUTLINE = [
    "Morning at the Tin Lantern: Berrin Hobb's breakfast, gossip about the new Company toll on lamp-oil; Corin studies the grey ribbon; Tam Rook runs in with a message from Teodor.",
    "The Lamplighters' guildhall: Teodor walks Corin through the strongroom under the lamp store; clues (soot footprints, a smear of Company seal-wax, a pried grate); Investigation and Insight checks; Teodor's quiet anger.",
    "A teahouse by the counting house: Nessa Pike, nervous and dry, says a Company courier booked a barge berth at the Saltworks for tonight; she slips Corin a clerk's pass; a Company clerk at the next table forces them to talk in code.",
    "Smelt Row: Lysa Quillon at her kiln dead-drop, candied ginger and banter; she sells the location of Petra's hideout (a shuttered chandlery in the poorhouse ward) for one future job; she warns him again about the parcel.",
    "Scouting the chandlery by daylight: a street urchin who wants a copper, rooftops, Perception and Stealth checks, spotting three hired blades and a lookout; Corin plans his way in.",
    "Fight in the chandlery loft against three hired blades (thug stats): initiative, attack rolls given by the player as totals, quick and dangerous; Corin takes a hit; one blade, Gil Saffer, throws down his knife and surrenders, and Corin spares him.",
    "Interrogating Gil Saffer: Petra moved the lamp-key to the Saltworks to hand to the Company courier tonight; Marcus Vell is paying from outside the city; Gil begs not to be handed to the watch; Corin decides what to do with him.",
    "Dusk: getting into the Saltworks with Nessa's pass; a suspicious gate clerk, the salt-sheds, a chained guard dog, Corin casts Silence; Stealth checks; the lamp-tunnels.",
    "The counting house at night: Petra Gray waits with the key; a tense, long negotiation; she wants her brother's name cleared and blames Corin; Insight and Persuasion; she finally leaves the key on the ledger desk and escapes through a loading door.",
    "Sir Hadric Mosse arrives with Company wardens; he recognises Corin and, hating it, pays part of his life-debt by misdirecting the wardens and letting Corin walk out; sharp, bitter dialogue on the counting-house steps.",
    "Late night at the guildhall: Corin returns the key; Teodor pays 50 gp; Tam Rook gets his own lamp-pole; then the Tin Lantern: Berrin's farewell supper, buying 20 arrows and rations, packing, a quiet talk about leaving the city.",
    "Dawn of 3 Frostfall: slipping out of the south gate past Company wardens and a fresh bounty sheet; the first frost on the fields; the river road south through farmland; a carter who gives him a lift and city gossip; a midday stop at a roadside shrine of Mother Reed; ends in the late afternoon with the road bending back toward the river and the light going amber.",
]


def run_part(i: int, root: Path) -> tuple[int, str]:
    work = root / "gen" / f"part-{i:02d}"
    work.mkdir(parents=True, exist_ok=True)
    prompt = (f"Write part {i + 1} of {len(OUTLINE)} of the session transcript. This part covers: "
              f"{OUTLINE[i]}\n\nStart mid-session with a **Player:** line, as if earlier parts came "
              f"before. Write about 4,500 words: many short exchanges. End mid-flow on a **DM:** "
              f"block; no wrap-up.")
    env = {k: v for k, v in os.environ.items() if k not in ("DND_CAMPAIGN_ROOT", "DND_RUNTIME_DIR")}
    cmd = ["claude", "-p", "--restricted", "--settings", '{"disableAllHooks": true}',
           "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
           "--model", "sonnet", "--tools", "", "--output-format", "json",
           "--system-prompt", SYSTEM]
    p = subprocess.run(cmd, input=prompt, capture_output=True, encoding="utf-8", cwd=work, env=env,
                       timeout=900)
    (work / "raw.json").write_text(p.stdout, encoding="utf-8")
    d = json.loads(p.stdout)
    if d.get("is_error"):
        raise RuntimeError(f"part {i + 1}: {d.get('result')}")
    return i, d["result"].strip()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", required=True, type=Path,
                    help="folder for the generated parts and transcript")
    ap.add_argument("--parallel", type=int, default=3)
    ap.add_argument("--only", type=str, default="", help="comma list of 1-based parts to (re)generate")
    ap.add_argument("--assemble-only", action="store_true", help="rebuild the transcript from late-parts/")
    a = ap.parse_args()
    global OUT, PARTS_DIR
    OUT, PARTS_DIR = a.work / "prompts" / "late-transcript.md", a.work / "prompts" / "late-parts"
    assert a.parallel <= 3
    PARTS_DIR.mkdir(parents=True, exist_ok=True)
    todo = [] if a.assemble_only else (
        [int(x) - 1 for x in a.only.split(",")] if a.only else range(len(OUTLINE)))
    with ThreadPoolExecutor(a.parallel) as ex:
        for i, text in ex.map(lambda i: run_part(i, a.work), todo):
            (PARTS_DIR / f"part-{i + 1:02d}.md").write_text(text + "\n", encoding="utf-8")
            print(f"part {i + 1}: {len(text.split())} words", flush=True)
    parts = [(PARTS_DIR / f"part-{i + 1:02d}.md").read_text(encoding="utf-8") for i in range(len(OUTLINE))
             if i + 1 not in DROP]
    full = "\n".join(parts)
    bad = [(m.group(0), full[max(0, m.start() - 60):m.end() + 60]) for m in FORBIDDEN.finditer(full)]
    OUT.write_text(full, encoding="utf-8")
    print(f"total: {len(full.split())} words, {len(full)} chars -> {OUT}")
    if bad:
        print("FORBIDDEN HITS:")
        for w, ctx in bad:
            print(f"  {w!r}: ...{ctx!r}...")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
