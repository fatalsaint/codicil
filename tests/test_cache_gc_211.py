#!/usr/bin/env python3
"""The build cache must be garbage collected (issue #211).

Live failure: the fleet's build wrapper keys one cargo target dir per
worktree path (~2.5-3G each - every attempt, review round, merge clone),
and nothing removed them. The cache reached 166G, filled /home to 100%,
the runner died writing its journal (OSError 28), and an in-flight
integration gate died compiling serde. Recovery: a manual prune of 94
orphaned dirs (148G).

Fix: a periodic sweep in the runner tick. Live worktree dirs under the
state root are encoded with the wrapper's key rule (the decode direction
is lossy for paths with literal dashes); target dirs matching nothing
live and untouched inside the grace window are deleted; an LRU cap trims
the rest as a backstop. Only dirs under target/ are touched.

Run: python3 tests/test_cache_gc_211.py
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic_fleet import cache_gc  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}


class NoAgents:
    """Backend with no sessions: the tick must still sweep the cache."""
    name = "none"

    def available(self):
        return True

    def list_sessions(self):
        return []

    def live(self, name):
        return False

    def terminate(self, name):
        pass
BIN = str(REPO / "bin" / "codic")

FAILURES: list[str] = []

CAP_TMPL = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[models.cheap]
family = "c"
provider = "p"
cost = "free"
agent_model = "local/cheap"
agent = "oc"
[roles.implementer]
models = ["cheap"]
[harness]
idle_grace_secs = 0
cache_gc_interval_secs = 0
{cache}
[coding_agents.oc]
launch = ["opencode", "run"]
cli_model = false
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-211-"))
    try:
        fn(tmp)
        print(f"  ok  {name}")
    except AssertionError as e:
        FAILURES.append(f"{name}: {e}")
        print(f"  FAIL {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILURES.append(f"{name}: unexpected {type(e).__name__}: {e}")
        print(f"  ERR  {name}: unexpected {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def mkdir(path: Path, size: int = 0, *, age: float = 7200.0,
          now: float | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    if size:
        (path / "f").write_bytes(b"x" * size)
    ts = (time.time() if now is None else now) - age
    os.utime(path, (ts, ts))
    return path


def t_key_matches_wrapper(tmp):
    # key=${root//\\//-}; key=${key#-}  (literal dashes survive)
    assert cache_gc.key_for("/home/fatal/ninox/state/worktrees/T01-e1") == \
        "home-fatal-ninox-state-worktrees-T01-e1"


def t_sweep_deletes_orphans_keeps_live(tmp):
    state = tmp / "state"
    live = state / "worktrees" / "T01-e1"
    live.mkdir(parents=True)
    (state / "merges").mkdir()
    merge = state / "merges" / "T01-abc-def"
    merge.mkdir()
    cache = tmp / "cache"
    now = time.time()
    mkdir(cache / "target" / cache_gc.key_for(live), now=now)
    mkdir(cache / "target" / cache_gc.key_for(merge), now=now)
    dead = mkdir(cache / "target" / "home-gone-project", now=now)
    (cache / "rustc").mkdir()
    (cache / "rustc" / "keep").write_text("shared cache, not ours")
    deleted = cache_gc.sweep(cache, state, grace_secs=3600, now=now)
    assert deleted == ["home-gone-project"], deleted
    assert not dead.exists()
    assert (cache / "target" / cache_gc.key_for(live)).exists(), \
        "a live worktree's cache dir must survive"
    assert (cache / "target" / cache_gc.key_for(merge)).exists()
    assert (cache / "rustc" / "keep").exists(), "sweep must stay in target/"


def t_grace_protects_active_builds(tmp):
    state = tmp / "state"
    state.mkdir()
    cache = tmp / "cache"
    now = time.time()
    fresh = mkdir(cache / "target" / "home-x-wt-fresh", age=60, now=now)
    old = mkdir(cache / "target" / "home-x-wt-old", age=7200, now=now)
    deleted = cache_gc.sweep(cache, state, grace_secs=3600, now=now)
    assert deleted == ["home-x-wt-old"], deleted
    assert fresh.exists(), "a dir touched inside the grace window is building"
    assert not old.exists()


def t_lru_cap_backstop(tmp):
    state = tmp / "state"
    (state / "worktrees").mkdir(parents=True)
    cache = tmp / "cache"
    now = time.time()
    dirs = {}
    for n, age in (("d", 3000), ("e", 2000), ("f", 1000)):
        wt = state / "worktrees" / n
        wt.mkdir()
        dirs[n] = mkdir(cache / "target" / cache_gc.key_for(wt),
                        size=100, age=age, now=now)
    # all three are live: only the cap may trim them, oldest first,
    # until the total fits (300 -> 200 -> 100 <= 150)
    deleted = cache_gc.sweep(cache, state, max_bytes=150, grace_secs=0, now=now)
    assert deleted == [dirs["d"].name, dirs["e"].name], deleted
    assert not dirs["d"].exists() and not dirs["e"].exists()
    assert dirs["f"].exists()


def t_no_cap_no_trim(tmp):
    state = tmp / "state"
    state.mkdir()
    cache = tmp / "cache"
    now = time.time()
    live = state / "worktrees" / "W"
    live.mkdir(parents=True)
    d = mkdir(cache / "target" / cache_gc.key_for(live), size=100, now=now)
    deleted = cache_gc.sweep(cache, state, max_bytes=0, grace_secs=3600, now=now)
    assert deleted == []
    assert d.exists()


def t_runner_sweeps_on_tick(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    cache = tmp / "cache"
    f.capacity_path.write_text(CAP_TMPL.format(
        cache=f'cache_root = "{cache}"\ncache_grace_secs = 3600'))
    c = Controller(f)
    r = Runner(c, NoAgents(), cwd=str(f.repo), bin_path=BIN)
    live = f.state / "worktrees" / "T01-e1"
    live.mkdir(parents=True)
    now = time.time()
    mkdir(cache / "target" / cache_gc.key_for(live), now=now)
    dead = mkdir(cache / "target" / "home-gone-project", now=now)
    report = r.tick()
    assert report["cache_gc"] == ["home-gone-project"], report["cache_gc"]
    assert not dead.exists() and (cache / "target" /
                                  cache_gc.key_for(live)).exists()


def t_disabled_without_cache_root(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP_TMPL.format(cache=""))
    c = Controller(f)
    r = Runner(c, NoAgents(), cwd=str(f.repo), bin_path=BIN)
    report = r.tick()
    assert report["cache_gc"] == []


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_") and callable(fn):
            check(name, fn)
    print("ALL PASSED" if not FAILURES else f"\nFAILED ({len(FAILURES)}):")
    for f_ in FAILURES:
        print(f"  - {f_}")
    sys.exit(1 if FAILURES else 0)
