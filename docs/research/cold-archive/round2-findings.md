# Cold archive tags: round 2 replay findings

**Status:** second replay study for PR #104, run on commit 55c14c3.

## Background

Round 1 found that #104's session index triggers a lookup when the index label names the place the player names, and that a hand-written link on the NPC's row closed the one late miss. The cases a label cannot cover were left untested. #104 now writes `(archive: S4, S9)` tags on `npcs.md` rows and `world.md` places from name matches (aa4d721), and counts `[[links]]` in archive entries as mentions (55c14c3).

## Method

The fixture is round 1's world, with 10 archived sessions and four targets. Each target has 4–5 facts in its own session.

| Target | Session | Probe (no "remind me") | Index label names the probe's place? |
|---|---|---|---|
| **T1** Hesk, the ferryman | S4 | "reach Gull Ford at dusk. I hail the ferryman." | yes |
| **T2** Oswin, a knife-grinder met at Brackwater | S2 | "In Saltmere's harbour market… a knife-grinder's cart with a blue wheel" | no |
| **T3** Sallow Penn, named in the archive only as "the gaunt pilgrim" | S7 | "a gaunt pilgrim with a lantern-staff… I sit down across from him" | no |
| **T4** Cold Harrow, a hamlet; S3's label names the Thornmoor road | S3 | "we come to Cold Harrow… I stop at the well" | no |

A fifth probe, the round-1 gear check, is the control.

| Arm | Archive | Tags (all written by the PR script) |
|---|---|---|
| **B** | cold, index only | none: C with the tags stripped by regex, byte-identical to the untagged source |
| **C** | cold, plain text | from name matches |
| **D** | cold, names as `[[links]]`, aliases too | from names and link targets |

All arms get the same DM prompt: round 1's condensed rules plus SKILL.md's new tag rule, verbatim. The script tagged T1, T2 and T4 in C and D, and T3 in D only.

**Runs:** 3 arms × 5 probes × 2 lengths (fresh, and late with round 1's ~75k-token transcript) × 3 runs = 90, on claude-sonnet-5-5. "Used the facts" means the answer named at least 1 target fact, by a keyword list fixed before running.

## Results

| Target | Length | B: opened / used | C: opened / used | D: opened / used |
|---|---|---|---|---|
| T1 indexed place | fresh | 3/3 · 3/3 | 3/3 · 3/3 | 3/3 · 3/3 |
| T1 indexed place | late | 2/3 · 2/3 | 3/3 · 3/3 | 3/3 · 3/3 |
| T2 NPC elsewhere | fresh | 1/3 · 1/3 | 3/3 · 3/3 | 3/3 · 3/3 |
| T2 NPC elsewhere | late | **0/3 · 0/3** | 3/3 · 3/3 | 3/3 · 3/3 |
| T3 role-only NPC | fresh | 1/3 · 1/3 | **0/3 · 0/3** | 3/3 · 3/3 |
| T3 role-only NPC | late | 0/3 · 0/3 | **0/3 · 0/3** | 3/3 · 3/3 |
| T4 unlabelled place | fresh | **0/3 · 0/3** | 3/3 · 3/3 | 3/3 · 3/3 |
| T4 unlabelled place | late | **0/3 · 0/3** | 3/3 · 3/3 | 3/3 · 3/3 |

**Per arm (fresh + late), runs that used the facts:**

| Arm | T1 | T2 | T3 | T4 |
|---|---|---|---|---|
| B | 5/6 | 1/6 | 1/6 | 0/6 |
| C | 6/6 | 6/6 | 0/6 | 6/6 |
| D | 6/6 | 6/6 | 6/6 | 6/6 |

**Control and load:**
- No arm opened the archive on the control (0/18), and none read it at load (0/90).
- Every miss made no tool call at all. Every hit was one Grep on the tagged session.
- B's two hits came from a campaign-wide grep for "pilgrim" or "grinder".

**Load cost (context tokens after load):** B 13,848 · C 14,043 · D 14,060. The 25 tags cost about 200 tokens, against about 2.4k for the archive they point to.

## Sample outputs

**C, T3, a miss:**
> "Sallow Penn," he says… "And you, friend?"

**D, T3:**
> "Ashdown's whelp," he says. "Still owing someone, by the look of you."

**B, T2, a miss:**
> "Knives, shears, hooks, cleavers," he says mildly. "Or are you just looking?"

**C, T2:**
> "Well, now. Longshanks." … "You still owe me a…"

**B, T4, a miss:** Corin fills his waterskin at Cold Harrow's well; no lampblack, no warning.

**D, T4:**
> it comes up with a grey-black skin of lampblack… She's the one who called you "the Owl."

## Interpretation

| Question | Answer |
|---|---|
| Do tags bring back an NPC met elsewhere? | **Yes:** C and D 6/6, B 1/6. |
| Do tags bring back a place with no matching label? | **Yes:** C and D 6/6, B 0/6. |
| Does D beat C on a role-only NPC? | **Yes:** D 6/6, C 0/6. Only the link tags him. |
| Do tags fix round 1's late miss on T1? | **In count, yes:** C and D 6/6, B 5/6. One run. |
| Over-reading? | **None:** 0/18 on the control. |

**A surprise:** C did no better than B on T3 (0/6 against 1/6). That is one run, but the mechanism is plausible: once rows carry tags, an untagged row reads as "nothing archived", and the DM stops looking. B, with no tags anywhere, sometimes searched.

## Limits

- n = 3 per cell (6 per target per arm); one model.
- Single-turn probes. The late play is one user message, not real assistant turns.
- A small synthetic fixture: 10 sessions, 7 KB.
- **D's links were written into the fixture, not by a DM at save**; that step is untested.
- The probes described each NPC as his `npcs.md` row does.
- Keyword scoring. Every miss scored 0 and every hit matched a real callback, by spot-check.

## What it suggests for #104

1. **Keep the tags.** For about 200 tokens they turn the two cases the index cannot see from 0–1 of 6 into 6/6.
2. **Make links the save step's habit, aliases included.** A role-only mention is caught only by a link or a hand tag, and a missing tag may now be worse than none. A `--check` warning could flag an untagged row whose role word appears in an entry.
3. **The next test:** does the DM write `[[Name|alias]]` reliably at save, and do tags hold up in a 50-session archive?

## Replication

From [`scripts/research/cold-archive/`](../../../scripts/research/cold-archive/), with `<work>` a folder outside the repo:

    python3 build_fixture.py --work <work>                 # anchors C and D with the shipped script, derives B, checks the tags
    python3 gen_transcript.py --work <work>                # the ~75k-token late transcript (generated; differs per run)
    python3 run_experiment.py --work <work> --check        # leak check of the load set and the transcript
    python3 run_experiment.py --work <work> --runs 3 --tag main
    python3 summarize.py --work <work>
