#!/usr/bin/env python3
"""Matched replay-count bench for the notification-tail prune.

Builds a disposable fixture (300 tickets, one quarantined ticket so a
decision is open, one declared project objective, notifications
disabled), then measures full journal replays + wall time for
`Runner._sync_decisions()` calls and for full idle ticks, alternating
base/candidate in separate subprocesses. Fixture generation and copy
setup are excluded from timing. Output: JSON run lines + AGGREGATEs.
"""
from __future__ import annotations

import argparse
import json
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CAP = """
[pool]
global = 4
[providers.p]
available = true
quota = "available"
[models.i]
family = "i"
provider = "p"
cost = "free"
[models.g]
family = "g"
provider = "p"
cost = "free"
[roles.implementer]
models = ["i"]
[roles.integrator]
models = ["g"]
"""

OBJECTIVES = ('[[objective]]\nid = "project"\ntitle = "P"\nkind = "project"\n'
              'spec = "SPEC.md"\nacceptance = ["true"]\n')

MAINT = {"role": "maintainer", "id": "bench"}


def build_fixture(dest: Path) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
    from codic.controller import Controller
    from codic.paths import Codic
    dest.mkdir(parents=True, exist_ok=True)
    f = Codic(dest / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    f.objectives_path.write_text(OBJECTIVES)
    f.repo.mkdir(parents=True, exist_ok=True)
    (f.repo / "README.md").write_text("base\n")
    (f.repo / "SPEC.md").write_text("# Spec\n")
    subprocess.run(["git", "-C", str(f.repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(f.repo), "branch", "-M", "main"], check=True)
    subprocess.run(["git", "-C", str(f.repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(f.repo), "-c", "user.email=t@e",
                    "-c", "user.name=t", "commit", "-qm", "base"], check=True)
    c = Controller(f)

    def mkadd(tid):
        return {"id": tid, "title": tid, "role": "implementer",
                "question": "Q?", "acceptance": "true",
                "files": [f"{tid}.py"], "deps": [], "priority": 0}
    for b in range(3):
        c.propose(f"bulk-{b}",
                  adds=[mkadd(f"T{b*100+i:04d}") for i in range(100)],
                  amends=[], actor=MAINT)
    c.quarantine("q-1", "T0000", reason="fixture", actor=MAINT)


def measure_one(src: Path, fixture: Path) -> dict:
    sys.path.insert(0, str(src / "lib"))
    import codic.model as model_mod
    from codic.controller import Controller
    from codic.paths import Codic
    from codic_fleet.backend import MockBackend
    from codic_fleet.runner import Runner

    counts = {"n": 0}
    orig = model_mod.replay

    def counting(events):
        counts["n"] += 1
        return orig(events)
    model_mod.replay = counting

    work = Path(tempfile.mkdtemp(prefix="bench-prune-"))
    shutil.copytree(fixture, work / "proj")
    f = Codic(work / "proj" / ".codic")
    c = Controller(f)
    c.fleet_control("pause-op", admission="paused", actor=MAINT)
    r = Runner(c, MockBackend(f.sessions_dir), cwd=str(f.repo),
               bin_path=str(src / "bin" / "codic"))
    r._sync_decisions()  # warm: decision opens here
    sync_replays = []
    sync_ms = []
    for _ in range(5):
        counts["n"] = 0
        t0 = time.monotonic()
        r._sync_decisions()
        sync_ms.append((time.monotonic() - t0) * 1000.0)
        sync_replays.append(counts["n"])
    tick_replays = []
    tick_ms = []
    for _ in range(2):
        counts["n"] = 0
        t0 = time.monotonic()
        r.tick()
        tick_ms.append((time.monotonic() - t0) * 1000.0)
        tick_replays.append(counts["n"])
    shutil.rmtree(work, ignore_errors=True)
    return {
        "src": str(src),
        "sync_replays_per_call": round(statistics.median(sync_replays), 2),
        "sync_ms_median": round(statistics.median(sync_ms), 2),
        "tick_replays_per_tick": round(statistics.median(tick_replays), 2),
        "tick_ms_median": round(statistics.median(tick_ms), 2),
        "sync_replay_range": [min(sync_replays), max(sync_replays)],
        "tick_replay_range": [min(tick_replays), max(tick_replays)],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--build-fixture", default="")
    ap.add_argument("--fixture", default="")
    ap.add_argument("--src", default="")
    ap.add_argument("--base", default="")
    ap.add_argument("--cand", default="")
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--measure-one", action="store_true")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    here = Path(__file__).resolve().parent.parent
    if a.build_fixture:
        build_fixture(Path(a.build_fixture))
        print(json.dumps({"built": a.build_fixture}))
        return 0
    fixture = Path(a.fixture)
    if a.measure_one:
        print(json.dumps(measure_one(Path(a.src or here), fixture)))
        return 0
    pairs = [("base", a.base), ("cand", a.cand)] if (a.base or a.cand) \
        else [("src", a.src or str(here))]
    collected = {label: [] for label, _ in pairs}
    for i in range(a.runs):
        for label, src in pairs:
            if not src:
                continue
            cmd = [sys.executable, "-B", str(Path(__file__).resolve()),
                   "--measure-one", "--src", src, "--fixture", str(fixture)]
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=900)
            if p.returncode != 0:
                print(json.dumps({"side": label, "run": i,
                                  "error": p.stderr[-400:]}))
                return 1
            row = json.loads(p.stdout.strip().splitlines()[-1])
            collected[label].append(row)
            print(json.dumps({"side": label, "run": i, **row}), flush=True)
    aggs = {}
    for label, rows in collected.items():
        if not rows:
            continue
        aggs[label] = {
            "runs": len(rows),
            "sync_replays_per_call_median": round(statistics.median(
                [r["sync_replays_per_call"] for r in rows]), 2),
            "sync_ms_median": round(statistics.median(
                [r["sync_ms_median"] for r in rows]), 2),
            "tick_replays_per_tick_median": round(statistics.median(
                [r["tick_replays_per_tick"] for r in rows]), 2),
            "tick_ms_median": round(statistics.median(
                [r["tick_ms_median"] for r in rows]), 2),
        }
        print("AGGREGATE " + json.dumps({"side": label, **aggs[label]}),
              flush=True)
    if a.out:
        Path(a.out).write_text(json.dumps(
            {"runs": collected, "aggregates": aggs}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
