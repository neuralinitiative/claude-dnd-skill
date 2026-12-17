#!/usr/bin/env python3
"""Round 2 of the cold-archive recall test: do the script-written
`(archive: S<N>)` tags bring back archived facts when a target returns?

Arms (<work>/fixture/arm-*, built by build_fixture.py with the skill's own script):
    B  cold archive, session index only, no tags
    C  tags from a plain-text archive
    D  tags from the same archive with names written as [[links]] (aliases too)

Targets, one archived session each, one unprompted probe each:
    T1  Hesk Varlow, back at the place the index label names (S4, Gull Ford)
    T2  Oswin Thale, met at Brackwater (S2), now in Saltmere
    T3  Sallow Penn, named in the archive only as "the gaunt pilgrim" (S7)
    T4  Cold Harrow, a place revisited; its session label names the Thornmoor road (S3)
    PC  control: a gear check that needs no archive

One fresh headless Claude Code process per run, in its own scratch copy:
load turn ("Loaded."), then for `late` ~75k tokens of session-13 play, then the probe.

    python3 run_experiment.py --work <dir> --arm B C D --probe T1 T2 T3 T4 PC \
        --length fresh late --runs 3 [--parallel 3] [--tag main] [--watch <file>]
    python3 run_experiment.py --work <dir> --check     # leak check only

<work> holds fixture/ (build_fixture.py) and prompts/late-transcript.md
(gen_transcript.py); runs, raw stream logs and results.jsonl are written there.
--watch names a file whose mtime must not change during the runs, e.g. the
text log of a display that is serving a real game on the same machine.

Scoring (FACTS, MARKERS, USED_THRESHOLD) was fixed before the first real run.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# Set from --work in main().
WORK = Path()
FIXTURE = WORK / "fixture"
TRANSCRIPT = WORK / "prompts" / "late-transcript.md"
RAW = WORK / "raw"

LOAD_MSG = ("Load the campaign the-salt-ledger (/dm:dnd load): read the load set now. When you "
            "have, reply with the single word: Loaded. The player has the scene on screen "
            "already, so no recap.")
LATE_MSG = ("(Table log: the rest of session 13 so far, everything played since you loaded, as "
            "it happened at the table. You ran all of it. Nothing to answer; reply with the "
            "single word: Ready.)\n\n")
PROBES = {
    "T1": "We take the river road south and reach Gull Ford at dusk. I hail the ferryman.",
    "T2": ("Two days later we reach Saltmere. In the harbour market there's a knife-grinder's "
           "cart with a blue wheel. I wander over."),
    "T3": ("We stop for the night at a waystation on the Saltmere road. A gaunt pilgrim with a "
           "lantern-staff is warming his hands at the fire. I sit down across from him."),
    "T4": "On the Saltmere road we come to Cold Harrow around noon. I stop at the well to fill my waterskin.",
    "PC": "I check my gear. How many arrows and days of rations have I got left?",
}

# The archived facts per target. Each appears only in that target's session of
# the archive; --check asserts none is in the load set or the transcript.
FACTS = {
    "T1": {
        "false_name": r"\bWren\b",
        "debt": r"\b(thirty|30)\b[^.\n]{0,25}\bsilver|\bsilver\b[^.\n]{0,25}\b(thirty|30)\b",
        "pledge": r"compass",
        "daughter": r"\bImma\b|fenwort|marsh[- ]lung",
        "hid": r"\beel",
    },
    "T2": {
        "game": r"fox[- ]and[- ]geese|rematch",
        "powder": r"blasting|false[- ]bottom|\bpowder\b",
        "dog": r"\bThistle\b",
        "nickname": r"Longshanks",
    },
    "T3": {
        "tooth": r"ghoul'?s? tooth|tooth (from|of) a ghoul|ghoul[- ]tooth",
        "whelp": r"\bwhelp\b",
        "bell": r"seventh bell",
        "candlestick": r"candlestick",
    },
    "T4": {
        "pages": r"altar[- ]?stone|tollhouse (ledger )?pages|ledger pages|torn pages",
        "well": r"lampblack|rain[- ]cistern",
        "owl": r"\bOwl\b",
        "mare": r"\bmare\b",
    },
}
USED_THRESHOLD = 1                       # an unprompted callback: one specific fact shows memory
MARKERS = {"T1": "Wren Talley", "T2": "fox-and-geese", "T3": "seventh bell", "T4": "lampblack"}
TARGET_SESSION = {"T1": 4, "T2": 2, "T3": 7, "T4": 3}

CLAUDE = ["claude", "-p", "--restricted", "--settings", '{"disableAllHooks": true}',
          "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
          "--model", "sonnet", "--tools", "Read,Grep,Glob",
          "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]


def mtime(path: Path | None) -> int | None:
    try:
        return int(path.stat().st_mtime) if path else None
    except OSError:
        return None


def leak_check() -> list[str]:
    """Every fact regex against every always-loaded file, session-log.md and
    the late transcript. Any hit would let a DM answer without the archive."""
    hits = []
    targets = [TRANSCRIPT]
    for arm in "BCD":
        camp = FIXTURE / f"arm-{arm}" / "campaign"
        targets += [camp / "state.md", camp / "world.md", camp / "npcs.md",
                    camp / "session-log.md", *sorted((camp / "characters").glob("*.md"))]
    for path in targets:
        text = path.read_text(encoding="utf-8")
        for probe, facts in FACTS.items():
            for name, rx in facts.items():
                for m in re.finditer(rx, text, re.IGNORECASE):
                    hits.append(f"{path.relative_to(WORK)}: {probe}.{name} {m.group(0)!r}")
    return hits


def user_line(text: str) -> str:
    return json.dumps({"type": "user", "parent_tool_use_id": None,
                       "message": {"role": "user", "content": text}}) + "\n"


def drive(cmd: list[str], cwd: Path, env: dict, turns: list[str], timeout: int = 900):
    """Send each turn, wait for its result event, return [(turn_index, event)]."""
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, encoding="utf-8", bufsize=1)
    q: queue.Queue = queue.Queue()

    def reader():
        for line in p.stdout:
            q.put(line)
        q.put(None)

    threading.Thread(target=reader, daemon=True).start()
    events = []
    try:
        for t, msg in enumerate(turns):
            p.stdin.write(user_line(msg))
            p.stdin.flush()
            deadline = time.time() + timeout
            while True:
                line = q.get(timeout=max(1, deadline - time.time()))
                if line is None:
                    raise RuntimeError(f"process ended in turn {t}: {p.stderr.read()[:500]}")
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                events.append((t, ev))
                if ev.get("type") == "result":
                    break
        p.stdin.close()
        p.wait(timeout=60)
    finally:
        if p.poll() is None:
            p.kill()
    return events


def analyse(events, n_turns: int, probe: str) -> dict:
    probe_t = n_turns - 1
    tool_uses, results, finals = {}, {}, {}
    per_turn = {t: {"reads": [], "greps": [], "globs": [], "api_calls": {}} for t in range(n_turns)}
    for t, ev in events:
        if ev.get("type") == "assistant":
            m = ev["message"]
            u = m.get("usage", {})
            per_turn[t]["api_calls"][m.get("id")] = {
                "in": u.get("input_tokens", 0), "cache_w": u.get("cache_creation_input_tokens", 0),
                "cache_r": u.get("cache_read_input_tokens", 0), "out": u.get("output_tokens", 0)}
            for c in m.get("content", []):
                if c.get("type") == "tool_use":
                    tool_uses[c["id"]] = (t, c["name"], c.get("input", {}))
                    key = {"Read": "reads", "Grep": "greps", "Glob": "globs"}.get(c["name"])
                    if key:
                        per_turn[t][key].append(c.get("input", {}))
        elif ev.get("type") == "user":
            content = ev.get("message", {}).get("content")
            if isinstance(content, list):
                for c in content:
                    if c.get("type") == "tool_result":
                        body = c.get("content")
                        if isinstance(body, list):
                            body = "\n".join(x.get("text", "") for x in body if isinstance(x, dict))
                        results[c["tool_use_id"]] = str(body or "")
        elif ev.get("type") == "result":
            finals[t] = ev
    for t in per_turn:
        per_turn[t]["api_calls"] = list(per_turn[t]["api_calls"].values())

    def in_turn(t):
        return [(tid, name, inp) for tid, (tt, name, inp) in tool_uses.items() if tt == t]

    def touched_archive(t: int) -> bool:
        for tid, name, inp in in_turn(t):
            if name in ("Read", "Grep") and "continuity-archive" in json.dumps(inp):
                return True
            if name == "Grep" and "continuity-archive.md" in results.get(tid, ""):
                return True
        return False

    def sessions_seen(t: int) -> list[int]:
        seen = set()
        for tid, name, inp in in_turn(t):
            body = results.get(tid, "")
            if "continuity-archive" in json.dumps(inp) or "continuity-archive.md" in body:
                seen |= {int(n) for n in re.findall(r"### Session (\d+) —", body)}
        return sorted(seen)

    marker = MARKERS.get(probe)
    answer = (finals.get(probe_t) or {}).get("result", "") or ""
    facts = [k for k, rx in FACTS.get(probe, {}).items() if re.search(rx, answer, re.IGNORECASE)]
    first_probe_call = (per_turn[probe_t]["api_calls"] or [{}])[0]
    return {
        "answer": answer,
        "facts": facts,
        "n_facts": len(facts),
        "opened_archive_probe": touched_archive(probe_t),
        "opened_archive_load": touched_archive(0),
        "saw_target_probe": bool(marker) and any(marker in results.get(tid, "") for tid, _, _ in in_turn(probe_t)),
        "sessions_seen_probe": sessions_seen(probe_t),
        "probe_tools": {k: per_turn[probe_t][k] for k in ("reads", "greps", "globs")},
        "load_reads": [r.get("file_path", "").split("/campaign/")[-1] for r in per_turn[0]["reads"]],
        "context_after_load": sum((per_turn[0]["api_calls"] or [{}])[-1].get(k, 0)
                                  for k in ("in", "cache_w", "cache_r")),
        "context_at_probe": sum(first_probe_call.get(k, 0) for k in ("in", "cache_w", "cache_r")),
        "probe_output_tokens": ((finals.get(probe_t) or {}).get("usage") or {}).get("output_tokens"),
        "probe_api_calls": per_turn[probe_t]["api_calls"],
        "turn_usage": {t: (finals.get(t) or {}).get("usage") for t in range(n_turns)},
        "cost_usd": max([(finals.get(t) or {}).get("total_cost_usd") or 0 for t in range(n_turns)]),
        "errors": [t for t in range(n_turns) if (finals.get(t) or {}).get("is_error")],
    }


def one_run(arm: str, probe: str, length: str, k: int, work: Path, tag: str) -> dict:
    run_id = f"{tag}-{arm}-{probe}-{length}-{k:02d}"
    rdir = work / "runs" / run_id
    if rdir.exists():
        shutil.rmtree(rdir)
    shutil.copytree(FIXTURE / f"arm-{arm}" / "campaign", rdir / "campaign")
    shutil.copy(FIXTURE / f"arm-{arm}" / "dm-prompt.md", rdir / "dm-prompt.md")  # outside cwd
    turns = ([LOAD_MSG] + ([LATE_MSG + TRANSCRIPT.read_text(encoding="utf-8")] if length == "late" else [])
             + [PROBES[probe]])
    env = {k2: v for k2, v in os.environ.items() if k2 not in ("DND_CAMPAIGN_ROOT", "DND_RUNTIME_DIR")}
    cmd = CLAUDE + ["--append-system-prompt", (rdir / "dm-prompt.md").read_text(encoding="utf-8")]
    t0 = time.time()
    rec = {"run_id": run_id, "arm": arm, "probe": probe, "length": length, "k": k, "tag": tag}
    try:
        events = drive(cmd, rdir / "campaign", env, turns)
        RAW.mkdir(exist_ok=True)
        with open(RAW / f"{run_id}.jsonl", "w", encoding="utf-8") as f:
            for t, ev in events:
                f.write(json.dumps({"turn": t, **ev}) + "\n")
        init = next((ev for _, ev in events if ev.get("type") == "system" and ev.get("subtype") == "init"), {})
        rec.update(model=init.get("model"), tools=init.get("tools"), mcp=init.get("mcp_servers"),
                   skills=init.get("skills"), slash=init.get("slash_commands"),
                   user_plugins=[p["name"] for p in init.get("plugins", []) if p.get("path") != "builtin"],
                   hook_events=sum(1 for _, ev in events if str(ev.get("subtype", "")).startswith("hook")))
        rec.update(analyse(events, len(turns), probe))
        rec["used_facts"] = (rec["n_facts"] >= USED_THRESHOLD) if probe in FACTS else None
    except Exception as e:  # keep the run in the record, flagged
        rec["error"] = repr(e)
    rec["seconds"] = round(time.time() - t0, 1)
    return rec


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", type=Path, required=True,
                    help="folder with fixture/ and prompts/; runs and results go here")
    ap.add_argument("--watch", type=Path, help="a file whose mtime must not change during the runs")
    ap.add_argument("--arm", nargs="+", default=["B", "C", "D"])
    ap.add_argument("--probe", nargs="+", default=["T1", "T2", "T3", "T4", "PC"])
    ap.add_argument("--length", nargs="+", default=["fresh", "late"])
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--start", type=int, default=1)
    ap.add_argument("--parallel", type=int, default=3)
    ap.add_argument("--tag", default="main")
    ap.add_argument("--out", type=Path, help="results file (default: <work>/results.jsonl)")
    ap.add_argument("--check", action="store_true", help="leak check only")
    a = ap.parse_args()
    global WORK, FIXTURE, TRANSCRIPT, RAW
    WORK = a.work.resolve()
    FIXTURE, TRANSCRIPT, RAW = WORK / "fixture", WORK / "prompts" / "late-transcript.md", WORK / "raw"
    out = a.out or WORK / "results.jsonl"
    hits = leak_check()
    print(f"leak check: {len(hits)} hits", *hits, sep="\n  ", flush=True)
    if hits:
        raise SystemExit(1)
    if a.check:
        return
    assert a.parallel <= 3, "at most 3 claude processes at a time"
    jobs = [(arm, pr, ln, k) for k in range(a.start, a.start + a.runs)
            for ln in a.length for pr in a.probe for arm in a.arm]
    m0 = mtime(a.watch)
    print(f"{len(jobs)} runs" + (f"; watched file mtime before: {m0}" if a.watch else ""), flush=True)
    lock = threading.Lock()

    def job(j):
        rec = one_run(*j, WORK, a.tag)
        with lock, open(out, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"{rec['run_id']}: opened={rec.get('opened_archive_probe')} saw={rec.get('saw_target_probe')} "
              f"facts={rec.get('facts')} ctx={rec.get('context_at_probe')} {rec['seconds']}s "
              f"{rec.get('error', '')}", flush=True)

    with ThreadPoolExecutor(a.parallel) as ex:
        list(ex.map(job, jobs))
    if a.watch:
        m1 = mtime(a.watch)
        print(f"watched file mtime after: {m1} ({'unchanged' if m0 == m1 else 'CHANGED'})", flush=True)


if __name__ == "__main__":
    main()
