# Cold-Archive Research

The replay tests behind the opt-in cold archive (`cold_archive: on`, `/dm:dnd cold-archive on|off`). With the flag on, the Continuity Archive moves out of `state.md` into `continuity-archive.md`, read on demand. `state.md` keeps one `### Session N — date — label` heading per archived session as an index. Each NPC row in `npcs.md` and each place in `world.md` that an archived entry names, or links, is tagged `(archive: S4, S9)`: at the end of a row, or on the line under a place heading.

## The question

The archive is the DM's long memory: inline, it is why an NPC from session 4 can come back in session 20 and remember the party without anyone asking. Once it is read only on demand, the DM has to decide to go and look, and in practice it often doesn't (issue #7). Does an index, or a tag on the row of the NPC who just walked in, make the DM look?

## Two rounds

- **[round1-findings.md](round1-findings.md)**: 54 runs. Inline archive (A) vs index only (B) vs index plus hand-written links on NPC and place rows (C), on an explicit recap, an unprompted callback at the indexed place, and a control. The index triggered lookups when its label named the player's place; it missed once late in a long context. Full-heading links cost as many tokens as the archive, so the shipped tags are short.
- **[round2-findings.md](round2-findings.md)**: 90 runs on tags written by `migrate_continuity_archive.py`. Index only (B) vs tags from a plain archive (C) vs tags from an archive that links names, aliases included (D). Four targets are chosen where an index label can't help.

## Headline (round 2, runs that used the archived facts, fresh + late)

| Target | B: index only | C: tags | D: tags + links |
|---|---|---|---|
| T1 NPC at the indexed place | 5/6 | 6/6 | 6/6 |
| T2 NPC met somewhere else | 1/6 | 6/6 | 6/6 |
| T3 NPC named only by role ("the gaunt pilgrim") | 1/6 | 0/6 | 6/6 |
| T4 place the label doesn't name | 0/6 | 6/6 | 6/6 |

- **Cost:** 25 tags add about 200 tokens at load, against about 2.4k for the archive they point to.
- **Control:** no arm opened the archive on an unrelated gear check (0/18), and none read it at load (0/90).
- **Untagged rows:** C did no better than B on T3. Once rows carry tags, an untagged row may read as "nothing archived". `migrate_continuity_archive.py --check` now names untagged NPC rows whose role word an entry uses, so the alias can be linked (`[[Name|alias]]`) or tagged by hand.

## Limits

- n = 3 per cell (6 per target per arm), one model (claude-sonnet-5-5), single-turn probes. The "late" context is one ~75k-token user message, not real assistant turns.
- A small synthetic fixture: 10 archived sessions, about 7 KB, against 129 KB of `state.md` in one long real campaign.
- Since round 2, a place heading's tag sits on the line below the heading instead of at its end, so the heading stays the place's name for the graph and for heading links. The rebuilt fixture differs from the tested one only there and in the rule's wording ("tagged"); it was not rerun.
- D's links were written into the fixture, not by a DM at save. Whether a DM writes `[[Name|alias]]` reliably is untested.
- Scoring is by keyword lists fixed before the runs; every miss scored 0, and every hit was spot-checked.

## How to rerun

The harness is in [`scripts/research/cold-archive/`](../../../scripts/research/cold-archive/). It needs the `claude` CLI and makes real model calls (90 runs, at most 3 at a time). `<work>` is any folder outside the repo:

    cd scripts/research/cold-archive
    python3 build_fixture.py --work <work>            # arms B, C, D; C and D tagged by the shipped script
    python3 gen_transcript.py --work <work>           # the late transcript; generated, so it differs per run
    python3 run_experiment.py --work <work> --check   # leak check: no archived fact in the load set or transcript
    python3 run_experiment.py --work <work> --runs 3 --tag main [--watch <file>]
    python3 summarize.py --work <work>

`fixture-src/` holds the invented campaign. The generated arms (`<work>/fixture/`), the transcript, the per-run stream logs (`<work>/raw/`) and `results.jsonl` are reproducible output and are not committed. `--watch` names a file whose mtime must stay unchanged during the runs, such as the text log of a display serving a real game on the same machine.
