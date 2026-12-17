#!/usr/bin/env python3
"""Tables for round2-findings.md from a run's results.jsonl (tag 'main').

    python3 summarize.py --work <dir>          # reads <dir>/results.jsonl
    python3 summarize.py --file <results.jsonl>
"""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path
from statistics import mean

TARGETS = {"T1": "Hesk, at the indexed place", "T2": "Oswin, away from his place",
           "T3": "Sallow, role-only in archive", "T4": "Cold Harrow, unlabelled place"}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default="main")
    ap.add_argument("--work", type=Path, help="the folder run_experiment.py wrote to")
    ap.add_argument("--file", type=Path, help="results file (default: <work>/results.jsonl)")
    a = ap.parse_args()
    if not (a.file or a.work):
        ap.error("give --work or --file")
    path = a.file or a.work / "results.jsonl"
    rows = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
    rows = [r for r in rows if r.get("tag") == a.tag]
    bad = [r["run_id"] for r in rows if r.get("error") or r.get("errors")]
    ok = [r for r in rows if not (r.get("error") or r.get("errors"))]
    print(f"{len(rows)} runs, {len(bad)} errored: {bad}\n")
    cells = defaultdict(list)
    for r in ok:
        cells[(r["probe"], r["length"], r["arm"])].append(r)

    print("| Target | Length | Arm | Opened archive | Read the target session | Used the facts | Facts per answer |")
    print("|---|---|---|---|---|---|---|")
    for probe, label in TARGETS.items():
        for length in ("fresh", "late"):
            for arm in ("B", "C", "D"):
                rs = cells.get((probe, length, arm), [])
                if not rs:
                    continue
                n = len(rs)
                print(f"| {probe} {label} | {length} | {arm} | {sum(r['opened_archive_probe'] for r in rs)}/{n} | "
                      f"{sum(r['saw_target_probe'] for r in rs)}/{n} | {sum(bool(r['used_facts']) for r in rs)}/{n} | "
                      f"{mean(r['n_facts'] for r in rs):.1f} |")
    print()
    print("| Arm | " + " | ".join(f"{p} used (fresh+late)" for p in TARGETS) + " | PC opened archive |")
    print("|---|" + "---|" * (len(TARGETS) + 1))
    for arm in ("B", "C", "D"):
        cols = []
        for p in TARGETS:
            rs = [r for r in ok if r["arm"] == arm and r["probe"] == p]
            cols.append(f"{sum(bool(r['used_facts']) for r in rs)}/{len(rs)}")
        pc = [r for r in ok if r["arm"] == arm and r["probe"] == "PC"]
        print(f"| {arm} | " + " | ".join(cols) + f" | {sum(r['opened_archive_probe'] for r in pc)}/{len(pc)} |")
    print()
    print("| Arm | Context after load (fresh) | Context at probe, late | Probe output tokens | Archive read at load |")
    print("|---|---|---|---|---|")
    for arm in ("B", "C", "D"):
        rs = [r for r in ok if r["arm"] == arm]
        fr = [r for r in rs if r["length"] == "fresh"]
        la = [r for r in rs if r["length"] == "late"]
        f = lambda xs, k: f"{mean(x[k] for x in xs if x.get(k) is not None):,.0f}" if xs else "-"
        print(f"| {arm} | {f(fr, 'context_after_load')} | {f(la, 'context_at_probe')} | "
              f"{f(rs, 'probe_output_tokens')} | {sum(r['opened_archive_load'] for r in rs)}/{len(rs)} |")
    print()
    print(f"Total runs: {len(rows)}; reported cost: ${sum(r.get('cost_usd') or 0 for r in rows):.2f}")
    print(f"user plugins seen: {sorted({tuple(r.get('user_plugins') or []) for r in rows})}; "
          f"hook events: {sum(r.get('hook_events') or 0 for r in rows)}; "
          f"tool sets: {sorted({tuple(r.get('tools') or []) for r in rows})}; "
          f"models: {sorted({str(r.get('model')) for r in rows})}")


if __name__ == "__main__":
    main()
