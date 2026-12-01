"""codic.board — regenerate BOARD.md (L1) and the Census section of STATE.md.

Rules (SPEC 5.7): parse every ticket or fail naming the file; refuse on a
ticket in an unknown directory; enforce budgets; write via tmp+rename.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from . import state as S
from . import ticket as T
from .config import BUDGET_BOARD, BUDGET_CENSUS, STATE_DIRS

STATE_ORDER = ("doing", "held", "review", "reviewed", "ready", "blocked", "done")

# The board budgets the ACTIVE fleet (issue #10): done tickets collapse to a
# count line so cumulative history can never starve the working set. Callers
# pass render_states per call, or swap this module global; the default is
# read at call time (issue #13), so both work.
RENDER_STATES = ("doing", "held", "review", "reviewed", "ready", "blocked")


def _age_days(path: Path) -> int:
    mtime = path.stat().st_mtime
    return max(0, int((datetime.now(timezone.utc).timestamp() - mtime) // 86400))


def _objectives(f) -> list[str]:
    """#69: the project-authored Objectives bullets of STATE.md, rendered on
    the board so every boot sees what the fleet is for before any ticket."""
    if not f.law_path.exists():
        return []
    m = re.search(r"^## Objectives\s*\n(.*?)(?=^## |\Z)",
                  f.law_path.read_text(errors="replace"), re.M | re.S)
    if not m:
        return []
    return [l.rstrip() for l in m.group(1).splitlines() if l.strip().startswith("- ")]


def _liveness(f, tickets: list[dict]) -> list[str]:
    """#70: ready work + free capacity + no recent dispatch = named reason.
    Nominal lanes quietly run serially when nothing complains; this surfaces
    the stall with its exact blocker. Surface only - the board never
    auto-dispatches to satisfy utilization."""
    ready = [t for t in tickets if t["_state"] == "ready"
             and not (t.get("blocked-by") or [])]
    if not ready:
        return []
    roster = S.roster_load(f)
    free: dict[str, int] = {}
    for role in sorted({str(t.get("role")) for t in ready}):
        try:
            cap = int(f.role_cfg(role)["count"])
        except Exception:
            continue
        held = sum(1 for e in roster.values() if e.get("role") == role)
        if cap > held:
            free[role] = cap - held
    if not free:
        return []
    after = int((f.cfg.get("watchdog") or {}).get("after_secs") or 0)
    disp = sorted(f.dispatch_dir.glob("*.md"), key=lambda p: p.stat().st_mtime) \
        if f.dispatch_dir.exists() else []
    if disp and datetime.now(timezone.utc).timestamp() - disp[-1].stat().st_mtime < after:
        return []
    res = S.resource_state(f)
    open_asks = set()
    if f.asks_dir.exists():
        for ap in f.asks_dir.glob("*.md"):
            atext = ap.read_text(errors="replace")
            if re.search(r"^status:\s*open\s*$", atext, re.M):
                m = re.search(r"^ticket:\s*(\S+)", atext, re.M)
                if m:
                    open_asks.add(m.group(1))
    lines = []
    for t in sorted(ready, key=lambda x: int(x["id"])):
        if str(t.get("role")) not in free:
            continue
        blockers = []
        r = t.get("resource")
        if r and str(r) in res:
            blockers.append(f"resource {r} held by {res[str(r)]['holder']}")
        if str(t["id"]) in open_asks:
            blockers.append("open ask pending")
        lines.append(f"- {t['id']} ({t['role']}, free {free[str(t.get('role'))]}): "
                     + ("; ".join(blockers) if blockers else
                        "no blocker named: ready work waits while a slot is free "
                        "— dispatch it or record why"))
    return lines


def _coverage(f, tickets: list[dict]) -> list[str]:
    """#87: per-objective coverage - active / ready / blocked / none - by
    keyword match between the objective bullet and ticket title/question.
    Coverage is NOT advancement: a line of active tickets says work points
    here, never that the objective moved. That claim belongs to
    progress-evidence (6.15), not the board."""
    objs = [re.sub(r"^-\s*", "", o) for o in _objectives(f)]
    if not objs:
        return []
    stop = {"the", "and", "for", "with", "from", "into", "onto", "under",
            "over", "its", "their", "this", "that", "what", "when", "how",
            "now", "not", "but", "are", "was", "has", "have", "will", "via"}
    lines = ["## objective coverage", "",
             "work pointing at each objective; coverage is not advancement (6.10)"]
    for o in objs:
        words = {w.strip(".,;:()").lower() for w in o.split()} - stop
        words = {w for w in words if len(w) > 3}
        hits = []
        for t in tickets:
            if t["_state"] == "done":
                continue
            text = (str(t.get("title", "")) + " " + str(t.get("question", ""))).lower()
            if any(w in text for w in words):
                hits.append(t)
        active = [t for t in hits if t["_state"] in ("doing", "held", "review", "reviewed")]
        ready = [t for t in hits if t["_state"] == "ready"]
        blocked = [t for t in hits if t["_state"] == "blocked"]
        if active:
            state = f"active {', '.join(sorted(str(t['id']) for t in active))}"
        elif ready:
            state = f"ready {', '.join(sorted(str(t['id']) for t in ready))}"
        elif blocked:
            state = f"blocked {', '.join(sorted(str(t['id']) for t in blocked))}"
        else:
            state = "none - no work points at this objective"
        lines.append(f"- {o[:70]}: {state}")
    lines.append("")
    return lines


def build_board(f, tickets: list[dict], render_states: tuple | None = None) -> str:
    if render_states is None:
        # late binding: a def-time default would freeze the global and
        # silently ignore callers who swap it (issue #13)
        render_states = RENDER_STATES
    lines = [f"# BOARD — {f.repo.name} fleet",
             f"generated {S.now_utc()} by `codic board`; do not edit", "",
             "## objectives", ""]
    obj = _objectives(f)
    lines += obj if obj else [
        "- none declared: until this block names the goal and its number, "
        "the newest ticket is the de facto objective (6.10)"]
    lines.append("")
    if obj:
        lines += _coverage(f, tickets)
    live = _liveness(f, tickets)
    if live:
        lines += ["## idle capacity", ""] + live + [""]
    by_state: dict[str, list[dict]] = {d: [] for d in STATE_ORDER}
    for t in tickets:
        by_state.setdefault(t["_state"], []).append(t)
    for st in list(STATE_ORDER) + [s for s in by_state if s not in STATE_ORDER]:
        rows = by_state.get(st) or []
        if not rows or st not in render_states:
            continue
        lines.append(f"## {st} ({len(rows)})")
        lines.append("")
        lines.append("| ticket | role | worktree | question | age |")
        lines.append("| --- | --- | --- | --- | --- |")
        for t in sorted(rows, key=lambda x: int(x["id"])):
            q = str(t["question"]).replace("|", "\\|")
            lines.append(f"| {t['id']} | {t['role']} | {t.get('worktree', '')} | {q} | {_age_days(Path(t['_path']))}d |")
        lines.append("")
    hidden = [(st, rows) for st, rows in by_state.items() if rows and st not in render_states]
    if hidden:
        summary = ", ".join(f"{st}: {len(rows)}" for st, rows in sorted(hidden))
        lines.append(f"## closed: {summary}")
        lines.append("")
        lines.append("rows omitted by design: the board budgets the active fleet; "
                     "counts live in the STATE.md Census.")
        lines.append("")
    open_asks = []
    if f.asks_dir.exists():
        for ap in sorted(f.asks_dir.glob("*.md")):
            atext = ap.read_text(errors="replace")
            if not re.search(r"^status:\s*open\s*$", atext, re.M):
                continue
            aq = atext.split("\n\n", 1)[-1].strip().splitlines()
            atk = (re.search(r"^ticket:\s*(\S+)", atext, re.M) or [None, "?"])[1]
            ats = (re.search(r"^asked:\s*(\S+)", atext, re.M) or [None, ""])[1]
            age_s = None
            for fmt in ("%Y%m%dT%H%M%S-%f", "%Y%m%dT%H%M%SZ"):
                try:
                    age_s = datetime.now(timezone.utc).timestamp() - datetime.strptime(
                        ats, fmt).replace(tzinfo=timezone.utc).timestamp()
                    break
                except ValueError:
                    continue
            open_asks.append((ap.stem, atk, (aq[0][:70] if aq else ""), age_s))
    if open_asks:
        try:
            stale_after = float(f.cfg["watchdog"].get("after_secs") or 0)
        except Exception:
            stale_after = 0
        lines.append(f"## decisions pending (6.8): {len(open_asks)}")
        lines.append("")
        for stem, atk, aq, age_s in open_asks:
            stale = ("  STALE (older than the watchdog interval)"
                     if stale_after and age_s is not None and age_s > stale_after else "")
            lines.append(f"- `{stem}` ticket {atk}: {aq}{stale}")
        lines.append("")
        lines.append("`codic answer <ask> \"<decision>\"` closes one; the queue is the "
                     "human's inbox, not the orchestrator's to answer.")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _critical_path(tickets: list[dict]) -> list[str]:
    """One line per active (doing/held/review) ticket, with its unmet blockers."""
    by_id = {t["id"]: t for t in tickets}
    active = [t for t in tickets if t["_state"] in ("doing", "held", "review")]
    active.sort(key=lambda t: (t["_state"] != "doing", -_age_days(Path(t["_path"]))))
    out = []
    for t in active[:8]:
        blockers = [b for b in t.get("blocked-by", [])
                    if by_id.get(str(b), {}).get("_state") not in ("done", None)
                    or str(b).startswith("resource:")]
        extra = f" blocked-by: {','.join(map(str, blockers))}" if blockers else ""
        out.append(f"- {t['id']} [{t['_state']}] {t['role']}: {t['title']}{extra}")
    return out


def build_census(f, tickets: list[dict], roster: dict, backend) -> str:
    counts = {d: 0 for d in STATE_DIRS}
    for t in tickets:
        counts[t["_state"]] = counts.get(t["_state"], 0) + 1
    lines = []
    lines.append(f"generated {S.now_utc()} by `codic board`")
    lines.append("")
    lines.append("| " + " | ".join(STATE_DIRS) + " |")
    lines.append("| " + " | ".join("---" for _ in STATE_DIRS) + " |")
    lines.append("| " + " | ".join(str(counts[d]) for d in STATE_DIRS) + " |")
    lines.append("")
    pins = S.pins_load(f)
    results = S.gate_results(f)
    if pins or results:
        lines.append("gates:")
        for name in sorted(set(pins) | set(results)):
            pinned = "pinned" if name in pins else "UNPINNED"
            if name in pins and not pins[name].get("defect_sha256"):
                pinned += ", unfalsified"
            r = results.get(name)
            verdict = "unrun"
            if r:
                verdict = ("PASS" if r.get("pass") else "FAIL") + \
                          ("" if r.get("sha_ok", True) else " (hash mismatch!)") + \
                          (", provisional" if r.get("provisional") else "")
            lines.append(f"- {name}: {pinned}, {verdict}")
        lines.append("")
    cp = _critical_path(tickets)
    if cp:
        lines.append("critical path:")
        lines += cp
        lines.append("")
    res = S.resource_state(f)
    if res:
        lines.append("resources:")
        for name, r in res.items():
            lines.append(f"- {name}: open, held by {r['holder']}")
        for name in _declared_resources(f):
            if name not in res:
                lines.append(f"- {name}: closed")
        lines.append("")
    lines.append("roster:")
    if roster:
        live = {}
        if backend is not None:
            try:
                live = backend.list_agents()
            except Exception:
                live = {}
        for name in sorted(roster):
            r = roster[name]
            st = live.get(name, {}).get("state", "absent")
            lines.append(f"- {name} ({r.get('role', '?')}, {r.get('agent', '?')}): {st}")
    else:
        lines.append("- (empty; `codic launch <role>`)")
    wakes = _wake_registrations(f)
    if wakes:
        lines.append("")
        lines.append("wake registrations (running detached jobs):")
        for job, name in wakes.items():
            lines.append(f"- {job} -> {name}")
    wd = _armed_watchdogs(f)
    if wd:
        lines.append("")
        lines.append("watchdogs armed (silent-agent insurance):")
        for wid, (target, wake) in wd.items():
            lines.append(f"- {wid}: {wake} watches {target}")
    return "\n".join(lines).rstrip() + "\n"


def _armed_watchdogs(f) -> dict:
    out = {}
    if f.watches_dir.exists():
        for w in sorted(f.watches_dir.glob("*.watch")):
            if (f.watches_dir / (w.stem + ".result")).exists() or \
               (f.watches_dir / (w.stem + ".cancelled")).exists():
                continue
            try:
                reg = json.loads(w.read_text())
                out[w.stem] = (reg["target"], reg["wake"])
            except Exception:
                out[w.stem] = ("?", "?")
    return out


def _declared_resources(f) -> set[str]:
    out = set()
    for t_dir in f.queue.iterdir() if f.queue.exists() else []:
        if not t_dir.is_dir():
            continue
        for p in t_dir.glob("*.md"):
            try:
                t = T.load(p)
                r = str(t.get("resource", ""))
                if r:
                    out.add(r)
            except T.TicketError:
                pass
    return out


def _wake_registrations(f) -> dict:
    out = {}
    if f.runs_dir.exists():
        for w in sorted(f.runs_dir.glob("*.wake")):
            if (f.runs_dir / (w.stem + ".result")).exists():
                continue
            try:
                out[w.stem] = json.loads(w.read_text())["wake"]
            except Exception:
                out[w.stem] = "?"
    return out


def run_board(f, backend=None, quiet: bool = False, write: bool = True) -> list[str]:
    """Regenerate both artifacts. Returns budget report lines; raises SystemExit
    on parse failures, unknown directories, or budget violations.

    write=False renders and budget-checks without touching a single file
    (issue #9): no BOARD.md, no Census in STATE.md, no ledger checkpoint.
    Library callers and tests measure with that; the CLI writes."""
    if write:
        ok, why = S.chain_verify(f, f.ledger_path)
        if not ok:
            raise SystemExit(f"codic board: refusing to regenerate, ledger chain broken: {why}")
    tickets, errors = T.all_tickets(f.queue)
    if errors:
        raise SystemExit("codic board: unparseable tickets:\n  " +
                         "\n  ".join(f"{p}: {e}" for p, e in errors))
    for d in (f.queue.iterdir() if f.queue.exists() else []):
        if d.is_dir() and d.name not in STATE_DIRS and d.name not in ("..", "."):
            stray = list(d.glob("*.md"))
            if stray and d.name not in ("scenarios", "gates"):
                raise SystemExit(f"codic board: ticket files in unknown directory {d}")
    board = build_board(f, tickets)
    n_board = f.tokens(board)
    if n_board > BUDGET_BOARD:
        raise SystemExit(f"codic board: BOARD.md is {n_board} tokens, budget {BUDGET_BOARD}. "
                         "The board renders the active fleet only, so the active set itself "
                         "is over budget: finish, park, or split active tickets "
                         "(done tickets no longer render rows).")
    if write:
        S.atomic_write(f.board_path, board)
    census = build_census(f, tickets, S.roster_load(f), backend)
    n_census = f.tokens(census)
    if n_census > BUDGET_CENSUS:
        raise SystemExit(f"codic board: Census is {n_census} tokens, budget {BUDGET_CENSUS}. "
                         "Compress the roster or archive finished work.")
    if write:
        S.set_census(f, census)
        S.chain_checkpoint(f, f.ledger_path)
    report = [f"BOARD.md {n_board}/{BUDGET_BOARD} tokens",
              f"Census {n_census}/{BUDGET_CENSUS} tokens",
              f"tickets parsed: {len(tickets)}"]
    if not quiet:
        for line in report:
            print(line)
    return report
