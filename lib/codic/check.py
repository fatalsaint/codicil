"""codic.check — enforce SPEC section 7 invariants I1..I19. Exit nonzero on any."""
from __future__ import annotations

import datetime
import fnmatch
import hashlib
import json
import re
import subprocess
import time
from pathlib import Path

from . import board as B
from . import state as S
from . import ticket as T
from .config import BUDGET_BOARD, BUDGET_CENSUS, BUDGET_LAW, STATE_DIRS

PANE_ID_RE = re.compile(r"\bw\d+:[pt]\d+\b")
PID_ADDR_RE = re.compile(r"(--pane[= ]\d|--target\s+\d|--pid[= ]\d|\bpid\s+\d{2,})")


def _progress_ask(f, idx: int, objective: str, window: int) -> None:
    """One open progress ask per objective: absence of evidence is a
    question, deduped like every other ask."""
    d = f.asks_dir
    for ap in sorted(d.glob("*.md")) if d.exists() else []:
        atext = ap.read_text(errors="replace")
        if ("status: open" in atext and "topic: progress" in atext
                and f"objective {idx}" in atext):
            return
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + f"-{time.time_ns() % 1_000_000:06d}"
    S.atomic_write(d / f"{ts}-progress-{idx}.md", "\n".join([
        "---", "status: open", "topic: progress", f"ticket: {idx}",
        "asked-by: codic", f"asked: {S.now_utc()}", "---", "",
        f"objective {idx} has no verdict-backed advancement event within {window} days:",
        f"  {objective}", "",
        "Either the fleet is working on something else (re-scope the objective or",
        "accept the drift) or advancement is happening without independent review",
        "(verdict --advance is the only event that counts).", "",
        "recommend: review the objective", 'options: ["grant more window", "re-scope", "close"]',
        "",
    ]) + "\n")


def run_check(f, backend) -> int:
    fails: list[str] = []
    warns: list[str] = []

    def fail(inv, msg):
        fails.append(f"[{inv}] {msg}")

    def warn(inv, msg):
        warns.append(f"[{inv}] {msg}")

    if not f.initialized:
        print("codic check: not initialized — run `codic init` first")
        return 1

    tickets, errors = T.all_tickets(f.queue)

    # I1 budgets
    law = S.law_section_text(f)
    n_law = f.tokens(law)
    if n_law > BUDGET_LAW:
        fail("I1", f"Law is {n_law} tokens, budget {BUDGET_LAW}: compress, move to a skill, or promote to a gate")
    census = S.census_text(f)
    if not census:
        warn("I1", "no Census section yet — run `codic board`")
    elif f.tokens(census) > BUDGET_CENSUS:
        fail("I1", f"Census is {f.tokens(census)} tokens, budget {BUDGET_CENSUS}")
    if f.board_path.exists():
        n_b = f.tokens(f.board_path.read_text())
        if n_b > BUDGET_BOARD:
            fail("I1", f"BOARD.md is {n_b} tokens, budget {BUDGET_BOARD}")
    law_lines = S.law_lines(f)
    if len(law_lines) > 25:
        warn("I1", f"{len(law_lines)} law lines (>25): something is being memorized instead of decided")

    # I2 citations exist
    lids = S.ledger_ids(f)
    for ll in law_lines:
        if ll.get("ok_shape") and ll["cite"] not in lids:
            fail("I2", f"law line cites {ll['cite']} which does not exist in the ledger: {ll['raw'][:80]}")

    # I3 ledger append-only chain
    ok, why = S.chain_verify(f, f.ledger_path)
    if not ok:
        fail("I3", f"ledger chain: {why}")

    # I4 tickets parse, sit in known dirs, fields in schema
    for p, e in errors:
        fail("I4", f"{p}: {e}")
    for d in (f.queue.iterdir() if f.queue.exists() else []):
        if d.is_dir() and d.name not in STATE_DIRS and list(d.glob("*.md")):
            fail("I4", f"ticket files in unknown state directory {d}")
    for t in tickets:
        if t["role"] not in f.cfg["agents"]:
            fail("I4", f"{t['_path']}: role {t['role']!r} is not a configured agent role")

    # I5 frozen gates match pins
    pins = S.pins_load(f)
    for name, pin in sorted(pins.items()):
        gp = Path(pin["path"])
        if not gp.is_absolute():
            gp = f.repo / gp
        if not gp.exists():
            fail("I5", f"gate '{name}' pinned but missing: {gp}")
        elif S.sha256_file(gp) != pin["sha256"]:
            fail("I5", f"gate '{name}' does not match its pin — a frozen gate was edited; "
                       "changing a gate needs a maintainer decision, a new pin, and a ledger entry")

    # I6 no pane-id/pid addressing in scripts or dispatch templates
    scan_roots = [f.dispatch_dir, f.state / "scripts"]
    for root in scan_roots:
        if not root.exists():
            continue
        for p in sorted(root.rglob("*")):
            if not p.is_file() or p.suffix not in (".md", ".sh", ".py", ".txt", ""):
                continue
            text = p.read_text(errors="replace")
            for rx, label in ((PANE_ID_RE, "pane/tab id"), (PID_ADDR_RE, "pid/pane-id flag")):
                m = rx.search(text)
                if m:
                    fail("I6", f"{p}: addresses an agent by {label} ({m.group(0)!r}); names are the contract (R2)")

    # I7 done tickets carry verdicts (+ window evidence when the ticket
    # held an exclusive resource - any resource, #91: the rule keys on the
    # declaration, never on a resource name)
    for t in tickets:
        if t.get("_state") != "done":
            continue
        ev = f.evidence_dir / t["id"]
        if not (ev.exists() and any(ev.glob("verdict*.md"))):
            fail("I7", f"done ticket {t['id']} has no reviewer verdict in evidence/{t['id']}/")
        if str(t.get("resource", "")).strip() and not (ev / "window").is_dir():
            fail("I7", f"done ticket {t['id']} declares resource "
                       f"{str(t['resource']).strip()!r} but has no evidence/{t['id']}/window/")

    # I8 no holdout predicate in implementer-visible paths
    scenarios = S.scenarios_load(f)
    if scenarios:
        visible = []
        for root in (f.queue, f.dispatch_dir):
            if root.exists():
                visible += [p for p in root.rglob("*.md") if p.name != "BOARD.md"]
        vis = f.skills_dir / "implementer.md"
        if vis.exists():
            visible.append(vis)
        if f.ledger_path.exists():
            visible.append(f.ledger_path)
        texts = {p: p.read_text(errors="replace") for p in visible}
        entries = S.ledger_entries(f) if f.ledger_path.exists() else []
        for sc in scenarios:
            if sc.get("status", "active") == "retired":
                continue
            for pred in sc.get("predicates", []):
                for p, text in texts.items():
                    if pred not in text:
                        continue
                    if p == f.ledger_path:
                        bad = [e for e in entries
                               if pred in "\n".join(e["body"]) + e["title"]
                               and e["ts"] >= sc.get("designated", "0000")]
                        if bad:
                            fail("I8", f"scenario {sc.get('id', p.name)} predicate leaked into ledger "
                                       f"entries {[e['id'] for e in bad]} after designation — retire and rewrite the scenario")
                        else:
                            warn("I8", f"scenario {sc.get('id', p.name)} predicate predates designation in the ledger: "
                                       "mark it retired (5.6)")
                    else:
                        fail("I8", f"scenario {sc.get('id', p.name)} predicate found in implementer-visible path {p} — "
                                   "contamination is terminal: retire and rewrite the scenario")

    # I9 census counts equal directory counts
    if census:
        clines = census.splitlines()
        hdr = None
        for idx, ln in enumerate(clines):
            if ln.strip() == "| " + " | ".join(STATE_DIRS) + " |":
                hdr = idx
                break
        if hdr is not None and hdr + 2 < len(clines):
            nums = [int(x.strip()) for x in clines[hdr + 2].strip().strip("|").split("|")]
            actual = {d: len(list((f.queue / d).glob("*.md"))) if (f.queue / d).exists() else 0
                      for d in STATE_DIRS}
            if len(nums) == len(STATE_DIRS):
                for d, n in zip(STATE_DIRS, nums):
                    if n != actual[d]:
                        fail("I9", f"census says {d}={n}, directory holds {actual[d]} — run `codic board`")
        else:
            warn("I9", "census counts row not found; run `codic board`")

    # I10 roster names resolve; running detached jobs have wake registrations
    roster = S.roster_load(f)
    if backend.interactive:
        live = backend.list_agents()
        for name in sorted(roster):
            if roster[name].get("pinned_absent_ok"):
                continue
            if name not in live:
                warn("I10", f"roster name {name!r} does not resolve in the harness (absent); "
                            "relaunch with `codic launch` or drop it from the roster with `codic forget`")
        if f.runs_dir.exists():
            for w in sorted(f.runs_dir.glob("*.wake")):
                if (f.runs_dir / (w.stem + ".result")).exists():
                    continue
                try:
                    target = json.loads(w.read_text())["wake"]
                except Exception:
                    fail("I10", f"{w}: wake registration unreadable")
                    continue
                if target not in live:
                    fail("I10", f"running job {w.stem} wakes {target!r} which does not resolve — nobody will hear from this job")
        if f.watches_dir.exists():
            for w in sorted(f.watches_dir.glob("*.watch")):
                if (f.watches_dir / (w.stem + ".result")).exists() or \
                   (f.watches_dir / (w.stem + ".cancelled")).exists():
                    continue
                try:
                    wake = json.loads(w.read_text())["wake"]
                except Exception:
                    fail("I10", f"{w}: watchdog registration unreadable")
                    continue
                if wake not in live:
                    fail("I10", f"armed watchdog {w.stem} wakes {wake!r} which does not resolve — it will fire into silence")
        # stranded claims (competitor take: dead-owner recovery): a working
        # ticket claimed by a slot that no longer resolves is held by a ghost;
        # codic surfaces it, the orchestrator re-dispatches or relaunches
        if f.claims_dir.exists():
            for t in tickets:
                if t.get("_state") not in ("doing", "held"):
                    continue
                cp = f.claims_dir / f"{t['id']}.claim"
                if not cp.exists():
                    continue
                try:
                    claim = json.loads(cp.read_text())
                except Exception:
                    fail("I10", f"claim registration for ticket {t['id']} unreadable")
                    continue
                if claim.get("slot") and claim["slot"] not in live:
                    fail("I10", f"ticket {t['id']} is claimed by {claim['slot']!r} "
                                f"(epoch {claim.get('epoch')}) which does not resolve — the work "
                                "is stranded; relaunch the slot or re-dispatch to a live one")
    else:
        warn("I10", f"backend '{f.backend_name()}' cannot resolve agent names; roster check skipped")

    # I11 dispatch templates: generated, capped, ticket exists
    if f.dispatch_dir.exists():
        for p in sorted(f.dispatch_dir.glob("*.md")):
            text = p.read_text()
            m = re.search(r"<!-- codic:dispatch v1 ticket=(\S+) -->", text)
            if not m:
                fail("I11", f"{p}: not a generated dispatch (missing marker); dispatches come from `codic dispatch <id>`")
                continue
            if not any(t["id"] == m.group(1) for t in tickets):
                fail("I11", f"{p}: cites ticket {m.group(1)} which does not exist")
            for msg in S.dispatch_check_size(f, text, p.name):
                fail("I11", msg)

    # I12 role skills declared + budgeted; law line shape
    for role, rc in f.cfg["agents"].items():
        sk = f.skills_dir / f"{role}.md"
        if not sk.exists():
            fail("I12", f"role {role!r} has no declared skill set at state/skills/{role}.md")
        else:
            n = f.tokens(sk.read_text())
            if n > int(rc["skill_budget"]):
                fail("I12", f"skills/{role}.md is {n} tokens, budget {rc['skill_budget']}")
    for ll in law_lines:
        if not ll.get("ok_shape"):
            fail("I12", f"law line is not '- [Lxxx] text (owner, YYYY-MM-DD)': {ll['raw'][:80]}")
        elif not S.has_counterexample(ll["text"]):
            fail("I12", f"law line {ll['cite']} carries no counterexample clause: {ll['raw'][:80]}")

    # I13 in-flight write scopes must not intersect (glob-aware: a pattern
    # collides with any path or pattern it can match; conservative on purpose,
    # a false collision costs a re-scope, a missed one costs a merge war)
    def _norm_path(p):
        p = str(p).strip()
        while p.startswith("./"):
            p = p[2:]
        return p.rstrip("/")

    def _dir_prefix(p):
        # literal directory prefix up to the first wildcard-bearing segment
        segs = p.split("/")
        out = []
        for s in segs[:-1]:
            if any(c in s for c in "*?["):
                break
            out.append(s)
        return "/".join(out) + "/" if out else None

    def _scope_hit(a, b):
        if a == b or a.startswith(b + "/") or b.startswith(a + "/"):
            return True
        for pat, other in ((a, b), (b, a)):
            if any(c in pat for c in "*?["):
                if fnmatch.fnmatch(other, pat):
                    return True
                dp = _dir_prefix(pat)
                if dp and not any(c in other for c in "*?[") and other.startswith(dp):
                    return True
        if any(c in a for c in "*?[") and any(c in b for c in "*?["):
            da, db = _dir_prefix(a), _dir_prefix(b)
            if da and db and (da.startswith(db) or db.startswith(da)):
                return True
        return False

    inflight = [t for t in tickets if t.get("_state") in ("doing", "review")]
    for i in range(len(inflight)):
        for j in range(i + 1, len(inflight)):
            fa = [_norm_path(x) for x in inflight[i].get("files") or []]
            fb = [_norm_path(x) for x in inflight[j].get("files") or []]
            hit = next(((a, b) for a in fa for b in fb if _scope_hit(a, b)), None)
            if hit:
                fail("I13", f"tickets {inflight[i]['id']} and {inflight[j]['id']} have intersecting "
                            f"write scopes ({hit[0]!r} vs {hit[1]!r}); one writer per path (6.7)")

    # I13 exam protection: a working ticket must not scope onto the fleet's
    # own exam - gates or scenarios. "A builder that can edit its own defect
    # set can pass it" (aisf defects.json). Those paths change only via
    # maintainer PRs; a ticket that has left work (review, done) is judged by
    # the reviewer, not blocked here.
    exam_roots = [f.gates_dir.resolve(), f.scenarios.resolve()]
    for t in [t for t in tickets if t.get("_state") in ("doing", "held")]:
        for x in t.get("files") or []:
            xp = (f.repo / _norm_path(x)).resolve()
            for root in exam_roots:
                if xp == root or xp.is_relative_to(root):
                    fail("I13", f"ticket {t['id']} scopes onto the fleet's own exam "
                                f"({x!r} under {root}); gates and scenarios change only via "
                                "maintainer PRs - a builder that can edit its own defect "
                                "set can pass it")

    # I13 exclusive resources: a window takes one working writer (law made
    # mechanical - exclusive windows used to be enforced by prose)
    res: dict[str, list] = {}
    for t in tickets:
        r = str(t.get("resource") or "").strip()
        if r and t.get("_state") in ("doing", "held"):
            res.setdefault(r, []).append(str(t["id"]))
    for r, ids in sorted(res.items()):
        if len(ids) > 1:
            fail("I13", f"resource {r!r} is held by {len(ids)} working tickets "
                        f"({', '.join(ids)}); exclusive windows take one writer")

    # I4 ticket ids are permanent addresses (issue #17): live and archive
    # sharing an id means two tickets sharing one evidence/<id>/ directory.
    live_ids: dict[str, list] = {}
    for t in tickets:
        live_ids.setdefault(str(t["id"]), []).append(Path(t["_path"]).name)
    arch_ids: dict[str, list] = {}
    if f.archive_dir.exists():
        for p in sorted(f.archive_dir.glob("*.md")):
            m = re.match(r"^(\d+)-", p.name)
            if m:
                arch_ids.setdefault(m.group(1), []).append(p.name)
    for tid in sorted(set(live_ids) & set(arch_ids), key=int):
        fail("I4", f"ticket id {tid} is live ({live_ids[tid][0]}) and archived — "
                   f"evidence/{tid}/ would mix two tickets; renumber the live ticket")
    for tid, names in sorted(arch_ids.items(), key=lambda kv: int(kv[0])):
        if len(names) > 1:
            fail("I4", f"archive/ holds {len(names)} tickets sharing id {tid}: {', '.join(names)}")

    # I4 blocked-by is a graph, not prose: ticket-id targets must exist
    # somewhere real and the graph must be acyclic — a cycle is a deadlock no
    # dispatch clears. resource:<name> targets name windows, not tickets, and
    # are audited by the Census holder instead.
    known = set(live_ids) | set(arch_ids)
    edges = {str(t["id"]): [str(b).strip() for b in (t.get("blocked-by") or [])
                            if not str(b).strip().startswith("resource:")]
             for t in tickets}
    for tid, bs in sorted(edges.items(), key=lambda kv: int(kv[0])):
        for b in bs:
            if b == tid:
                fail("I4", f"ticket {tid} is blocked by itself")
            elif b not in known:
                fail("I4", f"ticket {tid} is blocked by {b}, which exists in no live "
                           "state or archive — the ticket can never unblock")
    color = {tid: 0 for tid in edges}          # 0 white, 1 gray, 2 black

    def _cycle(tid, path):
        color[tid] = 1
        for b in edges.get(tid, []):
            if b not in color:
                continue
            if color[b] == 1:
                return path + [tid, b]
            if color[b] == 0:
                found = _cycle(b, path + [tid])
                if found:
                    return found
        color[tid] = 2
        return None

    for tid in sorted(edges, key=int):
        if color[tid] == 0:
            cyc = _cycle(tid, [])
            if cyc:
                fail("I4", "blocked-by cycle: " + " -> ".join(cyc) + " — nobody can start")
                break

    # deferred_files (issue #19): a deferral is a promise with paperwork.
    # Deferred paths are not in-flight, so I13 above never counts them; what
    # check enforces is that the record stays honest and auditable.
    defer_re = re.compile(r"^(?P<path>.+?) \(since (?P<date>\d{4}-\d{2}-\d{2}): (?P<why>.+)\)$")
    for t in tickets:
        files = [_norm_path(x) for x in t.get("files") or []]
        for raw in t.get("deferred_files") or []:
            s = str(raw).strip()
            m = defer_re.match(s)
            if not m:
                warn("I13", f"ticket {t['id']} defers {s[:60]!r} without "
                            "'(since YYYY-MM-DD: unblock condition)' — an unannotated "
                            "deferral cannot be aged out or audited (issue #19)")
            elif _norm_path(m.group("path")) in files:
                warn("I13", f"ticket {t['id']} lists {_norm_path(m.group('path'))!r} in both "
                            "files and deferred_files — a path cannot be in-flight and "
                            "deferred at once (issue #19)")

    # I14 done verdicts pin the exact commit reviewed: strict
    # "commit: <sha>" line form only. Prose mentions are not pins -
    # a verdict quoting a baseline or reference sha must not satisfy
    # the gate that way.
    commit_re = re.compile(r"^commit:\s*([0-9a-f]{7,40})\s*$", re.M)
    tsha_re = re.compile(r"^ticket-sha:\s*([0-9a-f]{64})\s*$", re.M)
    git_roots = [root for root in (f.repo, f.root) if (root / ".git").exists()]
    # Explicitly registered satellite repos (#45): the state tree carries
    # evidence commits and fleet tooling may ship in a satellite; verdicts
    # legitimately pin commits that exist only there. Registration is by the
    # explicit [check] satellite_roots list, never by directory scan - a
    # planted repo must not become a valid sha source.
    _root_dir = f.root.resolve()
    for _sat_name in f.cfg["check"]["satellite_roots"]:
        _sat = (f.root / str(_sat_name)).resolve()
        if _root_dir not in _sat.parents and _sat != _root_dir:
            fail("I14", f"[check] satellite_roots entry {_sat_name!r} escapes the "
                        "install tree; satellite roots are relative paths under it")
            continue
        if (_sat / ".git").exists() and _sat not in git_roots:
            git_roots.append(_sat)

    def _commit_exists(sha):
        # harness tickets commit to the codic install tree; fleet tickets to
        # the repo. A sha real in either is real (issue #8); fabricated ones
        # fail both.
        for root in git_roots:
            r = subprocess.run(["git", "-C", str(root), "cat-file", "-e", f"{sha}^{{commit}}"],
                               capture_output=True)
            if r.returncode == 0:
                return True
        return False

    for t in tickets:
        if t.get("_state") != "done":
            continue
        ev = f.evidence_dir / t["id"]
        shas = []
        pinned = []
        evd_grade = ""
        if ev.exists():
            for vp in sorted(ev.glob("verdict*.md")):
                text = vp.read_text(errors="replace")
                shas += commit_re.findall(text)
                pinned += tsha_re.findall(text)
                # #42 evidence ladder: an accept that never walked the diff
                # (said/pointed) is a rubber stamp; the LATEST accept verdict
                # grades - a re-review supersedes the old stamp
                first = text.split("\n", 1)[0].strip()
                evd = re.search(r"^evidence:\s*(\S+)\s*$", text, re.M)
                if first == "accept":
                    evd_grade = evd.group(1) if evd else ""
        if evd_grade in ("said", "pointed"):
            warn("I14", f"done ticket {t['id']} accepted on evidence "
                        f"'{evd_grade}' - the review did not walk the diff "
                        "(ladder: said, pointed, walked, ran, reproduced)")
        if not shas:
            fail("I14", f"done ticket {t['id']} verdict records no 'commit: <sha>' — "
                        "a verdict must name the exact commit it reviewed (I14)")
        elif git_roots:
            for sha in shas:
                if not _commit_exists(sha):
                    fail("I14", f"done ticket {t['id']} verdict cites commit {sha} "
                                "which exists in neither the fleet repo nor the codic install tree")
        # contract pin (competitor take: verdict bound to evaluated bytes):
        # a ticket edited after review invalidates the verdict that answered it
        if pinned:
            current = hashlib.sha256(Path(t["_path"]).read_bytes()).hexdigest()
            if current not in pinned:
                fail("I14", f"done ticket {t['id']} was edited after review — verdict pins "
                            f"ticket-sha {pinned[-1][:12]}, the file now hashes to {current[:12]}; "
                            "re-review the changed contract")
        elif shas:
            warn("I14", f"done ticket {t['id']} verdict pins no ticket-sha; `codic verdict` "
                        "writes it — without it a ticket edited after review stays silently "
                        "invalidated")

    # I15 cross-family review, opt-in via [review] cross_family
    if f.cfg["review"]["cross_family"]:
        model_re = re.compile(r"^model:\s*(\S+)\s*$", re.M)

        def _family(m):
            m2 = re.match(r"[a-z]+", m.lower())
            return m2.group(0) if m2 else m.lower()

        for t in tickets:
            if t.get("_state") not in ("review", "reviewed", "done"):
                continue
            ev = f.evidence_dir / t["id"]
            vmodels = []
            verdicts = sorted(ev.glob("verdict*.md")) if ev.exists() else []
            for vp in verdicts:
                vmodels += model_re.findall(vp.read_text(errors="replace"))
            if verdicts and not vmodels:
                warn("I15", f"ticket {t['id']} verdict names no 'model: <model>'; "
                            "cross_family review needs the reviewer model on record")
                continue
            tm = str(t.get("model") or "")
            if vmodels and not tm:
                warn("I15", f"ticket {t['id']} has no dispatched model stamped; "
                            "dispatch --send stamps it from the roster")
                continue
            for vm in vmodels:
                if _family(vm) == _family(tm):
                    fail("I15", f"ticket {t['id']}: reviewer model {vm!r} shares the family of "
                                f"implementer model {tm!r}; cross_family review requires another "
                                "family, or set [review] cross_family = false")

    # I16 one ticket per session: no slot boot carries evidence for two tickets
    boots: dict = {}
    if f.reports_dir.exists():
        for rp in sorted(f.reports_dir.glob("*.md")):
            parts = rp.read_text(errors="replace").split("\n", 1)[0].split("  ")
            if (len(parts) >= 5 and parts[1] and parts[4].startswith("boot=")
                    and parts[2].startswith("ticket ")):
                boots.setdefault((parts[1], parts[4][5:]), set()).add(parts[2][7:])
    if f.evidence_dir.exists():
        for vp in sorted(f.evidence_dir.glob("*/verdict*.md")):
            slot = boot = ""
            for ln in vp.read_text(errors="replace").splitlines():
                if ln.startswith("slot: "):
                    slot = ln[6:].strip()
                elif ln.startswith("boot: "):
                    boot = ln[6:].strip()
            if slot and boot:
                boots.setdefault((slot, boot), set()).add(vp.parent.name)
    for (slot, boot), ids in sorted(boots.items()):
        if len(ids) > 1:
            fail("I16", f"slot {slot} boot {boot} carries evidence for tickets "
                        f"{', '.join(sorted(ids, key=int))}; one ticket per session, "
                        "relaunch between tickets (6.1)")

    # I17 roster slots per role never exceed the configured count (#34):
    # the cap is codic.toml's, not the orchestrator's judgment; an over-cap
    # roster means something launched past the wall (--force, or hand edits)
    per_role: dict = {}
    for name, e in roster.items():
        per_role.setdefault(e.get("role", "?"), []).append(name)
    for role, names in sorted(per_role.items()):
        if role not in f.cfg["agents"]:
            continue
        cap = int(f.cfg["agents"][role]["count"])
        if len(names) > cap:
            fail("I17", f"role {role} has {len(names)} roster slot(s) "
                        f"({', '.join(sorted(names))}) over [agents.{role}].count = {cap}; "
                        "stop or forget slots, or the maintainer raises the count")

    # I18 the managed codic block in the repo's agent files matches the
    # install tree template: `git -C .codic pull` updates the harness but
    # silently leaves the old boot guidance behind. Warn, never fail: the
    # human may be mid-edit, and the block is guidance, not fleet state.
    try:
        want = (f.templates / "AGENTS.snippet.md").read_text().replace("{dir}", f.root.name)
    except OSError:
        want = ""
    if want:
        for name in ("AGENTS.md", "CLAUDE.md"):
            p = f.repo / name
            if not p.exists():
                continue
            txt = p.read_text(errors="replace")
            if "<!-- BEGIN codic -->" not in txt:
                warn("I18", f"{name} carries no codic block; run `codic init` to wire the boot rule")
                continue
            if "<!-- END codic -->" not in txt:
                warn("I18", f"{name} codic block is unterminated (missing END marker)")
                continue
            got = txt[txt.index("<!-- BEGIN codic -->"):
                      txt.index("<!-- END codic -->") + len("<!-- END codic -->")]
            if got.strip() != want.strip():
                warn("I18", f"{name} carries a stale codic block (it differs from the harness "
                            "template); re-copy .codic/templates/AGENTS.snippet.md or re-run "
                            "`codic init` — boot guidance must match the harness that booted")

    # I19 reject loops are bounded (Archon and Shipfox, independently: every
    # loop has a round limit). attempts >= 2 warns; a re-reject whose
    # acceptance text is byte-identical across rounds fails - the third round
    # must change the contract, not just the code.
    accsha_re = re.compile(r"^acceptance-sha:\s*([0-9a-f]{64})\s*$", re.M)
    for t in tickets:
        try:
            attempts = int(str(t.get("attempts") or 0))
        except ValueError:
            attempts = 0
        if attempts < 2:
            continue
        evd = f.evidence_dir / t["id"]
        rejects: list[str] = []
        if evd.exists():
            for vp in sorted(evd.glob("verdict*.md")):
                txt = vp.read_text(errors="replace")
                if txt.split("\n", 1)[0].strip() == "reject":
                    rejects += accsha_re.findall(txt)
        acc = "\n".join(str(x) for x in (t.get("acceptance") or []))
        cur = hashlib.sha256(acc.encode()).hexdigest()
        if len(rejects) >= 2 and rejects[0] == rejects[1] == cur:
            fail("I19", f"ticket {t['id']} rejected {attempts}x with byte-identical "
                        "acceptance lines; the third round must change the contract "
                        "(question, acceptance, or files), not just the code")
        else:
            warn("I19", f"ticket {t['id']} is in reject round {attempts}; the next "
                        "dispatch must carry a changed contract (6.6)")

    # I20 asks reference real tickets (#35): a decision queued against a
    # ticket that does not exist is a decision nobody can act on
    if f.asks_dir.exists():
        _ids = {t["id"] for t in tickets}
        for ap in sorted(f.asks_dir.glob("*.md")):
            txt20 = ap.read_text(errors="replace")
            if re.search(r"^topic:\s*progress\s*$", txt20, re.M):
                continue  # #88: progress asks bind to an objective index, not a ticket
            m = re.search(r"^ticket:\s*(\S+)", txt20, re.M)
            if not m or m.group(1) not in _ids:
                fail("I20", f"ask {ap.name} references nonexistent ticket "
                            f"{m.group(1) if m else '<missing key>'}")

    # I21 (#79): a window marker is a bound admission. Legacy free-text
    # markers warn (migration nudge); a bound marker whose ticket's contract
    # changed after admission FAILS - the authorized contract is gone and the
    # device is running work nobody admitted. Law drift since open warns:
    # the governance the admission was granted against has moved.
    if f.resources_dir.exists():
        _rev_now = S.state_rev(f)
        _by_id = {str(t["id"]): t for t in tickets}
        for marker in sorted(f.resources_dir.glob("*.open")):
            raw = marker.read_text(errors="replace").strip()
            try:
                bound = json.loads(raw)
                assert isinstance(bound, dict) and "ticket" in bound
            except Exception:
                warn("I21", f"resource {marker.stem}: unbound marker {raw[:40]!r}; "
                            "`codic window open` binds holder, contract, and "
                            "revisions (6.11)")
                continue
            tid = str(bound.get("ticket"))
            t21 = _by_id.get(tid)
            if t21 is None:
                fail("I21", f"resource {marker.stem}: admitted ticket {tid} does not "
                            "exist; close the window")
                continue
            cur = T.contract_sha(t21)
            if bound.get("contract-sha") and str(bound["contract-sha"]) != cur:
                fail("I21", f"resource {marker.stem}: ticket {tid}'s contract changed "
                            f"after admission (admitted {str(bound['contract-sha'])[:12]}, "
                            f"now {cur[:12]}); the device runs work nobody admitted - "
                            "close and re-admit the changed contract (6.11)")
            if bound.get("law") and str(bound["law"]) != _rev_now["law"]:
                warn("I21", f"resource {marker.stem}: Law changed since admission "
                            f"({str(bound['law'])[:12]} -> {_rev_now['law'][:12]}); "
                            "re-check the window against the new Law")

    # I24 (#88): objectives without advancement evidence inside the window.
    # Codicil detects the absence and raises one scoped ask per objective;
    # it never interprets what advancement means. Events without a real
    # verdict behind them are not evidence and do not reset the clock.
    pwin = int((f.cfg.get("progress") or {}).get("window_days") or 0)
    if pwin > 0:
        from .board import _objectives as _objs24
        objs24 = _objs24(f)
        if objs24:
            journal = f.state / "progress" / "journal.jsonl"
            events24 = []
            if journal.exists():
                for ln in journal.read_text(errors="replace").splitlines():
                    try:
                        events24.append(json.loads(ln))
                    except Exception:
                        continue
            _by_id24 = {str(t["id"]): t for t in tickets}
            for i24, o24 in enumerate(objs24, 1):
                fresh = False
                for e24 in events24:
                    try:
                        obj24 = int(e24.get("objective") or 0)
                    except (ValueError, TypeError):
                        obj24 = -1
                    if obj24 != i24:
                        continue
                    tp24 = None
                    for d24 in STATE_DIRS:
                        hits24 = sorted((f.queue / d24).glob(f"{e24.get('ticket', '')}-*.md"))
                        if hits24:
                            tp24 = hits24[0]
                            break
                    if tp24 is None:
                        warn("I24", f"advancement event {e24.get('event', '?')} for "
                                    f"objective {i24} names nonexistent ticket "
                                    f"{e24.get('ticket')}; not evidence")
                        continue
                    evp = f.evidence_dir / str(e24.get("ticket")) / str(e24.get("verdict", ""))
                    vtxt24 = evp.read_text(errors="replace") if evp.exists() else ""
                    if not evp.exists() or f"commit: {e24.get('commit')}" not in vtxt24:
                        warn("I24", f"advancement event {e24.get('event', '?')} has no "
                                    "verdict behind it; not evidence")
                        continue
                    if vtxt24.split("\n", 1)[0].strip() != "accept":
                        warn("I24", f"advancement event {e24.get('event', '?')} is backed "
                                    "by a non-accept verdict; not evidence")
                        continue
                    # #101: age is precise elapsed seconds, not truncated days
                    # (a 1d window must not bless 36h-old evidence), and a
                    # malformed or far-future stamp is invalid evidence, not
                    # free freshness. Boundary: fresh iff elapsed <= window,
                    # with a 15-minute clock-skew allowance for future stamps.
                    at24 = e24.get("at")
                    if not isinstance(at24, str):
                        warn("I24", f"advancement event {e24.get('event', '?')} has a "
                                    "malformed timestamp; not evidence")
                        continue
                    try:
                        ts24 = datetime.datetime.strptime(at24, "%Y-%m-%dT%H:%M:%SZ") \
                                                   .replace(tzinfo=datetime.timezone.utc)
                    except (ValueError, TypeError):
                        warn("I24", f"advancement event {e24.get('event', '?')} has a "
                                    "malformed timestamp; not evidence")
                        continue
                    age24 = (datetime.datetime.now(datetime.timezone.utc) - ts24).total_seconds()
                    if age24 < -900:
                        warn("I24", f"advancement event {e24.get('event', '?')} is stamped "
                                    f"{int(-age24)}s in the future; not evidence")
                        continue
                    if max(age24, 0.0) <= pwin * 86400:
                        fresh = True
                        break
                if not fresh:
                    _progress_ask(f, i24, o24, pwin)
                    warn("I24", f"objective {i24} has no verdict-backed advancement in "
                                f"{pwin}d: {o24[:60]} (6.15)")

    # I23 (#83): parent edges carry the burn budget, so they must resolve
    # and must not loop - a dangling parent hides a package's history and a
    # cycle makes the budget unresolvable
    _ids23 = {str(t["id"]) for t in tickets}
    _byp23 = {str(t["id"]): str(t.get("parent") or "").strip() for t in tickets}
    for tid23, par23 in sorted(_byp23.items()):
        if par23 and par23 not in _ids23:
            fail("I23", f"ticket {tid23} declares parent {par23!r} which does not "
                        "exist in any state directory (6.13)")
    for tid23 in sorted(_byp23):
        seen23, cur23 = {tid23}, tid23
        while _byp23.get(cur23):
            cur23 = _byp23[cur23]
            if cur23 in seen23:
                fail("I23", f"ticket {tid23} sits on a parent cycle through "
                            f"{cur23}; the lineage budget never terminates (6.13)")
                break
            seen23.add(cur23)

    # I22 (#82): the fleet does not edit its own governance. The install
    # clone's HEAD is the expected identity; drift under lib/bin/templates
    # means the code enforcing the rules is not the code that was shipped.
    drift = S.install_drift(f)
    if drift is None:
        warn("I22", "install tree is not a git clone: integrity is unverifiable; "
                    "install with `git clone <codic-repo> .codic` (6.12)")
    elif drift[1]:
        fail("I22", f"install tree differs from pinned harness {drift[0]}: "
                    f"{', '.join(drift[1][:6])}"
                    + (f" (+{len(drift[1]) - 6} more)" if len(drift[1]) > 6 else "")
                    + "; new consequential operations are refused - restore with "
                      "`git -C .codic checkout -- <file>` or file the change "
                      "upstream (6.12)")

    for w in warns:
        print(f"WARN {w}")
    for x in fails:
        print(f"FAIL {x}")
    print(f"codic check: {len(fails)} fail, {len(warns)} warn")
    return 1 if fails else 0
