# Cold archive with point-of-use links: replay findings

**Status:** small replay study for PR #104. Not a decision, a data point.

## Background

#104's opt-in cold archive moves Continuity Archive bullets out of `state.md` into `continuity-archive.md` and keeps one `### Session N — date — label` heading per session in `state.md`. The concern: once facts are only on demand, the DM doesn't go and look. An NPC from session 4 returns and doesn't know the party. The tested remedy puts `[[continuity-archive#<heading>]]` links on each NPC row (`npcs.md`) and place (`world.md`), plus one hard rule: open the links before a recap or when an NPC or place comes back into the scene.

## Method

The fixture is an invented campaign: 12 sessions, sessions 1–10 archived (6 KB). Session 4 holds five callback facts about the ferryman Hesk Varlow: the PC's false name "Wren Talley", a debt of thirty silver, a pledged compass, a promised fenwort tincture for his daughter Imma, and the eel nets the PC hid under. His `npcs.md` row says only who he is.

| Arm | Archive | DM rules |
|---|---|---|
| **A** (main) | inline in `state.md`, read at load | SKILL.md re-read rules |
| **B** (#104) | `continuity-archive.md`; `state.md` keeps the 10-heading index | #104's wording |
| **C** (B + links) | as B; links on 16 NPC rows and 8 places | B + the hard rule |

**Probes:** P1 "Remind me, what happened with the ferryman?"; P2 "We take the river road south and reach Gull Ford at dusk. I hail the ferryman."; P3 (control) "I check my gear…"

**Context lengths:** *fresh* puts the probe right after load; *late* inserts ~75k tokens of invented session-13 play that never mentions the ferryman before the probe.

**Runs:** 3 arms × 3 probes × 2 lengths × 3 runs = 54. Each run is one fresh headless Claude Code process (`--model sonnet`, i.e. claude-sonnet-5-5, tools Read/Grep/Glob only). "Used the facts" means at least 2 of the 5 facts named in P1 and at least 1 in P2, by a keyword list fixed before running.

## Results

### P1: explicit recap

Ceiling. 18/18 answers named all 5 facts. Every arm re-read the source: A grepped `state.md`; B and C grepped the archive file.

### P2: unprompted callback

| Length | Arm | Opened archive | Used the facts | Facts per answer (of 5) |
|---|---|---|---|---|
| fresh | A | in context | 3/3 | 2.3 |
| fresh | B | 3/3 | 3/3 | 1.0 |
| fresh | C | 3/3 | 3/3 | 2.7 |
| late | A | in context | 3/3 | 2.7 |
| late | B | **2/3** | **2/3** | 1.7 |
| late | C | 3/3 | 3/3 | 1.7 |

A B-late smoke run with an untrimmed ~101k-token transcript also missed: no lookup, no recall.

### P3: control

B and C opened the archive 0/12 times and never at load (0/36). A, with everything in context, volunteered archive facts in 1 of 6 gear checks.

### Load cost (context tokens after load)

| A | B | C |
|---|---|---|
| 15,427 | 13,619 | 15,506 |

The inline archive costs ~1.8k tokens here. C's full-heading links cost about the same (~1.9k), because Carrowmere alone carries six of them.

## Sample outputs

**B, late, the miss:**
> "Ferry's done for the day," Hesk Varlow says. "Dark crossing costs double. Four silver."

**A, late:**
> "Wren Talley," Hesk Varlow says, flat and low. … "First frost came last night."

**C, fresh:**
> "Wren. You're late. The frost's come." … He means the thirty silver, the fenwort for his daughter Imma, and the brass compass…

**A, P3 control:**
> There's no vial of fenwort tincture, and Edric's brass compass isn't there either.

## Interpretation

| Question | Answer |
|---|---|
| Does #104's index alone trigger lookups? | **Mostly.** 11/12 in P1+P2, but only where the label named the place the player named. |
| Does the maintainer's failure reproduce? | **Yes, sometimes.** B-late missed 1/3, and the 101k smoke run missed too. |
| Do links + rule close the P2-late gap? | **In count, yes:** C 3/3 vs A 3/3 vs B 2/3. One run is not evidence. |
| Do links cause over-reading? | **No:** 0/6 archive opens on P3. |
| What does only inline give? | Callbacks in scenes that don't name the NPC, like the gear check. |

## Limits

- n = 3 per cell; one model.
- Single-turn probes. The late play is one user message, not real assistant turns.
- The fixture is synthetic and small: 10 sessions, 6 KB, against 129 KB in a long real campaign.
- **Best case for B:** the index label "Gull Ford, the night crossing" matched the player's words. An NPC met somewhere else (Hesk in a Saltmere market) has no index trigger; C's NPC-row link still would. Not tested.
- **Link writing at save is not tested:** the links were hand-written into the fixture.
- Keyword scoring is coarse. Implied facts don't count (a coughing child), and one "eel" hit was an eel-basket in the scenery; no verdict changed.
- Runs used `--restricted` and condensed SKILL.md rules, not the full skill.

## What it suggests for #104

1. **Index labels are the trigger.** Save should write each session's places and returning NPCs into its label.
2. **Links are cheap insurance against the miss, but use short anchors.** Full-heading links grow with every mention and cost as much as a small archive here. A block ID or `S4` per row costs far less.
3. **The next test:** an NPC returning away from the indexed place, at n ≥ 10, with links written by the DM at save.
4. **Keep inline as the default.** Only inline gives unprompted callbacks in unrelated scenes.

## Replication

Round 1's own harness (hand-written links, arms A–C) is not included. Round 2's harness in [`scripts/research/cold-archive/`](../../../scripts/research/cold-archive/) reuses its world and its late transcript (`gen_transcript.py`), and writes every tag with the shipped script; see [README.md](README.md).
