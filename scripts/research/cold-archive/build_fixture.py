#!/usr/bin/env python3
"""Round 2: build arms B, C, D from one source, with every tag written by the
skill's own migrate_continuity_archive.py (never by hand).

    C  plain-text archive -> the script's --on run (moves the archive, writes tags)
    D  the same archive with NPC and place names as [[links]] (aliases included)
       -> the script's --on run
    B  arm C with the tags removed by a deterministic regex (the script has no
       switch to skip tagging); asserted byte-identical to the untagged source,
       which also shows the script changed nothing else in npcs.md / world.md.

The script runs in the work folder: DND_CAMPAIGN_ROOT=<work>/anchor-<variant>,
HOME=<work>/anchor-home, DND_RUNTIME_DIR unset. Backups it leaves next to the
files are not copied into the fixture (they hold the full archive).

    python3 build_fixture.py --work <dir> [--repo <checkout>]

Writes <work>/fixture/arm-{B,C,D}/ and <work>/fixture/anchor-log.txt. --repo is
the checkout whose script and SKILL.md rules are tested (default: this one).

Exits non-zero if the tag conditions for the four targets fail.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE / "fixture-src"
REPO = HERE.parents[2]
NAME = "the-salt-ledger"
OUT = Path()  # set from --work in main()
# A tag at the end of a row, or alone on the line under a place heading.
TAG = re.compile(r"[ \t]*\(archive:[^()]*\)(?=[ \t]*\|?[ \t]*$)", re.MULTILINE)
TAG_LINE = re.compile(r"^[ \t]*\(archive:[^()]*\)[ \t]*\n", re.MULTILINE)


def strip_tags(text: str) -> str:
    return TAG.sub("", TAG_LINE.sub("", text))


def sessions(body: str) -> set[int]:
    """Every session a tag body lists, ranges included (`S1-S3, S7`)."""
    out: set[int] = set()
    for item in body.split(","):
        m = re.fullmatch(r"\s*S(\d+)(?:\s*[-–]\s*S?(\d+))?\s*", item)
        if m:
            out.update(range(int(m.group(1)), int(m.group(2) or m.group(1)) + 1))
    return out

# (file, row prefix, session that must be tagged, tagged in C?, tagged in D?)
TARGETS = {
    "T1 Hesk Varlow (npc)": ("npcs.md", "| Hesk Varlow |", 4, True, True),
    "T1 Gull Ford (place)": ("world.md", "### Gull Ford", 4, True, True),
    "T2 Oswin Thale (npc)": ("npcs.md", "| Oswin Thale |", 2, True, True),
    "T3 Sallow Penn (npc)": ("npcs.md", "| Sallow Penn |", 7, False, True),
    "T4 Cold Harrow (place)": ("world.md", "### Cold Harrow", 3, True, True),
}


def render(text: str, linked: bool) -> str:
    def sub(m: re.Match) -> str:
        target, alias = m.group(1), m.group(2)
        if linked:
            return f"[[{target}|{alias}]]" if alias else f"[[{target}]]"
        return alias or target
    return re.sub(r"\{\{([^}|]+)(?:\|([^}]+))?\}\}", sub, text)


def dm_prompt(wt: Path) -> str:
    skill = (wt / "skills/dnd/SKILL.md").read_text(encoding="utf-8")
    rules = [l for l in skill.splitlines()
             if l.startswith("  - **For a specific past event:**")
             or l.startswith("  - **With `cold_archive: on`:**")]
    assert len(rules) == 2, rules
    cmds = (wt / "skills/dnd/SKILL-commands.md").read_text(encoding="utf-8")
    m = re.search(r"(Off, `## Continuity Archive` stays in `state.md`.*?before narrating\.)", cmds)
    assert m, "cold-archive paragraph not found in SKILL-commands.md"
    dm = (SRC / "dm.base.md").read_text(encoding="utf-8")
    dm = dm.replace("{{PAST_EVENT_AND_TAG_RULES}}", "\n".join(rules) + "\n")
    dm = dm.replace("{{COLD_SECTION}}", m.group(1))
    assert "{{" not in dm
    return dm


def anchor(variant: str, linked: bool, work: Path, wt: Path, log: list[str]) -> Path:
    root = work / f"anchor-{variant}"
    camp = root / "campaigns" / NAME
    if root.exists():
        shutil.rmtree(root)
    (camp / "characters").mkdir(parents=True)
    home = work / "anchor-home"
    home.mkdir(exist_ok=True)
    archive = render((SRC / "archive.src.md").read_text(encoding="utf-8"), linked)
    state = (SRC / "state.base.md").read_text(encoding="utf-8").replace(
        "{{ARCHIVE_SECTION}}", "\n## Continuity Archive\n\n" + archive)
    (camp / "state.md").write_text(state, encoding="utf-8")
    shutil.copy(SRC / "world.base.md", camp / "world.md")
    shutil.copy(SRC / "npcs.base.md", camp / "npcs.md")
    shutil.copy(SRC / "session-log.md", camp / "session-log.md")
    for f in (SRC / "characters").iterdir():
        shutil.copy(f, camp / "characters" / f.name)
    env = {k: v for k, v in os.environ.items() if k not in ("DND_CAMPAIGN_ROOT", "DND_RUNTIME_DIR")}
    env.update(DND_CAMPAIGN_ROOT=str(root), HOME=str(home), CLAUDE_SKILL_DIR=str(wt / "skills/dnd"))
    script = wt / "skills/dnd/scripts/migrate_continuity_archive.py"
    p = subprocess.run([sys.executable, str(script), NAME, "--on", "--yes"], env=env,
                       capture_output=True, encoding="utf-8", cwd=work)
    log += [f"== anchor {variant} (linked={linked}): exit {p.returncode}", p.stdout, p.stderr]
    if p.returncode != 0:
        raise SystemExit(f"anchor {variant} failed:\n{p.stdout}\n{p.stderr}")
    return camp


def copy_campaign(camp: Path, dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    for p in sorted(camp.rglob("*")):
        rel = p.relative_to(camp)
        if p.is_dir() or "backup" in p.name:
            continue
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(p, dest / rel)


def row(path: Path, prefix: str) -> str:
    """The row starting with prefix; for a heading, with its tag line under it."""
    lines = path.read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        if line.startswith(prefix):
            below = lines[i + 1] if line.startswith("#") and i + 1 < len(lines) else ""
            return line + (" " + below if below.lstrip().startswith("(archive:") else "")
    return ""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", required=True, type=Path,
                    help="folder for the generated fixture and the script's scratch runs")
    ap.add_argument("--repo", type=Path, default=REPO,
                    help="checkout whose script and rules to test (default: this one)")
    a = ap.parse_args()
    global OUT
    OUT = a.work / "fixture"
    wt = a.repo.resolve()
    commit = subprocess.run(["git", "-C", str(wt), "log", "-1", "--format=%h %s"],
                            capture_output=True, encoding="utf-8").stdout.strip()
    log = [f"repo: {wt.name}", f"commit: {commit}"]

    dm = dm_prompt(wt)
    for variant, arm, linked in (("plain", "C", False), ("linked", "D", True)):
        camp = anchor(variant, linked, a.work, wt, log)
        copy_campaign(camp, OUT / f"arm-{arm}" / "campaign")
    copy_campaign(OUT / "arm-C" / "campaign", OUT / "arm-B" / "campaign")
    for f in ("npcs.md", "world.md"):
        p = OUT / "arm-B" / "campaign" / f
        p.write_text(strip_tags(p.read_text(encoding="utf-8")), encoding="utf-8")
        src = (SRC / f"{f[:-3]}.base.md").read_text(encoding="utf-8")
        assert p.read_text(encoding="utf-8") == src, f"B's {f} is not the untagged source after stripping"
    for arm in "BCD":
        (OUT / f"arm-{arm}" / "dm-prompt.md").write_text(dm, encoding="utf-8")

    ok = True
    log.append("\n== target rows")
    for label, (f, prefix, sess, in_c, in_d) in TARGETS.items():
        for arm, want in (("B", False), ("C", in_c), ("D", in_d)):
            line = row(OUT / f"arm-{arm}" / "campaign" / f, prefix)
            m = re.search(r"\(archive:([^()]*)\)", line)
            tag = m.group(0) if m else "(no tag)"
            has = bool(m) and sess in sessions(m.group(1))
            good = has == want
            ok &= good
            log.append(f"{'ok ' if good else 'BAD'} {arm} {label}: {tag}")
    for arm in "B":
        for f in ("npcs.md", "world.md"):
            n = (OUT / f"arm-{arm}" / "campaign" / f).read_text(encoding="utf-8").count("(archive:")
            ok &= n == 0
            log.append(f"{'ok ' if n == 0 else 'BAD'} B {f}: {n} tags")
    log.append("\n== all tags, arm C vs D")
    for arm in "CD":
        for f in ("npcs.md", "world.md"):
            prev = ""
            for l in (OUT / f"arm-{arm}" / "campaign" / f).read_text(encoding="utf-8").splitlines():
                if "(archive:" in l:
                    base = TAG.sub("", l) if l.strip()[:9] != "(archive:" else prev
                    name = base.split("|")[1].strip() if base.startswith("|") else base.split(":")[0].strip()
                    log.append(f"{arm} {f}: {name[:40]} {re.search(r'[(]archive:[^()]*[)]', l).group(0)}")
                prev = l
    text = "\n".join(log)
    (OUT / "anchor-log.txt").write_text(text + "\n", encoding="utf-8")
    print(text)
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
