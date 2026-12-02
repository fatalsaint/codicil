"""codic.cli — subcommand surface.

Install model: `git clone <codic-repo> .codic && .codic/bin/codic init`.
Every command works from anywhere; paths derive from the clone location.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path

from . import board as B
from . import check as C
from . import harness as H
from . import state as S
from . import ticket as T
from .config import Codic, ROLES, STATE_DIRS


# ---------------------------------------------------------------- init ----
def cmd_init(f: Codic, a) -> int:
    if f.initialized and not a.force:
        sys.exit("codic init: already initialized (use --force to re-seed missing files only)")
    f.root.mkdir(parents=True, exist_ok=True)
    for d in ([f.queue / s for s in STATE_DIRS] + [f.gates_dir / "results", f.skills_dir,
              f.evidence_dir, f.dispatch_dir, f.runs_dir, f.watches_dir, f.reports_dir,
              f.resources_dir, f.chain_dir, f.scenarios]):
        d.mkdir(parents=True, exist_ok=True)
    # #91: the exclusive-resource state was once named after one project's
    # hardware; init migrates the legacy queue directory into held/
    legacy = f.queue / "gpu"
    if legacy.is_dir():
        for p in sorted(legacy.glob("*.md")):
            p.rename(f.queue / "held" / p.name)
        legacy.rmdir()
        print("migrated queue/gpu/ -> queue/held/ (generic resource state, #91)")

    # config
    if not f.config_path.exists():
        tmpl = _tmpl(f, "codic.toml")
        backend = a.backend or _detect_backend()
        tmpl = tmpl.replace('backend = "herdr"', f'backend = "{backend}"')
        if a.agent:
            tmpl = re.sub(r'^default = "omp"', f'default = "{a.agent}"', tmpl, flags=re.M)
        f.config_path.write_text(tmpl)
        print(f"wrote {f.config_path.relative_to(f.root)} (backend: {backend})")
        f = Codic(f.root)  # reload with the written config

    # L0 + ledger
    if not f.law_path.exists():
        state_md = _tmpl(f, "STATE.md.tmpl").replace("{repo}", f.repo.name).replace("{date}", S.today())
        S.atomic_write(f.law_path, state_md)
        print("seeded state/STATE.md (edit ## Law by hand; ## Census is generated)")
    if not f.ledger_path.exists():
        S.atomic_write(f.ledger_path,
                       f"# NOTES — {f.repo.name} codic ledger\n"
                       "Append-only. Entry ids are monotonic and never reused. "
                       "A superseding entry names the id it supersedes.\n")
        S.ledger_append(f, "codic", f"genesis: codic harness initialized in {f.repo.name}",
                        "Clone of the codic harness installed at "
                        f"{f.root.name}/; state tree versioned separately.")
        S.chain_checkpoint(f, f.ledger_path)
        print("seeded state/NOTES.md with entry [L1]")

    # role skills
    for role in ROLES + ("maintainer",):
        dst = f.skills_dir / f"{role}.md"
        if not dst.exists():
            shutil.copyfile(f.templates / "skills" / f"{role}.md", dst)
    print(f"declared role skills in state/skills/ ({len(ROLES) + 1} files)")

    # gates + scenarios
    if not f.pins_path.exists():
        f.pins_path.write_text("# frozen gates (SPEC 5.5): `codic gate pin <script>` freezes a gate\n")
    sc_readme = f.scenarios / "README.md"
    if not sc_readme.exists():
        sc_readme.write_text(_tmpl(f, "scenario-README.md"))

    # state gets its own git history; bulk stays out
    st_ign = f.state / ".gitignore"
    if not st_ign.exists():
        st_ign.write_text("evidence/\nruns/\nwatches/\n*.tmp\nroster.json\n")
    if not (f.state / ".git").exists():
        S.git(f.state, "init", "-q")
        S.git(f.state, "add", "-A")
        S.git(f.state, "-c", "user.name=codic", "-c", "user.email=codic@local",
              "commit", "-qm", "codic genesis")
        print("state/ has its own git history (the ledger's trust depends on it)")

    # outer repo must not track the codic
    gi = f.repo / ".gitignore"
    entry = f"{f.root.name}/"
    cur = gi.read_text() if gi.exists() else ""
    if entry not in cur.splitlines():
        gi.write_text((cur.rstrip() + "\n" if cur.strip() else "") + entry + "\n")
        print(f"added {entry} to {f.repo.name}/.gitignore")

    # wire the repo's agent instructions
    if not a.no_agents_md:
        _wire_agents_md(f)

    rc = 0
    try:
        B.run_board(f, H.get(f))
    except SystemExit as e:
        print(f"board: {e}", file=sys.stderr)
        rc = 1
    rc = C.run_check(f, H.get(f)) or rc
    print("\nnext: edit state/STATE.md ## Law, harvest state/skills/*.md, "
          "then `codic launch orchestrator`.")
    return rc


def _detect_backend() -> str:
    if shutil.which("herdr"):
        return "herdr"
    if shutil.which("tmux"):
        return "tmux"
    return "none"


def _tmpl(f: Codic, name: str) -> str:
    return (f.templates / name).read_text()


def _wire_agents_md(f: Codic) -> None:
    block = _tmpl(f, "AGENTS.snippet.md").replace("{dir}", f.root.name)
    for name in ("AGENTS.md", "CLAUDE.md"):
        p = f.repo / name
        if not p.exists():
            continue
        cur = p.read_text()
        if "<!-- BEGIN codic -->" in cur:
            continue
        p.write_text(cur.rstrip() + "\n\n" + block)
        print(f"wired codic boot rule into {name}")


# ------------------------------------------------------- board/check ----
def cmd_board(f: Codic, a) -> int:
    _freshness(f, getattr(a, "as_agent", ""))
    B.run_board(f, H.get(f))
    return 0


def cmd_check(f: Codic, a) -> int:
    return C.run_check(f, H.get(f))


def cmd_sweep(f: Codic, a) -> int:
    """Claimed-work triage (6.5): which claimed slots have a report landed,
    and what the silent ones are actually saying. Chat output is not a
    signal; this is how the orchestrator sees it without tab-hopping."""
    backend = H.get(f)
    claims = {}
    if f.claims_dir.exists():
        for cp in sorted(f.claims_dir.glob("*.claim")):
            try:
                claims[cp.stem] = json.loads(cp.read_text())
            except Exception:
                claims[cp.stem] = {}
    if not claims:
        print("(no claimed work)")
        return 0
    live = backend.list_agents() if backend.interactive else {}
    for tid, c in sorted(claims.items(), key=lambda kv: int(kv[0])):
        try:
            p = _find_ticket(f, tid)
            state = p.parent.name
        except SystemExit:
            state = "?"
        slot = c.get("slot", "?")
        since = str(c.get("at", "")).replace("-", "").replace(":", "")[:15]
        rep = ""
        if f.reports_dir.exists():
            for rp in sorted(f.reports_dir.glob(f"*-{tid}-*.md")):
                if rp.name[:15] >= since:
                    rep = rp.name
                    break
        st = live.get(slot, {}).get("state", "absent") if backend.interactive else "?"
        if rep:
            print(f"ticket {tid} ({state}) slot {slot} [{st}]: report landed ({rep})")
            continue
        print(f"ticket {tid} ({state}) slot {slot} [{st}]: "
              f"no report since claim {c.get('at')}")
        if backend.interactive and slot in live:
            try:
                tail = backend.read(slot, a.lines).strip().splitlines()[-a.lines:]
            except SystemExit:
                tail = []
            for ln in tail:
                print(f"    | {ln}")
    return 0


def cmd_status(f: Codic, a) -> int:
    backend = H.get(f)
    live = backend.list_agents() if backend.available() else {}
    roster = S.roster_load(f)
    print(f"backend: {backend.name}  launch_mode: {f.launch_mode()}")
    print("\nroster:")
    if not roster:
        print("  (empty; `codic launch <role>`)")
    for name in sorted(roster):
        r = roster[name]
        st = live.get(name, {}).get("state", "absent")
        print(f"  {name:<14} {r.get('role', '?'):<12} {r.get('agent', '?'):<10} "
              f"{r.get('model') or '(default model)':<24} {st}")
    res = S.resource_state(f)
    if res:
        print("\nresources:")
        for n, r in res.items():
            print(f"  {n}: open, held by {r['holder']}")
    if f.runs_dir.exists():
        running = [w for w in sorted(f.runs_dir.glob("*.wake"))
                   if not (f.runs_dir / (w.stem + ".result")).exists()]
        if running:
            print("\ndetached jobs running:")
            for w in running:
                j = json.loads(w.read_text())
                print(f"  {w.stem}: wakes {j['wake']} — {j.get('label') or j['cmd']}"
                      + (f" (ticket {j['ticket']})" if j.get("ticket") else ""))
        # #86/#106: a finished job nobody acknowledged is authoritative in
        # the result file; surface it so a successor sees the completion
        # without having to remember to ask. Delivery is not acknowledgment.
        unack = [w for w in sorted(f.runs_dir.glob("*.result"))
                 if not (f.runs_dir / (w.stem + ".ack")).exists()]
        if unack:
            print("\njobs finished, unacknowledged:")
            for rj in unack:
                try:
                    res = json.loads(rj.read_text())
                except Exception:
                    res = {}
                print(f"  {rj.stem}: exit={res.get('exit', '?')} at {res.get('finished', '?')}"
                      f" — read it, then `codic jobs --ack {rj.stem}`")
    return 0


# ------------------------------------------------------------ launch ----
def _slot_name(f: Codic, role: str, roster: dict, live: dict) -> str:
    prefix = f.role_cfg(role)["prefix"]
    if prefix == role and role == "orchestrator":
        base = [role]
    else:
        base = [prefix]
    taken = set(roster) | set(live)
    for i in range(1, 64):
        name = base[0] if i == 1 else f"{base[0]}{i}"
        if name not in taken:
            return name
    sys.exit(f"no free slot for role {role}")


def _start_slot(f: Codic, backend, role: str, name: str, mode: str = "", cwd: str = "") -> tuple:
    """Launch one role slot and register it; shared by `launch` and `dispatch --fresh`."""
    rc = f.role_cfg(role)
    ca = f.launcher(rc["agent"])
    cmd = f.agent_command(role)
    mode = mode or f.launch_mode()
    if mode == "window":
        mode = "workspace"
    env = {str(k): str(v) for k, v in (f.cfg["llm"].get("env") or {}).items()}
    kind = ca.get("herdr_kind", "")
    # herdr's `agent start` launches the kind's canonical executable itself;
    # args after -- are native args only. Plain-command launches need the exe.
    launch_cmd = cmd[1:] if (kind and backend.name == "herdr") else cmd
    info = backend.start(name, launch_cmd, mode, cwd or str(f.repo), kind=kind, env=env)
    roster = S.roster_load(f)
    roster[name] = {"role": role, "agent": rc["agent"], "model": rc["model"],
                    "mode": mode, "target": info["target"], "kind": info["kind"],
                    "started": S.now_utc()}
    # #67: epoch-managed roles boot bound to a state revision; wakes count
    # against the budget and the Law hash is the freshness signal
    ecfg = f.cfg.get("epoch") or {}
    if ecfg.get("enabled") and role in [str(r) for r in (ecfg.get("roles") or [])]:
        roster[name]["epoch"] = {"booted_rev": S.state_rev(f), "wakes": 0}
        # #68 split-brain guard: one epoch per role holds authority. A
        # second launch fences the first EXPLICITLY - the old slot's
        # consequential mutations start failing with a named successor.
        for other, oe in roster.items():
            if (other != name and oe.get("role") == role
                    and isinstance(oe.get("epoch"), dict)
                    and not oe["epoch"].get("superseded_by")):
                oe["epoch"]["superseded_by"] = name
                print(f"[fence] {other} superseded by {name}: one epoch per role "
                      f"holds authority; {other}'s mutations are refused until "
                      "it retires (6.9)")
    S.roster_save(f, roster)
    # #68 boot receipt: codic's own record of which revisions the session
    # was presented at boot - the epoch's identity, auditable after the fact.
    rev = S.state_rev(f)
    f.runs_dir.mkdir(parents=True, exist_ok=True)
    stamp = roster[name]["started"].replace("-", "").replace(":", "")
    S.atomic_write(f.runs_dir / f"boot-{name}-{stamp}.md", "\n".join([
        f"# boot receipt — {name} ({role})",
        f"epoch: {name}@{roster[name]['started']}",
        f"law: {rev['law']}  ledger: {rev['ledger']}",
        f"agent: {rc['agent']}  mode: {mode}",
        "",
    ]))
    return info, roster[name]


def cmd_launch(f: Codic, a) -> int:
    rc = f.role_cfg(a.role)
    # #34: [agents.<role>].count is a hard cap, not a census wish. An
    # orchestrator that believes it found parallelism must hit a wall here,
    # not a comment in a config file it is not reading.
    roster = S.roster_load(f)
    cap = int(rc["count"])
    held = sorted(n for n, e in roster.items() if e.get("role") == a.role)
    if len(held) >= cap and not a.force:
        sys.exit(f"role {a.role!r} is at its cap of {cap} slot(s): {', '.join(held)}; "
                 "more parallelism is a codic.toml change the maintainer makes "
                 f"([agents.{a.role}].count), or stop/forget a slot; --force once")
    ca = f.launcher(rc["agent"])
    if rc["model"] and not ca["model_flag"] and not any("{model}" in x for x in rc["args"]):
        # a silently dropped model is the issue #21 class of failure: the
        # operator believes the slot runs the configured model and it does not
        print(f"[warn] role {a.role} sets model {rc['model']!r} but launcher "
              f"{rc['agent']!r} has no model_flag and no args carry {{model}}; "
              "the model is NOT passed to the agent (set model_flag, carry it "
              "in args, or clear the role model and configure the agent itself)")
    backend = H.get(f)
    if not backend.interactive:
        sys.exit(f"backend '{backend.name}' cannot launch agents; set harness.backend in codic.toml")
    live = backend.list_agents()
    name = a.name or _slot_name(f, a.role, roster, live)
    H.validate_name(name)
    info, entry = _start_slot(f, backend, a.role, name, mode=a.mode or "",
                              cwd=str(Path(a.dir).resolve()) if a.dir else "")
    print(f"launched {name} ({a.role}, {entry['agent']}"
          f"{', ' + entry['model'] if entry['model'] else ''}) as {entry['mode']}: {info['target']}")
    B.run_board(f, backend, quiet=True)
    return 0


def cmd_stop(f: Codic, a) -> int:
    roster = S.roster_load(f)
    if a.name not in roster:
        sys.exit(f"{a.name} is not in the roster; `codic forget` only removes stale entries")
    H.get(f).stop(a.name, roster[a.name])
    del roster[a.name]
    S.roster_save(f, roster)
    print(f"stopped and removed {a.name}")
    return 0


def cmd_forget(f: Codic, a) -> int:
    roster = S.roster_load(f)
    if a.name not in roster:
        sys.exit(f"{a.name} is not in the roster")
    del roster[a.name]
    S.roster_save(f, roster)
    print(f"removed {a.name} from the roster (the pane/process itself is untouched)")
    return 0


# ----------------------------------------------------- prompt / read ----
def cmd_prompt(f: Codic, a) -> int:
    H.validate_name(a.name)
    out = H.get(f).prompt(a.name, a.text, wait=not a.no_wait, timeout_ms=a.timeout)
    if out:
        print(out)
    return 0


def cmd_read(f: Codic, a) -> int:
    H.validate_name(a.name)
    print(H.get(f).read(a.name, a.lines))
    return 0


# ----------------------------------------------------------- ledger ----
def cmd_ledger(f: Codic, a) -> int:
    lid = S.ledger_append(f, a.role, a.title, a.body or "", a.supersedes or "")
    print(f"appended [{lid}]")
    return 0


def cmd_law(f: Codic, a) -> int:
    if a.action == "audit":
        return cmd_law_audit(f, a)
    if not a.owner or not a.cite or not a.text:
        sys.exit("codic law add needs --owner, --cite, and --text")
    line = S.law_add(f, a.owner, a.cite, a.text, force=a.force)
    print(line)
    print("remember: superseded rulings go to the ledger (SPEC 6.3), nothing stale stays in Law")
    return 0


# ----------------------------------------------------------- tickets ----
def _burn_ask(f: Codic, root: str, spent: int, budget: int) -> None:
    """One open burn-budget ask per package: the freeze is a question to the
    maintainer, not a silent stall. Deduped like the blocked-loop ask."""
    d = f.asks_dir
    for ap in sorted(d.glob(f"*-{root}.md")) if d.exists() else []:
        atext = ap.read_text(errors="replace")
        if ("status: open" in atext and "topic: burn-budget" in atext
                and f"package {root}" in atext):
            return
    try:
        rp = _find_ticket(f, root)
    except SystemExit:
        return
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + f"-{time.time_ns() % 1_000_000:06d}"
    S.atomic_write(d / f"{ts}-{root}.md", "\n".join([
        "---", "status: open", "topic: burn-budget", f"ticket: {root}",
        "asked-by: codic", f"asked: {S.now_utc()}", "---", "",
        f"package {root} has spent {spent} dispatches (budget {budget}).",
        "The lineage keeps hitting the same wall through new tickets and new",
        "contracts. Answer to authorize one more budget (grant), or close the",
        "package and re-scope the investigation.", "",
        "recommend: close the package", "options: [\"grant one more budget\", \"close the package\"]",
        "",
    ]) + "\n")


def _package_burn(f: Codic, tid: str) -> tuple[str, int, int]:
    """#83: burn is a computed rollup over the package - the transitive
    closure of parent edges. Siblings share the budget; blocked-by does NOT
    inherit. Computed at dispatch time from current state, so reparenting
    moves a ticket's recorded burn with it and a successor ticket starts
    with the lineage's history already spent. Returns (root, rollup, grant).

    Hotfix: membership is tickets whose parent chain terminates at THIS
    root. The previous test accepted any ticket whose ancestry reached any
    parentless root, so every package's rollup counted every other
    package's spend and the fleet-wide budget converged to one shared
    ceiling that eventually froze every lineage."""
    tickets, _ = T.all_tickets(f.queue)
    by_id = {str(t["id"]): t for t in tickets}
    if tid not in by_id:
        return tid, 0, 0
    seen, cur = {tid}, tid
    while True:
        par = str(by_id[cur].get("parent") or "").strip()
        if not par:
            break
        if par in seen:
            sys.exit(f"ticket {tid}: parent chain contains a cycle at {par}; "
                     "the lineage budget is unresolvable (I23)")
        if par not in by_id:
            sys.exit(f"ticket {tid}: parent {par} does not exist in any state "
                     "directory (I23)")
        seen.add(par)
        cur = par
    root = cur
    members = [root] + [str(t["id"]) for t in tickets
                        if str(t["id"]) != root and _has_root(t, by_id, root)]
    # burn = the number of dispatches in the package, read from each
    # member's evidence log. The frontmatter counter is display-only: a
    # verdict-pinned ticket's bytes cannot be rewritten (#78), so the log
    # is the source that is always written. Returns (root, rollup, grant).
    rollup = 0
    for m in members:
        dlog = f.evidence_dir / m / "dispatches.log"
        if dlog.exists():
            rollup += sum(1 for ln in dlog.read_text(errors="replace").splitlines()
                          if " sha256=" in ln)
    grant = 0
    gp = f.state / "burn" / f"{root}.grant"
    if gp.exists():
        try:
            grant = int(gp.read_text().strip() or 0)
        except ValueError:
            pass
    return root, rollup, grant


def _has_root(t: dict, by_id: dict, root: str) -> bool:
    """True iff t's parent chain terminates at `root`. A chain that ends at
    any other parentless root, loops, or dangles is NOT a member: the
    package budget belongs to one lineage, not to the fleet."""
    seen, cur = {str(t["id"])}, str(t["id"])
    while True:
        par = str(by_id[cur].get("parent") or "").strip()
        if not par:
            return cur == root
        if par in seen or par not in by_id:
            return False
        seen.add(par)
        cur = par




def _find_ticket(f: Codic, tid: str) -> Path:
    for d in STATE_DIRS:
        for p in (f.queue / d).glob(f"{tid}-*.md"):
            return p
    sys.exit(f"no ticket {tid} in any state directory")


def cmd_ticket(f: Codic, a) -> int:
    if a.action in ("new", "move"):
        _freshness(f, getattr(a, "as_agent", ""))
        _authz(f, getattr(a, "as_agent", ""), "ticket")
        _fence(f, getattr(a, "as_agent", ""), f"change tickets ({a.action})")
    if a.action == "new" or (a.action == "move" and a.state in ("done", "held")):
        _integrity(f, f"change tickets ({a.action})")
    if a.action == "new":
        f.role_cfg(a.role)  # any role configured in codic.toml; raises with the known list
        slug = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", a.title.lower())).strip("-")[:48]
        # ids are permanent addresses (issue #17): evidence/<id>/ is shared by
        # every ticket bearing the id, so an id that ever existed - live or
        # archived - is spent
        for d in [f.queue / s for s in STATE_DIRS] + [f.archive_dir]:
            clash = sorted(d.glob(f"{a.id}-*.md")) if d.exists() else []
            if clash:
                sys.exit(f"ticket id {a.id} is already used by "
                         f"{clash[0].relative_to(f.state)}; ids are permanent, pick the next free one")
        path = f.queue / "ready" / f"{a.id}-{slug}.md"
        if path.exists():
            sys.exit(f"{path} already exists")
        fm = {"id": a.id, "title": a.title, "role": a.role, "question": a.question}
        if a.worktree: fm["worktree"] = a.worktree
        if a.engine: fm["engine"] = a.engine
        if a.resource: fm["resource"] = a.resource
        if a.file: fm["files"] = a.file
        if a.accept: fm["acceptance"] = a.accept
        if a.blocked_by: fm["blocked-by"] = [b.strip() for b in a.blocked_by.split(",")]
        if a.parent:
            _find_ticket(f, a.parent)  # parent must exist; I23 keeps it true
            fm["parent"] = a.parent
        if a.scenario: fm["scenarios"] = a.scenario
        if a.defer: fm["deferred_files"] = a.defer
        body = a.body or "## Contract\n\n<the complete contract: what to change, how it is\n" \
                         "checked, what must not be touched. A worker never needs chat history.>\n"
        S.atomic_write(path, T.render(fm, body))
        print(f"created {path.relative_to(f.root)}")
        B.run_board(f, H.get(f), quiet=True)
        return 0
    if a.action == "move":
        src = _find_ticket(f, a.id)
        dst_dir = f.queue / a.state
        if not dst_dir.exists():
            sys.exit(f"unknown state '{a.state}' (known: {', '.join(STATE_DIRS)})")
        dst = dst_dir / src.name
        # #103: find-rename-unlink is a check-then-mutate sequence; the
        # per-id lock serializes transitions so two movers of one ticket
        # cannot both rename (the loser renames a vanished path) or race a
        # verdict's bookkeeping write.
        with S.state_lock(f, f"ticket-{a.id}"):
            if src.parent == dst_dir:
                pass  # already there: a move to the current state is a no-op
            elif dst.exists():
                sys.exit(f"{dst} already exists: concurrent transition?")
            else:
                src.rename(dst)
            # ownership ends with the dispatch cycle that put it there; the next
            # dispatch --send re-claims at a higher epoch
            (f.claims_dir / f"{a.id}.claim").unlink(missing_ok=True)
        print(f"moved {src.name}: {src.parent.name} -> {a.state}")
        if a.note:
            lid = S.ledger_append(f, "orchestrator", f"ticket {a.id}: {src.parent.name} -> {a.state}", a.note)
            print(f"ledger [{lid}]")
        B.run_board(f, H.get(f), quiet=True)
        return 0
    if a.action == "show":
        p = _find_ticket(f, a.id)
        print(p.read_text())
        return 0
    sys.exit(f"unknown ticket action {a.action}")


# ------------------------------------------------------------- gates ----
def cmd_gate(f: Codic, a) -> int:
    pins = S.pins_load(f)
    if a.action == "pin":
        gp = Path(a.path_or_name).resolve()
        if not gp.exists():
            sys.exit(f"{gp} does not exist")
        name = a.name or gp.stem
        pins[name] = {"path": _rel(f, gp), "sha256": S.sha256_file(gp)}
        if a.scope:
            pins[name]["scope"] = list(a.scope)
        if a.against:
            _falsify(f, gp, Path(a.against).resolve(), pins[name])
        _write_pins(f, pins)
        lid = S.ledger_append(f, "maintainer", f"gate '{name}' pinned",
                              f"sha256 {pins[name]['sha256']} of {pins[name]['path']}. "
                              + (f"Falsified against {pins[name]['defect']} "
                                 f"({pins[name]['defect_sha256'][:12]}…). "
                                 if pins[name].get("defect_sha256")
                                 else "NOT falsified: never shown red against a defect. ")
                              + "Frozen: never edited to change a threshold.")
        print(f"pinned gate '{name}' ({pins[name]['sha256'][:12]}…)"
              + (" falsified" if pins[name].get("defect_sha256") else " [unfalsified]")
              + f", ledger [{lid}]")
        return 0
    if a.action == "check":
        bad = 0
        for name, pin in sorted(pins.items()):
            gp = Path(pin["path"])
            if not gp.is_absolute():
                gp = f.repo / gp
            ok = gp.exists() and S.sha256_file(gp) == pin["sha256"]
            print(f"{name}: {'OK' if ok else 'MISMATCH or missing'}")
            bad += 0 if ok else 1
        return 1 if bad else 0
    if a.action == "run":
        pin = pins.get(a.name)
        if pin is None and not a.provisional:
            sys.exit(f"gate '{a.name}' is not pinned; quoting an unpinned pass is a conformance "
                     "failure (SPEC 5.5). Run `codic gate pin` or pass --provisional.")
        gp = Path(pin["path"]) if pin else Path(a.name)
        if not gp.is_absolute():
            gp = f.repo / gp
        if not gp.exists():
            sys.exit(f"gate script missing: {gp}")
        sha_ok = bool(pin) and S.sha256_file(gp) == pin["sha256"]
        if pin and not sha_ok:
            sys.exit(f"gate '{a.name}' does not match its pin; refusing to run it as a frozen gate")
        r = subprocess.run([str(gp)], cwd=str(f.repo), capture_output=True, text=True, timeout=3600)
        result = {"pass": r.returncode == 0, "rc": r.returncode, "ts": S.now_utc(),
                  "sha_ok": sha_ok, "provisional": pin is None}
        S.atomic_write(f.gates_dir / "results" / f"{a.name}.json", json.dumps(result) + "\n")
        print(("PASS" if result["pass"] else f"FAIL (rc {r.returncode})") +
              ("" if pin else " [provisional: unpinned, never quote this as a pass]"))
        out = (r.stdout + r.stderr).strip()
        if out:
            print(out[-2000:])
        B.run_board(f, H.get(f), quiet=True)
        return 0 if result["pass"] else 1
    if a.action == "triage":
        # #40: a red is evidence, not a verdict on the head ticket. In-scope
        # reds bounce the ticket; out-of-scope reds get one rerun, then the
        # human. Ledger kinds make flakiness greppable per gate (6.7).
        name = a.path_or_name or a.name
        pin = pins.get(name)
        if pin is None:
            sys.exit(f"gate '{name}' is not pinned; triage adjudicates frozen gates")
        gp = Path(pin["path"])
        if not gp.is_absolute():
            gp = f.repo / gp
        if not gp.exists() or S.sha256_file(gp) != pin["sha256"]:
            sys.exit(f"gate '{name}' missing or does not match its pin; refusing to triage")

        def _gate_run():
            return subprocess.run([str(gp)], cwd=str(f.repo), capture_output=True,
                                  text=True, timeout=3600)

        r = _gate_run()
        if r.returncode == 0:
            print(f"gate '{name}': green at head, nothing to triage")
            return 0
        S.atomic_write(f.gates_dir / "results" / f"{name}.json",
                       json.dumps({"pass": False, "rc": r.returncode, "ts": S.now_utc(),
                                   "sha_ok": True, "provisional": False}) + "\n")
        q = _merge_queue(f)
        head = q[0] if q else None
        scope = [str(s) for s in (pin.get("scope") or [])]
        touched = [str(x) for x in (head.get("files") or [])] if head else []
        import fnmatch
        inscope = head is not None and any(
            fnmatch.fnmatch(t, g) or fnmatch.fnmatch(g, t)
            or t.startswith(g.rstrip("/*") + "/")
            for t in touched for g in scope)
        if inscope:
            cmd_ticket(f, argparse.Namespace(action="move", id=head["id"],
                                             state="review", note=""))
            lid = S.ledger_append(
                f, "maintainer", f"gate '{name}': bounce(scope) ticket {head['id']}",
                "the red gate's declared scope intersects the head ticket's "
                "files: the work returns to review; the queue is not the "
                "gate's problem to carry (6.7).")
            print(f"bounce(scope): gate '{name}' red in scope; ticket "
                  f"{head['id']} -> review, ledger [{lid}]")
            return 1
        r2 = _gate_run()
        if r2.returncode == 0:
            lid = S.ledger_append(
                f, "maintainer", f"gate '{name}': bounce(flaky, rerun-1) cleared",
                "out-of-scope red cleared on one rerun at the same head; the "
                "queue continues (6.7).")
            print(f"gate '{name}': out-of-scope red, green on rerun; queue "
                  f"continues, ledger [{lid}]")
            return 0
        detail = ("the head ticket's files do not intersect the gate's declared scope"
                  if head else "no queued ticket to attribute")
        if not scope:
            detail += "; the gate declares no scope, so in-scope cannot be proven"
        lid = S.ledger_append(f, "maintainer",
                              f"gate '{name}': bounce(flaky, rerun-1) still red",
                              detail + "; escalated as an ask (6.8)")
        if head:
            cmd_ask(f, argparse.Namespace(
                ticket=head["id"],
                question=(f"gate '{name}' is red twice at the same head, out of scope "
                          f"of ticket {head['id']}: is the gate broken, the environment "
                          "sick, or the ticket's diff guilty after all?"),
                option=["rerun later", "fix the gate", f"blame ticket {head['id']}"],
                recommend="fix the gate", topic="gate-red", as_agent="maintainer"))
        print(f"gate '{name}': out-of-scope red twice at the same head; escalated, "
              f"ledger [{lid}]")
        return 1
    sys.exit(f"unknown gate action {a.action}")


def _falsify(f: Codic, gp: Path, defect: Path, pin: dict) -> None:
    """Show the gate RED against a defect patch before it may be pinned (#38).
    Throwaway copy of the tracked tree; the defect MUST apply (anchor break is
    NOT_INJECTED, not a pass) and MUST turn the gate red (escape refuses)."""
    if not defect.exists():
        sys.exit(f"defect file missing: {defect}")
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="codic-falsify-"))
    try:
        r = subprocess.run(["git", "-C", str(f.repo), "archive", "HEAD"],
                           capture_output=True)
        if r.returncode == 0 and r.stdout:
            t = subprocess.run(["tar", "-x", "-C", str(tmp)], input=r.stdout,
                               capture_output=True)
            if t.returncode != 0:
                sys.exit("falsification: could not unpack the tree copy")
        else:
            shutil.copytree(f.repo, tmp, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns(".git"))
        ap = subprocess.run(["git", "apply", "--whitespace=nowarn", str(defect)],
                            cwd=str(tmp), capture_output=True, text=True)
        if ap.returncode != 0:
            sys.exit("NOT_INJECTED: the defect does not apply to the tree - the "
                     f"anchor is broken: {(ap.stderr or ap.stdout).strip()[:200]}")
        gpath = tmp / _rel(f, gp)
        gpath.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(gp, gpath)  # the script being pinned, even if untracked
        rr = subprocess.run([str(gpath)], cwd=str(tmp), capture_output=True,
                            text=True, timeout=3600)
        if rr.returncode == 0:
            sys.exit("ESCAPED: the gate PASSED against the defect - this class of "
                     "bug can merge with nobody reading the diff; fix the gate first")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    pin["defect"] = _rel(f, defect)
    pin["defect_sha256"] = S.sha256_file(defect)


def _rel(f: Codic, p: Path) -> str:
    try:
        return str(p.relative_to(f.repo))
    except ValueError:
        return str(p)


def _write_pins(f: Codic, pins: dict) -> None:
    lines = ["# frozen gates (SPEC 5.5): sha256 per gate script; a frozen gate is never\n"
             "# edited to change a threshold — new pin needs a maintainer decision + ledger entry"]
    for name, pin in sorted(pins.items()):
        lines.append(f"\n[{name}]\npath = \"{pin['path']}\"\nsha256 = \"{pin['sha256']}\"")
        if pin.get("scope"):
            joined = ", ".join(f"\"{s}\"" for s in pin["scope"])
            lines.append(f"scope = [{joined}]")
        if pin.get("defect_sha256"):
            lines.append(f"defect = \"{pin['defect']}\"\n"
                         f"defect_sha256 = \"{pin['defect_sha256']}\"")
    S.atomic_write(f.pins_path, "\n".join(lines) + "\n")


# -------------------------------------------------------- scenarios ----
def cmd_scenario(f: Codic, a) -> int:
    if a.action == "new":
        pred = Path(a.predicate_file).read_text() if a.predicate_file else a.predicate + "\n"
        path = f.scenarios / f"{a.id}.md"
        if path.exists():
            sys.exit(f"{path} already exists (contaminated scenarios are retired and rewritten, not edited)")
        path.write_text(
            f"id: {a.id}\ntitle: {a.title}\nstatus: active\ndesignated: {a.designated or S.today()}\n\n"
            f"{a.title}\n\n```predicate\n{pred.rstrip()}\n```\n")
        lid = S.ledger_append(f, "maintainer", f"scenario {a.id} designated",
                              f"predicate lives only in scenarios/{a.id}.md; tickets and dispatches cite the id.")
        print(f"created scenarios/{a.id}.md, ledger [{lid}]")
        return 0
    if a.action == "retire":
        path = f.scenarios / f"{a.id}.md"
        if not path.exists():
            sys.exit(f"{path} does not exist")
        path.write_text(re.sub(r"^status: .*$", "status: retired", path.read_text(), flags=re.M))
        S.ledger_append(f, "maintainer", f"scenario {a.id} retired",
                        a.reason or "contaminated or superseded; rewrite under a new id.")
        print(f"retired {a.id}")
        return 0
    if a.action == "list":
        for sc in S.scenarios_load(f):
            print(f"{sc.get('id', '?'):<6} {sc.get('status', '?'):<8} {sc.get('designated', '?')}  {sc.get('title', '')}")
        return 0
    sys.exit(f"unknown scenario action {a.action}")


# --------------------------------------------------------- dispatch ----
def _claim_ticket(f: Codic, tid: str, slot: str) -> int:
    """Ownership registration (competitor take: fenced leases, file-state
    shape): dispatch --send claims the ticket for a slot at the next epoch.
    A report from any other slot is refused, so a zombie worker whose ticket
    was re-dispatched cannot land a late report on the new owner's work."""
    cd = f.claims_dir
    cd.mkdir(parents=True, exist_ok=True)
    cp = cd / f"{tid}.claim"
    epoch = 0
    if cp.exists():
        try:
            epoch = int(json.loads(cp.read_text()).get("epoch", 0))
        except Exception:
            pass
    S.atomic_write(cp, json.dumps({"slot": slot, "epoch": epoch + 1, "at": S.now_utc()}) + "\n")
    return epoch + 1


def _boot_conflict(f: Codic, slot: str, boot: str, tid: str) -> str:
    """One ticket per session (6.1, I16): a slot's boot may carry evidence
    for at most one ticket. Returns the other ticket id sharing this boot."""
    if not boot:
        return ""
    for rp in sorted(f.reports_dir.glob("*.md")) if f.reports_dir.exists() else []:
        parts = rp.read_text().split("\n", 1)[0].split("  ")
        if (len(parts) >= 5 and parts[1] == slot and parts[4] == f"boot={boot}"
                and parts[2].startswith("ticket ") and parts[2][7:] != tid):
            return parts[2][7:]
    for vp in sorted(f.evidence_dir.glob("*/verdict*.md")) if f.evidence_dir.exists() else []:
        txt = vp.read_text()
        if (f"slot: {slot}\n" in txt and f"boot: {boot}\n" in txt
                and vp.parent.name != tid):
            return vp.parent.name
    return ""


def cmd_dispatch(f: Codic, a) -> int:
    _freshness(f, getattr(a, "as_agent", ""))
    _authz(f, getattr(a, "as_agent", ""), "dispatch")
    _fence(f, getattr(a, "as_agent", ""), "dispatch work")
    _integrity(f, "dispatch work")
    p, t, text, out, digest = _dispatch_delivery(f, a)
    print(text)
    print(f"[saved {out.relative_to(f.root)}] sha256={digest} recorded in evidence/{a.id}/dispatches.log]")
    if a.send:
        print(f"[dispatched to {a.send}]")
        epoch = _claim_ticket(f, a.id, a.send)
        print(f"[ticket {a.id} claimed by {a.send} epoch {epoch}; "
              "reports from other slots are refused until re-dispatch]")
        r = S.roster_load(f).get(a.send)
        if r and r.get("model"):
            # the stamp names the model of the slot doing the work, whoever
            # that is: SPEC 5.3 says "stamped from the roster", and a
            # cross-role dispatch (architect on an implementer ticket, #26)
            # must still feed I15 with the real worker's model.
            # But a verdict pins the exact ticket bytes it adjudicated (I14):
            # re-rendering a verdict-pinned ticket self-voids the verdict
            # (#29). The pin is the security property; it wins.
            evd = f.evidence_dir / str(t["id"])
            verdicts = sorted(evd.glob("verdict*.md")) if evd.exists() else []
            if verdicts:
                tshas = re.findall(r"^ticket-sha:\s*([0-9a-f]{64})\s*$",
                                   verdicts[-1].read_text(errors="replace"), re.M)
                pinned = tshas[-1] if tshas else \
                    hashlib.sha256(p.read_bytes()).hexdigest()
                print(f"render_skipped: verdict pinned at {pinned}; ticket bytes "
                      f"left untouched, model {r['model']} NOT stamped (I14 over "
                      "I15; re-review is the only way to restamp)")
            else:
                fm, body = T.split(p)
                fm["model"] = r["model"]
                S.atomic_write(p, T.render(fm, body))
                print(f"[stamped model {r['model']} from roster slot {a.send} (I15)]")
        if not a.no_watch:
            wid = _arm_watchdog(f, a.send, f"dispatch ticket {a.id}", 0, "")
            print(f"[watchdog {wid} armed: silent worker wakes the orchestrator "
                  f"in {int(f.cfg['watchdog']['after_secs'])}s; cancel when the report lands]")
    return 0


def _dispatch_delivery(f: Codic, a) -> tuple[Path, dict, str, Path, str]:
    """Hold the dispatch lock from budget admission through delivery and charge."""
    import fcntl
    lock = f.state / "dispatch.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lf = open(lock, "w")
    fcntl.flock(lf, fcntl.LOCK_EX)
    try:
        return _dispatch_delivery_locked(f, a)
    finally:
        fcntl.flock(lf, fcntl.LOCK_UN)
        lf.close()


def _dispatch_delivery_locked(f: Codic, a) -> tuple[Path, dict, str, Path, str]:
    p = _find_ticket(f, a.id)
    t = T.load(p)
    t["_state"] = p.parent.name
    # #65: a ticket blocked twice at the same contract is stuck at a wall a
    # fresh session will hit too. Refuse the relaunch; the ask raised at the
    # second block (or a changed contract) is the only way through.
    if (int(str(t.get("blocks") or 0)) >= 2
            and t.get("block-contract") == _contract_sha(t)):
        sys.exit(f"ticket {t['id']} is blocked twice at an unchanged contract: "
                 "re-dispatch would pay for another session to hit the same wall. "
                 "Change the contract (question/acceptance/files) or answer the "
                 "blocked-loop ask to release the gate (6.6).")
    # The package pays for its own investigation. Keep admission, delivery,
    # and accounting under one lock so concurrent dispatches cannot overcommit.
    root, spent, grant = _package_burn(f, str(t["id"]))
    budget = int(f.cfg["burn"]["package"]) + grant
    if spent >= budget:
        _burn_ask(f, root, spent, budget)
        sys.exit(f"package {root} has spent {spent} dispatches (budget {budget}"
                 + (f", {grant} granted" if grant else "") + f"): ticket {t['id']}"
                 " would pay for another session on an investigation the "
                 "lineage has already funded. Answer the burn-budget ask to "
                 "authorize more, or close the package (6.13).")
    if a.send:
        H.validate_name(a.send)
        if not a.fresh:
            for cp in sorted(f.claims_dir.glob("*.claim")) if f.claims_dir.exists() else []:
                try:
                    c = json.loads(cp.read_text())
                except Exception:
                    continue
                if c.get("slot") == a.send and cp.stem != str(t["id"]):
                    sys.exit(f"one ticket per session: slot {a.send!r} still holds ticket "
                             f"{cp.stem} (epoch {c.get('epoch')}); finish or move it, or "
                             "relaunch the slot with --fresh")
            # #28: the claim is gone but the boot is not - a slot whose current
            # boot already reported another ticket would do the whole second
            # job and only then be refused its stamp, stranding finished work
            boot = S.roster_load(f).get(a.send, {}).get("started", "")
            other = _boot_conflict(f, a.send, boot, str(t["id"]))
            if other and not getattr(a, "force", False):
                sys.exit(f"slot {a.send!r} boot already reported ticket {other}; "
                         "relaunch or use --fresh (--force overrides, the verdict "
                         "or report will still be refused at stamp time)")
    text = S.dispatch_render(f, t, a.delta, a.budget, a.send or "")
    for msg in S.dispatch_check_size(f, text, "dispatch"):
        sys.exit(msg)
    out = f.dispatch_dir / f"{a.id}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.md"
    ev = f.evidence_dir / a.id
    ev.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(text.encode()).hexdigest()[:16]

    def _charge() -> None:
        burn = int(str(t.get("burn") or 0)) + 1
        with open(ev / "dispatches.log", "a") as fh:
            fh.write(f"{S.now_utc()} {a.send or 'file'} sha256={digest}"
                     f" burn={burn}\n")
        if not _verdict_pins(f, str(t["id"]), p.read_bytes()):
            fm, body = T.split(p)
            fm["burn"] = int(str(fm.get("burn") or 0)) + 1
            S.atomic_write(p, T.render(fm, body))

    S.atomic_write(out, text)
    if a.send:
        backend = H.get(f)
        if a.fresh:
            roster = S.roster_load(f)
            if a.send in roster:
                backend.stop(a.send, roster[a.send])
                del roster[a.send]
                S.roster_save(f, roster)
            elif backend.list_agents().get(a.send):
                sys.exit(f"{a.send} is live but not in the roster; `codic forget {a.send}` first")
            else:
                # a fresh dispatch onto a new name mints a slot, so the role
                # cap applies here too (#34) - relaunch in place is exempt
                cap = int(f.role_cfg(t["role"])["count"])
                held = sorted(n for n, e in roster.items() if e.get("role") == t["role"])
                if len(held) >= cap and not getattr(a, "force", False):
                    sys.exit(f"cannot mint fresh slot {a.send!r}: role {t['role']!r} is at "
                             f"its cap of {cap} slot(s): {', '.join(held)}; raise "
                             "[agents.<role>].count (maintainer) or reuse a slot")
            info, _ = _start_slot(f, backend, t["role"], a.send)
            print(f"[fresh slot {a.send}: {info['target']}]")
            released = []
            for cp in sorted(f.claims_dir.glob("*.claim")) if f.claims_dir.exists() else []:
                try:
                    c = json.loads(cp.read_text())
                except Exception:
                    continue
                if c.get("slot") == a.send and cp.stem != str(t["id"]):
                    cp.unlink()
                    released.append(cp.stem)
            if released:
                print(f"[released claim(s) {', '.join(released)}: the slot was relaunched; "
                      "re-dispatch those tickets to a live slot]")
        deliver_wake(f, backend, a.send, text)
        _charge()
    else:
        # A successful artifact write is delivery for a file-only dispatch.
        _charge()
    return p, t, text, out, digest


# ---------------------------------------------------------------- verdict ----
def cmd_verdict(f: Codic, a) -> int:
    """Machine-written reviewer verdict (I7/I14): status line, exact commit,
    model, and the sha256 of the ticket contract reviewed — so check can
    detect a ticket edited after review and invalidate the verdict."""
    p = _find_ticket(f, a.id)
    t = T.load(p)
    if not a.commit:
        sys.exit("codic verdict needs --commit <sha>: a verdict must name the "
                 "exact commit it reviewed (I14)")
    # #102: --advance is validated BEFORE any write. A rejected operation
    # must not leave a verdict file and bumped review counters behind -
    # consequential state for an operation that never happened.
    adv = str(getattr(a, "advance", "") or "").strip()
    adv_idx = 0
    if adv:
        if a.status != "accept":
            sys.exit(f"--advance belongs to an accept verdict, not {a.status!r}: "
                     "advancement evidence is an accepted revision (6.15)")
        from .board import _objectives
        objs = _objectives(f)
        try:
            adv_idx = int(adv)
            assert 1 <= adv_idx <= len(objs)
        except (ValueError, AssertionError):
            sys.exit(f"--advance {adv!r}: objectives are 1..{len(objs)} "
                     f"({len(objs)} declared in STATE.md ## Objectives)")
    ev = f.evidence_dir / t["id"]
    ev.mkdir(parents=True, exist_ok=True)
    slot = (a.as_agent or "").strip()
    _freshness(f, slot)
    _authz(f, slot, "verdict")
    _fence(f, slot, "file a verdict")
    _integrity(f, "file a verdict")
    boot = S.roster_load(f).get(slot, {}).get("started", "") if slot else ""
    other = _boot_conflict(f, slot, boot, t["id"])
    if other:
        sys.exit(f"one ticket per session: slot {slot!r} booted {boot} already carries "
                 f"ticket {other}'s evidence; relaunch before reviewing {t['id']} (6.1)")
    acc = "\n".join(str(x) for x in (t.get("acceptance") or []))
    accsha = hashlib.sha256(acc.encode()).hexdigest()
    # #36: reject rounds are counted on the ticket itself; an accept resets.
    # The reject also pins the acceptance text it rejected, so check can tell
    # "reworked" from "re-rejected with the same contract" (I19). The
    # bookkeeping write happens BEFORE the contract pin is taken: the pin
    # must match the bytes that stand on disk afterwards, or the reset itself
    # would void the pin (the #29 class).
    fm, tb = T.split(p)
    with S.state_lock(f, f"ticket-{t['id']}"):
        if a.status == "reject":
            fm["attempts"] = int(str(fm.get("attempts") or 0)) + 1
        elif fm.get("attempts"):
            fm["attempts"] = 0
        fm["reviews"] = int(str(fm.get("reviews") or 0)) + 1
        S.atomic_write(p, T.render(fm, tb))
        tsha = hashlib.sha256(p.read_bytes()).hexdigest()
    # verdict-<seq>-<stamp>: the per-ticket review sequence leads the name so
    # sort order IS creation order. A wall-clock stamp alone cannot order
    # verdicts - NTP slew stepped the clock backwards ~0.8s mid-run and made a
    # later verdict sort first (the smoke [26] flake). The microsecond stamp
    # stays for uniqueness (reject then re-review, two reviewers at once),
    # read from ONE clock instant so second and microsecond cannot disagree.
    _ns = time.time_ns()
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(_ns // 1_000_000_000)) + \
        f"-{_ns % 1_000_000:06d}Z"
    out = ev / f"verdict-{int(fm['reviews']):04d}-{stamp}.md"
    body = [a.status, "", f"commit: {a.commit}"]
    if a.model:
        body.append(f"model: {a.model}")
    if slot:
        body.append(f"slot: {slot}")
    if boot:
        body.append(f"boot: {boot}")
    body += [f"ticket-sha: {tsha}"]
    if a.status == "reject":
        body.append(f"acceptance-sha: {accsha}")
        body.append(f"attempt: {fm['attempts']}")
    body.append(f"evidence: {getattr(a, 'evidence', 'walked')}")
    body += ["",
             (a.note or "").strip() or f"{a.status} by {a.as_agent or 'reviewer'}", ""]
    S.atomic_write(out, "\n".join(body))
    # #88: an accept may claim objective advancement. The event's provenance
    # is the verdict itself (independent review, pinned sha). #102: the event
    # id is the hash of the EVIDENCE TUPLE (ticket|commit|objective), not the
    # verdict bytes - the verdict name carries the review counter and the
    # pinned ticket-sha covers mutable metadata, so hashing verdict bytes let
    # a re-accept of identical evidence mint a fresh id and reset the clock.
    # The tuple makes replay a true no-op while distinct accepted revisions
    # stay distinct events.
    if adv_idx:
        eid = hashlib.sha256(f"{t['id']}|{a.commit}|{adv_idx}".encode()).hexdigest()[:16]
        journal = f.state / "progress" / "journal.jsonl"
        journal.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"event": eid, "objective": adv_idx, "ticket": str(t["id"]),
                           "verdict": out.name, "commit": a.commit, "at": S.now_utc()})
        with S.state_lock(f, "progress"):
            existing = journal.read_text() if journal.exists() else ""
            if f'"event": "{eid}"' not in existing:
                with open(journal, "a") as fh:
                    fh.write(line + "\n")
                print(f"advancement event {eid} -> objective {adv_idx} ({objs[adv_idx - 1][:60]})")
            else:
                print(f"advancement event {eid} already recorded; duplicate is a no-op")
    print(f"verdict {a.status}: ticket {t['id']} at commit {a.commit}, "
          f"contract {tsha[:12]} -> {out.relative_to(f.root)}"
          + (f" (reject round {fm['attempts']}; the contract must change before "
             "round three)" if a.status == "reject" and int(fm["attempts"]) >= 2 else ""))
    return 0


# ---------------------------------------------------------------- trail ----
def cmd_trail(f: Codic, a) -> int:
    """Per-ticket decision trail (SPEC 5.3): append-only rows beside the
    artifact; supersede rows keep history. No check rule - an artifact,
    not a gate."""
    ev = f.evidence_dir / a.ticket
    path = ev / "trail.tsv"
    rows = []
    if path.exists():
        for line in path.read_text(errors="replace").splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                rows.append((parts[0], parts[1], parts[2] if len(parts) > 2 else ""))
    if a.decision:
        if a.replaces and not (1 <= a.replaces <= len(rows)):
            sys.exit(f"--replaces {a.replaces}: the trail has {len(rows)} row(s)")
        ev.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with path.open("a") as fh:
            fh.write(f"{ts}\t{a.decision}\t{a.replaces or ''}\n")
        print(f"trail {a.ticket}: row {len(rows) + 1}"
              + (f" supersedes {a.replaces}" if a.replaces else ""))
        return 0
    if not rows:
        print(f"trail {a.ticket}: empty")
        return 0
    superseded = {int(r[2]) for r in rows if r[2].strip().isdigit()}
    live = [(i, r) for i, r in enumerate(rows, 1) if i not in superseded]
    print(f"trail {a.ticket} ({len(live)} live of {len(rows)}):")
    for i, (ts, dec, rep) in live:
        print(f"  {i}. {ts}  {dec}" + (f"  [supersedes {rep}]" if rep else ""))
    return 0


# ---------------------------------------------------------------- merge ----
def _merge_queue(f: Codic) -> list[dict]:
    tickets, _ = T.all_tickets(f.queue)
    q = [t for t in tickets if t.get("_state") == "reviewed" and str(t.get("worktree") or "")]
    return sorted(q, key=lambda t: int(t["id"]))


def cmd_merge(f: Codic, a) -> int:
    """Serialized landing of reviewed worktrees (SPEC 6.7). Does not move tickets."""
    if a.action == "next":
        _freshness(f, getattr(a, "as_agent", ""))
        _authz(f, getattr(a, "as_agent", ""), "merge")
        _fence(f, getattr(a, "as_agent", ""), "land a merge")
        _integrity(f, "land a merge")
    lock = f.state / "merge.lock"

    def git(args, cwd=None, check=True):
        r = subprocess.run(["git", "-C", str(cwd or f.repo), *args],
                           capture_output=True, text=True)
        if check and r.returncode != 0:
            sys.exit(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()[:300]}")
        return r

    if a.action == "status":
        print(f"lock: HELD {lock.read_text().strip()}" if lock.exists() else "lock: free")
        q = _merge_queue(f)
        if not q:
            print("queue: empty")
        for t in q:
            print(f"queue: {t['id']} {t['title'][:60]} ({t['worktree']})")
        return 0
    q = _merge_queue(f)
    if not q:
        print("merge queue empty (tickets in reviewed with worktree: enter it)")
        return 0
    # #39: the silent-revert incident class (aisf docs/incidents.md) - HEAD
    # advanced while the index kept an older tree, and the next
    # `git add -A && git commit` committed a revert of landed work with no
    # error anywhere. Never land a merge on an index that disagrees with HEAD;
    # git's own refusal reads like a conflict and sends operators hunting the
    # wrong worktree.
    staged = [ln for ln in git(["status", "--porcelain"], check=False).stdout.splitlines()
              if ln[:1] not in (" ", "?", "")]
    if staged:
        sys.exit(f"refusing to land on a dirty index: {len(staged)} staged change(s) in "
                 f"{f.repo} do not match HEAD; commit them or `git reset` first "
                 "(landing on a desynced index is the silent-revert class)")
    if lock.exists():
        holder = lock.read_text().strip()
        pid = int(holder.split()[0]) if holder.split() and holder.split()[0].isdigit() else 0
        alive = False
        if pid:
            try:
                os.kill(pid, 0)
                alive = True
            except OSError:
                alive = False
        if alive and not a.force:
            sys.exit(f"merge lock held (pid {holder}); wait for it or use --force")
        print(f"[replacing {'stale' if not alive else 'forced'} merge lock: {holder}]")
    for t in q:
        # #48: a reviewed ticket whose branch is already merged awaits the
        # approver's close-out, not a merge - skip it and take the next
        # mergeable ticket, or the whole queue stalls behind close-out latency
        # exit-0-is-not-done (competitor take): re-read the ticket from disk at
        # landing time — the snapshot may be stale; the state on disk is the truth
        tp = _find_ticket(f, t["id"])
        if tp.parent.name != "reviewed":
            print(f"[skip {t['id']}: left the queue between snapshot and landing "
                  f"(now in {tp.parent.name})]")
            continue
        wt = Path(str(t["worktree"]))
        if not wt.is_absolute():
            wt = f.repo / wt
        if not wt.is_dir():
            sys.exit(f"ticket {t['id']}: worktree {wt} does not exist")
        branch = git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=wt).stdout.strip()
        if branch == git(["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip():
            sys.exit(f"ticket {t['id']}: worktree is on the current branch {branch}; nothing to merge")
        if git(["merge-base", "--is-ancestor", branch, "HEAD"], check=False).returncode == 0:
            # crash reconciliation (competitor take): git is the truth; if a
            # previous merge landed but died before the ledger line, repair the
            # ledger instead of silently skipping the audit trail
            sha = git(["rev-parse", "--short", "HEAD"]).stdout.strip()
            led = f.ledger_path.read_text() if f.ledger_path.exists() else ""
            if f"merge ticket {t['id']} branch {branch}" not in led:
                S.ledger_append(f, "orchestrator",
                                f"merge ticket {t['id']} branch {branch} at {sha} (reconciled)")
                print(f"ticket {t['id']}: branch {branch} was already merged; ledger "
                      f"reconciled at {sha} — approver still moves the ticket (R1)")
            else:
                print(f"[skip {t['id']}: branch {branch} already merged, awaiting "
                      "close-out by the approver (R1)]")
            continue
        break
    else:
        print(f"merge queue: {len(q)} ticket(s), none mergeable "
              "(already merged, awaiting close-out); approver moves them to done")
        return 0
    pre = git(["rev-parse", "HEAD"]).stdout.strip()
    S.atomic_write(lock, f"{os.getpid()} ticket {t['id']} pre {pre} {S.now_utc()}\n")
    try:
        m = git(["merge", "--no-ff", "-m", f"ticket {t['id']}: {t['title']}", branch], check=False)
        if m.returncode != 0:
            git(["merge", "--abort"], check=False)
            if git(["rev-parse", "HEAD"]).stdout.strip() != pre:
                # HEAD moved and the merge still failed: an anomaly, not a
                # conflict — rewind to the recorded pre-merge commit
                git(["reset", "--hard", pre], check=False)
                print(f"[rewound {f.repo} to pre-merge {pre[:9]} after failed merge]")
            sys.exit(f"ticket {t['id']}: merge of {branch} conflicts; resolve in {wt}, "
                     f"then run `codic merge next` again\n{m.stdout.strip()[:300]}")
        sha = git(["rev-parse", "--short", "HEAD"]).stdout.strip()
        S.ledger_append(f, "orchestrator", f"merge ticket {t['id']} branch {branch} at {sha}")
        print(f"merged ticket {t['id']}: {branch} -> {sha}; ledger line appended")
        # #39: the silent-revert incident class (aisf docs/incidents.md): HEAD
        # advanced but the index kept an older tree; the next
        # `git add -A && git commit` - by anyone, for any reason - commits a
        # revert of what just landed, and nothing errors. Catch it at landing.
        staged = [ln for ln in git(["status", "--porcelain"], check=False).stdout.splitlines()
                  if ln[:1] not in (" ", "?", "")]
        if staged:
            S.ledger_append(f, "orchestrator",
                            f"merge ticket {t['id']} landed with index desync "
                            f"({len(staged)} staged path(s)) at {sha}")
            print(f"[WARN] index does not match the new HEAD: {len(staged)} staged "
                  "change(s) after landing (silent-revert class). Repair before any "
                  f"commit: `git -C {f.repo} reset` (worktree files stay; the index "
                  "follows HEAD) — `git add -A && git commit` right now would "
                  "commit a revert of landed work")
    finally:
        lock.unlink(missing_ok=True)
    return 0


# ---------------------------------------------------------------- report ----
def _contract_sha(fm: dict) -> str:
    return T.contract_sha(fm)


def _verdict_pins(f: Codic, tid: str, cur_bytes: bytes) -> bool:
    """#78: True when a verdict in the ticket's evidence pins the ticket's
    CURRENT bytes. Those bytes are the historical record a review answered;
    mutable bookkeeping must never rewrite them (the I14 incident class)."""
    ev = f.evidence_dir / tid
    if not ev.exists():
        return False
    cur = hashlib.sha256(cur_bytes).hexdigest()
    for vp in ev.glob("verdict*.md"):
        if cur in re.findall(r"^ticket-sha:\s*([0-9a-f]{64})\s*$",
                             vp.read_text(errors="replace"), re.M):
            return True
    return False


def cmd_report(f: Codic, a) -> int:
    """The worker's completion signal: durable report file, watchdog disarm,
    orchestrator wake. A finish without a report is indistinguishable from a
    dead agent, so this is the step the dispatch footer and role skills name."""
    p = _find_ticket(f, a.id)
    t = T.load(p)
    H.validate_name(a.as_agent)
    _freshness(f, a.as_agent)
    _authz(f, a.as_agent, "report")
    cp = f.claims_dir / f"{t['id']}.claim"
    if cp.exists():
        try:
            claim = json.loads(cp.read_text())
        except Exception:
            claim = {}
        if claim.get("slot") and claim["slot"] != a.as_agent:
            sys.exit(f"ticket {t['id']} is claimed by {claim['slot']!r} "
                     f"(epoch {claim.get('epoch')}, {claim.get('at')}); a report from "
                     f"{a.as_agent!r} is refused — if ownership moved, re-dispatch with "
                     "`codic dispatch --send` (it re-claims at the next epoch)")
    line = a.line.strip()
    if not line:
        sys.exit("codic report needs a one-line summary")
    wake = (a.wake or str(f.cfg["watchdog"].get("wake") or "")
            or f.role_cfg("orchestrator")["prefix"])
    H.validate_name(wake)
    stamp = S.now_utc()
    boot = S.roster_load(f).get(a.as_agent, {}).get("started", "")
    other = _boot_conflict(f, a.as_agent, boot, t["id"])
    if other:
        sys.exit(f"one ticket per session: slot {a.as_agent!r} booted {boot} already "
                 f"reported ticket {other}; stop and relaunch the slot before "
                 f"reporting {t['id']} (6.1)")
    f.reports_dir.mkdir(parents=True, exist_ok=True)
    # #78: an identical re-report (same slot, status, line as the ticket's
    # latest report) is a no-op: no second file, no second wake, no second
    # pass over the bookkeeping. Reporting is a claim about the world, and
    # repeating the claim does not change the world.
    for rp in sorted(f.reports_dir.glob(f"*-{t['id']}-*.md"))[-1:]:
        head = rp.read_text(errors="replace").splitlines()
        parts = head[0].split("  ") if head else []
        if (len(head) >= 2 and len(parts) >= 4
                and parts[1] == a.as_agent and parts[2] == f"ticket {t['id']}"
                and parts[3].split()[0] == a.status and head[1].strip() == line):
            print(f"already reported: {rp.name}; identical re-report is a no-op (6.6)")
            return 0
    # #78: bookkeeping lands BEFORE the report file. A crash between the two
    # replays cleanly: the writes below are conditional, so the replay fixes
    # the missing artifact without double-counting.
    # #65: blocked loops are bounded like reject loops (I19's sibling, the
    # hop cap Munder Difflin converged on). A re-block at a byte-identical
    # contract is the same wall, so a second one raises an ask and dispatch
    # refuses until the contract changes or the human answers.
    extra = ""
    fm, tb = T.split(p)
    pinned = _verdict_pins(f, str(t["id"]), p.read_bytes())
    if a.status == "blocked":
        csha = _contract_sha(fm)
        if fm.get("block-contract") and str(fm["block-contract"]) != csha:
            n = 1  # the contract moved: new wall, fresh count
        else:
            n = int(fm.get("blocks") or 0) + 1
        if (int(fm.get("blocks") or 0) != n
                or str(fm.get("block-contract") or "") != csha) and not pinned:
            fm["blocks"] = n
            fm["block-contract"] = csha
            S.atomic_write(p, T.render(fm, tb))
        elif pinned:
            extra = ("; counter NOT written: a verdict pins the ticket's current "
                     "bytes - the report file is the record (I14)")
        if n >= 2:
            already = False
            if f.asks_dir.exists():
                for ap in f.asks_dir.glob("*.md"):
                    atext = ap.read_text(errors="replace")
                    if ("status: open" in atext and "topic: blocked-loop" in atext
                            and f"ticket: {t['id']}" in atext):
                        already = True
                        break
            if already:
                extra += f"; blocked-loop ask already open for {t['id']}"
            else:
                cmd_ask(f, argparse.Namespace(
                    ticket=t["id"],
                    question=(f"ticket {t['id']} blocked twice at the same contract "
                              f"(unchanged question/acceptance/files): {line}"),
                    option=["change the contract", "fix the environment and retry",
                            "abandon the ticket"],
                    recommend="change the contract", topic="blocked-loop",
                    as_agent=a.as_agent))
                extra += (f"; block round {n} at an unchanged contract - escalated "
                          "as an ask, re-dispatch is refused until the contract "
                          "changes or the ask is answered (6.6)")
        elif n == 1:
            extra = f"; block round {n} (a second block at the same contract escalates)"
    elif int(fm.get("blocks") or 0) > 0 or fm.get("block-contract"):
        # #77/#78: the reset fires only on a real counter (typed ints made
        # "0" falsy at the source), and never over verdict-pinned bytes:
        # rewriting a pinned ticket voids the pin - the four I14 incidents.
        if pinned:
            extra = ("; block counter left in place: a verdict pins the ticket's "
                     "current bytes - rewriting them would void the pin (I14)")
        else:
            fm["blocks"] = 0
            fm.pop("block-contract", None)
            S.atomic_write(p, T.render(fm, tb))
    stamp = S.now_utc()
    out = f.reports_dir / (f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
                           f"-{t['id']}-{a.status}.md")
    S.atomic_write(out, f"{stamp}  {a.as_agent}  ticket {t['id']}  {a.status}"
                        f"{f'  boot={boot}' if boot else ''}\n{line}\n")
    disarmed = []
    wd = f.watches_dir
    for w in sorted(wd.glob("*.watch")) if wd.exists() else []:
        if (wd / (w.stem + ".cancelled")).exists() or (wd / (w.stem + ".result")).exists():
            continue
        try:
            reg = json.loads(w.read_text())
        except Exception:
            continue
        if reg.get("target") == a.as_agent:
            S.atomic_write(wd / (w.stem + ".cancelled"), stamp + "\n")
            disarmed.append(w.stem)
    backend = H.get(f)
    msg = f"report {out.name}"
    if backend.interactive:
        try:
            sfx = deliver_wake(f, backend, wake,
                               f"{a.as_agent}: ticket {t['id']} {a.status} — {line}")
            msg += f", woke {wake}" + sfx
        except SystemExit as e:
            msg += f"; wake FAILED ({e}) — report file stands, read it on boot (6.5)"
    else:
        msg += f"; backend '{backend.name}' cannot wake {wake} — report file stands"
    if disarmed:
        msg += ", disarmed " + " ".join(disarmed)
    print(msg + extra)
    return 0


# ------------------------------------------------------------- epoch ----
def _epoch_state(f: Codic, name: str):
    """Epoch verdict for a roster slot (#67), or None if not managed.
    Expiry is mechanical: age, wake count, Law-revision drift. It never
    asks the session whether IT feels degraded - a corrupted context is
    not a reliable judge of its own corruption."""
    cfg = f.cfg.get("epoch") or {}
    if not cfg.get("enabled"):
        return None
    roster = S.roster_load(f)
    entry = roster.get(name)
    if not entry or entry.get("role") not in [str(r) for r in (cfg.get("roles") or [])]:
        return None
    ep = entry.get("epoch") or {}
    reasons = []
    try:
        age = int(time.time() - datetime.datetime.strptime(
            entry.get("started", ""), "%Y-%m-%dT%H:%M:%SZ"
        ).replace(tzinfo=datetime.timezone.utc).timestamp())
    except ValueError:
        age = 0
    mx = int(cfg.get("max_age_secs") or 0)
    if mx and age > mx:
        reasons.append(f"age {age}s > {mx}s")
    wakes = int(ep.get("wakes") or 0)
    mxw = int(cfg.get("max_wakes") or 0)
    if mxw and wakes >= mxw:
        reasons.append(f"wakes {wakes} >= {mxw}")
    cur = S.state_rev(f)
    boot = ep.get("booted_rev") or {}
    if boot and boot.get("law") and boot.get("law") != cur["law"]:
        reasons.append(f"law {boot['law']} superseded by {cur['law']}")
    if ep.get("superseded_by"):
        reasons.append(f"superseded by {ep['superseded_by']}")
    return {"entry": entry, "reasons": reasons, "age": age, "wakes": wakes,
            "boot": boot, "rev": cur}


def _integrity(f: Codic, action: str) -> None:
    """#82: consequential operations - anything granting new authority or
    releasing constraints - require an unmodified install tree. Finalization
    (report, answer, ask, window close, epoch rotate) is NEVER refused: an
    integrity failure must not strand in-flight work or a held device."""
    drift = S.install_drift(f)
    if drift and drift[1]:
        sys.exit(f"cannot {action}: install tree differs from pinned harness "
                 f"{drift[0]} ({', '.join(drift[1][:4])}). The fleet does not edit "
                 "its own governance (6.12): restore with `git -C .codic checkout -- "
                 "<file>` or file the change upstream. Finalization operations "
                 "remain available.")


def _authz(f: Codic, slot: str, authority: str) -> None:
    """#85: fencing says WHO; this says WHAT. A slot's role holds only the
    authorities its config grants; refusals name the missing authority.

    #104: this is COOPERATIVE enforcement inside one trust domain - it
    stops a misconfigured or confused agent, not a hostile process with
    shell or filesystem access. Default mode passes through when no slot
    is named (maintainer-operated commands) or the role is unlisted
    (backward compatibility). `[authz] strict = true` closes the
    omit-the-`--as` hole for consequential mutations: the slot must be a
    roster-recognized identity whose role is explicitly listed. The
    maintainer escape hatch is the documented env var CODIC_MAINTAINER=1
    - cooperative by design, not authentication."""
    table = f.cfg.get("authz") or {}
    strict = bool(table.get("strict"))
    if not slot:
        if strict and not os.environ.get("CODIC_MAINTAINER"):
            sys.exit(f"this mutation ({authority}) names no slot: with [authz] strict "
                     "every consequential command carries --as <roster-slot>, or runs "
                     "with CODIC_MAINTAINER=1 for maintainer operation (6.14)")
        return
    role = S.roster_load(f).get(slot, {}).get("role", "")
    if strict:
        if not role:
            sys.exit(f"{slot} is not a roster-recognized identity: with [authz] strict "
                     "consequential mutations require a booted slot (6.14)")
        if role not in table:
            sys.exit(f"role {role!r} (slot {slot}) is absent from [authz]: strict mode "
                     "grants nothing implicitly - list the role and its authorities (6.14)")
    if not role:
        return
    if role not in table:
        return
    allowed = table[role]
    if allowed and authority not in allowed:
        sys.exit(f"{slot} (role {role}) lacks authority {authority!r}; "
                 f"granted: {', '.join(allowed) or 'none'} - the role's [authz] "
                 "list in codic.toml is the contract (6.14)")


def _freshness(f: Codic, slot: str) -> None:
    """#84: expiry was evaluated only at wake delivery, so a slot that
    received no wakes was never evaluated - it stayed authorized while
    reasoning from a stale context. Every command a slot names itself in
    now evaluates expiry on the slot's own next action: managed and
    expired -> the directive rides on stderr (stdout stays the command's
    own artifact); the fence still refuses consequential mutations, so an
    idle-stale slot is safe and a working one is caught."""
    st = _epoch_state(f, slot) if slot else None
    if st and st["reasons"]:
        print(f"[epoch directive] {slot}: EXPIRED ({'; '.join(st['reasons'])}) - "
              f"run `codic epoch rotate {slot}` before further consequential work; "
              "the handoff is state, not memory (6.9)", file=sys.stderr)


def _fence(f: Codic, slot: str, action: str) -> None:
    """#68: a retired epoch does not get to change state. Consequential
    mutations name their slot; if that slot's epoch is expired (age, wakes,
    superseded Law, or a named successor), the mutation is refused with the
    way back: re-read the authoritative files, or rotate."""
    if not slot:
        return
    st = _epoch_state(f, slot)
    if st and st["reasons"]:
        sys.exit(f"{slot} cannot {action}: epoch retired ({'; '.join(st['reasons'])}). "
                 "Re-read STATE.md and the board — or rotate: codic epoch rotate "
                 f"{slot}. A session booted against superseded state does not get "
                 "to change state (6.9).")


def deliver_wake(f: Codic, backend, name: str, msg: str) -> str:
    """The single wake-delivery path (#67): every wake to an epoch-managed
    slot passes here, so rotation is enforced by the mechanism that already
    reaches the session - not by a prompt asking it to self-assess. Returns
    a status suffix for the caller's print."""
    st = _epoch_state(f, name)
    if st is None:
        backend.prompt(name, msg, wait=False, timeout_ms=0)
        return ""
    cfg = f.cfg.get("epoch") or {}
    if st["reasons"]:
        if str(cfg.get("mode", "rotate")) == "directive":
            backend.prompt(name,
                           f"EPOCH EXPIRED ({'; '.join(st['reasons'])}): run "
                           f"`codic epoch rotate {name}` before further consequential "
                           f"work; the handoff is state, not memory.\n\n{msg}",
                           wait=False, timeout_ms=0)
            return f" [epoch directive: {'; '.join(st['reasons'])}]"
        try:
            _epoch_swap(f, backend, name, extra=msg)
            return f" [epoch rotated: {'; '.join(st['reasons'])}]"
        except SystemExit as e:
            backend.prompt(name, msg, wait=False, timeout_ms=0)
            return f" [epoch swap FAILED ({e}); woke the stale epoch instead]"
    roster = S.roster_load(f)
    if name in roster and isinstance(roster[name].get("epoch"), dict):
        roster[name]["epoch"]["wakes"] = st["wakes"] + 1
        S.roster_save(f, roster)
    backend.prompt(name, msg, wait=False, timeout_ms=0)
    return ""


def _epoch_manifest(f: Codic, role: str, name: str) -> str:
    """Compact role boot: current Law + board + outstanding mechanical work
    and asks. Pointers and L1-budgeted renders, never the full history."""
    cur = S.state_rev(f)
    parts = [f"EPOCH BOOT — {name} ({role}); law {cur['law']} ledger {cur['ledger']}.",
             "You are a fresh epoch: what you know is below or in the files named.", ""]
    law = S.law_section(f).rstrip()
    if law:
        parts += ["## Law (current)", law, ""]
    obj = B._objectives(f)
    if obj:
        parts += ["## Objectives", *obj, ""]
    if f.board_path.exists():
        parts += [f.board_path.read_text(errors="replace").rstrip(), ""]
    jobs = [rf.stem for rf in sorted(f.runs_dir.glob("*.wake"))
            if not (f.runs_dir / f"{rf.stem}.result").exists()] if f.runs_dir.exists() else []
    parts.append("running jobs: " + (", ".join(jobs) if jobs else "none"))
    # #86/#106: finished jobs the successor has not acknowledged ride the
    # boot manifest - a delivered wake is not proof anyone read the result
    unack = [rf.stem for rf in sorted(f.runs_dir.glob("*.result"))
             if not (f.runs_dir / f"{rf.stem}.ack").exists()] if f.runs_dir.exists() else []
    if unack:
        parts.append("jobs finished, unacknowledged: " + ", ".join(unack)
                     + " — read the results, then `codic jobs --ack <job>`")
    asks = [p.name for p in sorted(f.asks_dir.glob("*.md"))
            if "status: open" in p.read_text(errors="replace")] if f.asks_dir.exists() else []
    parts.append("open asks: " + (", ".join(asks) if asks else "none"))
    return "\n".join(parts)


def _epoch_swap(f: Codic, backend, name: str, extra: str = "") -> Path:
    """Retire the epoch and boot a fresh one in its slot, at a wake boundary.
    Handoff first (pointers, not copies), then stop, launch, manifest. The
    original wake rides along so no signal is lost."""
    # #103: retire-then-boot is a check-then-mutate on the roster; one lock
    # per slot keeps two swappers from double-booting or orphaning a pane.
    with S.state_lock(f, f"epoch-{name}"):
        return _epoch_swap_locked(f, backend, name, extra)


def _epoch_swap_locked(f: Codic, backend, name: str, extra: str) -> Path:
    roster = S.roster_load(f)
    entry = roster.get(name)
    if not entry:
        sys.exit(f"{name} is not in the roster; nothing to rotate")
    role = entry.get("role", "")
    ep = entry.get("epoch") or {}
    st = _epoch_state(f, name)
    f.epoch_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    handoff = f.epoch_dir / f"{name}-{ts}.md"
    jobs = [rf.stem for rf in sorted(f.runs_dir.glob("*.wake"))
            if not (f.runs_dir / f"{rf.stem}.result").exists()] if f.runs_dir.exists() else []
    S.atomic_write(handoff, "\n".join([
        f"# epoch handoff — {name} ({role}) retired {S.now_utc()}",
        f"booted_rev: law {ep.get('booted_rev', {}).get('law', '?')} "
        f"ledger {ep.get('booted_rev', {}).get('ledger', '?')}",
        f"current_rev: {json.dumps(S.state_rev(f))}",
        f"wakes_used: {ep.get('wakes', 0)}",
        f"age_secs: {st['age'] if st else 'unmanaged'}",
        "",
        "outstanding jobs: " + (", ".join(jobs) if jobs else "none"),
        f"board: {f.board_path}",
        f"ledger: {f.ledger_path}",
        f"claims: {f.claims_dir}",
        f"asks: {f.asks_dir}",
        "",
    ]))
    backend.stop(name, entry)
    del roster[name]
    S.roster_save(f, roster)
    _start_slot(f, backend, role, name)
    backend.prompt(name, _epoch_manifest(f, role, name)
                   + (f"\n\nwake: {extra}" if extra else ""), wait=False, timeout_ms=0)
    return handoff


def cmd_epoch(f: Codic, a) -> int:
    cfg = f.cfg.get("epoch") or {}
    if a.action == "status":
        if not cfg.get("enabled"):
            print("epoch: disabled ([epoch] enabled = false); sessions run unbounded")
            return 0
        roster = S.roster_load(f)
        shown = 0
        for name in sorted(roster):
            st = _epoch_state(f, name)
            if st is None:
                continue
            shown += 1
            verdict = ("fresh" if not st["reasons"]
                       else "EXPIRED: " + "; ".join(st["reasons"]))
            boot = st["boot"]
            print(f"{name} ({st['entry'].get('role')}): age {st['age']}s, "
                  f"wakes {st['wakes']}, booted law {boot.get('law', '?')} "
                  f"now {st['rev']['law']} -> {verdict}")
        if not shown:
            print("epoch: enabled, no managed slots in the roster "
                  f"(roles: {', '.join(str(r) for r in cfg.get('roles') or [])})")
        return 0
    if a.action == "rotate":
        backend = H.get(f)
        if not backend.interactive:
            sys.exit(f"backend '{backend.name}' cannot stop or launch agents; "
                     "rotation needs herdr or tmux")
        name = a.slot or "orchestrator"
        if name not in S.roster_load(f):
            sys.exit(f"{name} is not in the roster; nothing to rotate")
        # detached: the swap stops the pane, which may be the pane running
        # this command - the swap must outlive it (same primitive as run)
        codic = f.root / "bin" / "codic"
        subprocess.Popen(["setsid", "sh", "-c",
                          f"{H._shq(str(codic))} _epochswap {H._shq(name)}"],
                         start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print(f"epoch rotation for {name} spawned detached; handoff lands in "
              f"{f.epoch_dir.name}/; the fresh slot gets the boot manifest")
        return 0
    sys.exit(f"unknown epoch action {a.action}")


def cmd_epochswap(f: Codic, a) -> int:
    backend = H.get(f)
    if not backend.interactive:
        sys.exit(f"backend '{backend.name}' cannot swap sessions")
    h = _epoch_swap(f, backend, a.slot)
    print(f"rotated {a.slot}; handoff {h.relative_to(f.root)}")
    return 0


# ------------------------------------------------------------- asks ----
def _ask_wake(f: Codic, msg: str) -> str:
    wake = (str(f.cfg["watchdog"].get("wake") or "")
            or f.role_cfg("orchestrator")["prefix"])
    backend = H.get(f)
    if not backend.interactive:
        return f"; backend '{backend.name}' cannot wake {wake} — ask file stands"
    try:
        sfx = deliver_wake(f, backend, wake, msg)
        return f", woke {wake}" + sfx
    except SystemExit as e:
        return f"; wake FAILED ({e}) — ask file stands"


def cmd_ask(f: Codic, a) -> int:
    """Queue a human decision (SPEC 6.8): the question, its options, and a
    recommendation become a durable artifact instead of pane scrollback."""
    p = _find_ticket(f, a.ticket)
    t = T.load(p)
    _freshness(f, a.as_agent or "")
    _authz(f, a.as_agent or "", "ask")
    q = a.question.strip()
    if not q:
        sys.exit("codic ask needs a question")
    if a.recommend and a.option and a.recommend not in a.option:
        sys.exit(f"--recommend {a.recommend!r} is not one of the declared options")
    asked_by = a.as_agent or "orchestrator"
    topic = (a.topic or q.split(":")[0].split()[0]).lower().strip("?.")
    d = f.asks_dir
    d.mkdir(parents=True, exist_ok=True)
    _ns = time.time_ns()  # one read: second and microsecond from one instant
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(_ns // 1_000_000_000)) + \
        f"-{_ns % 1_000_000:06d}"
    out = d / f"{ts}-{t['id']}.md"
    if out.exists():
        sys.exit(f"ask file already exists: {out} (two asks in the same microsecond "
                 "on one ticket: answer or rename the first)")
    lines = ["status: open", f"ticket: {t['id']}", f"asked-by: {asked_by}",
             f"topic: {topic}", f"asked: {ts}"]
    lines += [f"option: {o}" for o in a.option]
    if a.recommend:
        lines.append(f"recommend: {a.recommend}")
    lines += ["", q, ""]
    S.atomic_write(out, "\n".join(lines))
    S.ledger_append(f, asked_by, f"ask on ticket {t['id']}: {q[:80]}",
                    f"state/asks/{out.name}")
    print(f"ask {out.name}" + _ask_wake(f, f"decision needed (ticket {t['id']}): {q}"))
    return 0


def cmd_answer(f: Codic, a) -> int:
    _freshness(f, getattr(a, "as_agent", ""))
    _authz(f, getattr(a, "as_agent", ""), "answer")
    _fence(f, getattr(a, "as_agent", ""), "answer an ask")
    d = f.asks_dir
    cand = sorted(d.glob(f"*-{a.ask}.md")) + sorted(d.glob(f"{a.ask}.md")) \
        if d.exists() else []
    cand = sorted(set(cand))
    if not cand:
        sys.exit(f"no ask matches {a.ask!r} (state/asks/)")
    if len(cand) > 1:
        sys.exit(f"{a.ask!r} matches {len(cand)} asks: "
                 + ", ".join(p.stem for p in cand) + " — name one exactly")
    p = cand[0]
    text = p.read_text()
    if re.search(r"^status:\s*answered\s*$", text, re.M):
        sys.exit(f"ask {p.stem} is already answered; a changed mind is a new ask")
    dec = a.decision.strip()
    if not dec:
        sys.exit("codic answer needs the decision text")
    rec = (re.search(r"^recommend:\s*(.*)$", text, re.M) or [None, ""])[1].strip()
    overridden = bool(rec) and rec.lower() not in dec.lower()
    text = re.sub(r"^status:\s*open\s*$", "status: answered", text, flags=re.M)
    stamp = S.now_utc()
    text += f"answered: {stamp}\nanswer: {dec}\n"
    S.atomic_write(p, text)
    lid = S.ledger_append(f, "maintainer", f"answer to {p.stem}: {dec[:80]}",
                          f"state/asks/{p.name}"
                          + (" (overrode the recommendation)" if overridden else ""))
    asked_by = (re.search(r"^asked-by:\s*(.*)$", text, re.M) or [None, ""])[1].strip()
    # #65: answering a blocked-loop ask is the human releasing the gate -
    # the orchestrator may re-dispatch without a contract change
    released = ""
    topic_v = (re.search(r"^topic:\s*(\S+)", text, re.M) or [None, ""])[1]
    ticket_v = (re.search(r"^ticket:\s*(\S+)", text, re.M) or [None, ""])[1]
    if topic_v == "blocked-loop" and ticket_v:
        try:
            tp = _find_ticket(f, ticket_v)
        except SystemExit:
            tp = None
        if tp:
            tfm, ttb = T.split(tp)
            if tfm.get("blocks"):
                tfm["blocks"] = 0
                tfm.pop("block-contract", None)
                S.atomic_write(tp, T.render(tfm, ttb))
                released = f"; ticket {ticket_v} released from the blocked-loop gate"
    # #83: answering a burn-budget ask is the authorized disposition - the
    # grant raises the package ceiling by one budget. Burn itself is never
    # reset: the history of what the lineage cost stays on the record.
    if topic_v == "burn-budget" and ticket_v:
        gp = f.state / "burn" / f"{ticket_v}.grant"
        gp.parent.mkdir(parents=True, exist_ok=True)
        try:
            cur = int(gp.read_text().strip() or 0)
        except (ValueError, OSError):
            cur = 0
        gp.write_text(str(cur + int(f.cfg["burn"]["package"])) + "\n")
        released = (f"; package {ticket_v} granted {f.cfg['burn']['package']} more "
                    "dispatches (burn history kept)")
    print(f"answered {p.stem}, ledger [{lid}]"
          + (" [overrode recommendation]" if overridden else "")
          + released
          + _ask_wake(f, f"ask {p.stem} answered: {dec}"))
    return 0


def cmd_asks(f: Codic, a) -> int:
    since = a.since.strip()
    rows = []
    if f.asks_dir.exists():
        for p in sorted(f.asks_dir.glob("*.md")):
            text = p.read_text(errors="replace")
            asked = (re.search(r"^asked:\s*(\S+)", text, re.M) or [None, ""])[1]
            if since and asked < since:
                continue
            topic = (re.search(r"^topic:\s*(\S+)", text, re.M) or [None, "other"])[1]
            rec = (re.search(r"^recommend:\s*(.*)$", text, re.M) or [None, ""])[1].strip()
            ans = (re.search(r"^answer:\s*(.*)$", text, re.M) or [None, ""])[1].strip()
            answered = bool(re.search(r"^status:\s*answered\s*$", text, re.M))
            over = answered and bool(rec) and rec.lower() not in ans.lower()
            rows.append((topic, answered, over))
    if not rows:
        print("asks: none" + (f" since {since}" if since else ""))
        return 0
    topics: dict[str, list] = {}
    for topic, answered, over in rows:
        t = topics.setdefault(topic, [0, 0, 0])
        t[0] += 1
        t[1] += answered
        t[2] += over
    print(f"asks{' since ' + since if since else ''} ({len(rows)} total):")
    for topic, (n, ans_n, over_n) in sorted(topics.items(), key=lambda kv: -kv[1][0]):
        flag = "  <- Law candidate: this class recurs; decide it once, write the line" \
            if n >= 3 else ""
        print(f"  {topic}: {n} ask(s), {ans_n} answered, {over_n} overridden{flag}")
    return 0


# ----------------------------------------------------- detached runs ----
def _arm_watchdog(f: Codic, target: str, why: str, after: int, wake: str) -> str:
    """Register-then-sleep pattern (6.5): the wake registration exists before
    the timer process does, and the wake target must resolve now."""
    wd = f.watches_dir
    wd.mkdir(parents=True, exist_ok=True)
    backend = H.get(f)
    if not backend.interactive:
        sys.exit("a watchdog must be able to wake someone by name; "
                 f"backend '{backend.name}' cannot")
    H.validate_name(target)
    wake = wake or str(f.cfg["watchdog"].get("wake") or "") or f.role_cfg("orchestrator")["prefix"]
    H.validate_name(wake)
    if not backend.resolve(wake):
        sys.exit(f"watchdog wake target {wake!r} does not resolve in the harness; "
                 "refusing to arm a watch nobody will hear from (I10)")
    if not backend.resolve(target):
        sys.exit(f"{target!r} does not resolve in the harness; nothing to watch")
    after = after or int(f.cfg["watchdog"]["after_secs"])
    reg = {"target": target, "wake": wake, "why": why or "", "after": after, "set_at": S.now_utc()}
    # ids must never collide (issue #16): two arms in the same second used to
    # share wd<epoch> and the second silently replaced the first. Claim the
    # id atomically with O_EXCL and step the counter until the slot is free.
    base = wid = f"wd{int(time.time())}"
    n = 1
    while True:
        try:
            fd = os.open(wd / f"{wid}.watch", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            break
        except FileExistsError:
            n += 1
            wid = f"{base}-{n}"
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(reg) + "\n")
    codic = f.root / "bin" / "codic"
    wrapper = (f"sleep {after}; {H._shq(str(codic))} _watchfire {wid} "
               f">>{H._shq(str(wd / (wid + '.log')))} 2>&1")
    subprocess.Popen(["setsid", "sh", "-c", wrapper], start_new_session=True,
                     cwd=str(f.repo), stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return wid


def cmd_watch(f: Codic, a) -> int:
    wd = f.watches_dir
    if a.action == "arm":
        if not a.id_or_agent:
            sys.exit("codic watch arm needs an agent name")
        wid = _arm_watchdog(f, a.id_or_agent, a.why or "", a.after, a.wake or "")
        print(f"watchdog {wid}: wakes the watcher in {a.after or int(f.cfg['watchdog']['after_secs'])}s "
              f"if {a.id_or_agent} has not reported")
        return 0
    if a.action == "cancel":
        if not (wd / f"{a.id_or_agent}.watch").exists():
            sys.exit(f"no watchdog {a.id_or_agent}")
        S.atomic_write(wd / f"{a.id_or_agent}.cancelled", S.now_utc() + "\n")
        print(f"watchdog {a.id_or_agent} cancelled (the report landed)")
        return 0
    if a.action == "list":
        for w in sorted(wd.glob("*.watch")) if wd.exists() else []:
            reg = json.loads(w.read_text())
            state = ("cancelled" if (wd / (w.stem + ".cancelled")).exists()
                     else "fired" if (wd / (w.stem + ".result")).exists() else "armed")
            print(f"{w.stem:<12} {state:<9} watch {reg['target']:<14} wake {reg['wake']:<14} "
                  f"after {reg['after']}s ({reg['set_at']}) {reg['why']}")
        return 0
    sys.exit(f"unknown watch action {a.action}")


def cmd_watchfire(f: Codic, a) -> int:
    wf = f.watches_dir / f"{a.id}.watch"
    if not wf.exists() or (f.watches_dir / (a.id + ".cancelled")).exists():
        return 0
    reg = json.loads(wf.read_text())
    state = "unknown"
    try:
        state = H.get(f).list_agents().get(reg["target"], {}).get("state", "absent")
    except SystemExit:
        pass
    S.atomic_write(f.watches_dir / f"{a.id}.result",
                   json.dumps({"fired": S.now_utc(), "target_state": state}) + "\n")
    line = (f"watchdog {a.id}: {reg['target']} state={state} {reg['after']}s after "
            f"{reg['why'] or 'dispatch'} — no report landed; check it")
    try:
        sfx = deliver_wake(f, H.get(f), reg["wake"], line)
        print(f"woke {reg['wake']}: {line}" + sfx)
    except SystemExit as e:
        print(f"wake failed ({e}); result file stands — the watcher reads it on boot (6.5)")
    return 0


def cmd_run(f: Codic, a) -> int:
    backend = H.get(f)
    if not backend.interactive:
        sys.exit("a detached job must have a resolvable wake target (SPEC 6.5); "
                 "backend 'none' cannot wake anyone")
    H.validate_name(a.wake)
    _authz(f, getattr(a, "as_agent", ""), "run")
    if not backend.resolve(a.wake):
        sys.exit(f"wake target {a.wake!r} does not resolve in the harness; refusing to launch "
                 "a job nobody will hear from (I10)")
    job = f"j{int(time.time())}"
    reg = {"wake": a.wake, "cmd": " ".join(a.cmd_args), "label": a.label or "",
           "started": S.now_utc(),
           # #71: identity a fresh epoch can reconcile without the previous
           # conversation: which ticket this serves, when it is overdue
           "ticket": a.ticket or "",
           "deadline": int(time.time()) + int(a.deadline) if a.deadline else 0}
    S.atomic_write(f.runs_dir / f"{job}.wake", json.dumps(reg) + "\n")
    log = f.runs_dir / f"{job}.log"
    exitf = f.runs_dir / f"{job}.exit"
    codic = f.root / "bin" / "codic"
    wrapper = (f"{' '.join(H._shq(x) for x in a.cmd_args)} >{H._shq(str(log))} 2>&1; "
               f"echo $? >{H._shq(str(exitf))}; {H._shq(str(codic))} _wakeup {job} "
               f">>{H._shq(str(f.runs_dir / (job + '.wake.log')))} 2>&1")
    subprocess.Popen(["setsid", "sh", "-c", wrapper], start_new_session=True,
                     cwd=str(f.repo), stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(f"job {job} launched detached; wakes {a.wake}; log {log.relative_to(f.root)}")
    return 0


def cmd_wakeup(f: Codic, a) -> int:
    wf = f.runs_dir / f"{a.job}.wake"
    if not wf.exists():
        sys.exit(f"no wake registration for {a.job}")
    reg = json.loads(wf.read_text())
    code = 127
    exitf = f.runs_dir / f"{a.job}.exit"
    if exitf.exists():
        code = int(exitf.read_text().strip() or 127)
    result = {"exit": code, "finished": S.now_utc(), "wake": reg["wake"]}
    S.atomic_write(f.runs_dir / f"{a.job}.result", json.dumps(result) + "\n")
    line = (f"job {a.job} {reg.get('label') or reg['cmd'][:60]} finished exit={code}; "
            f"evidence {f.runs_dir.name}/{a.job}.log")
    try:
        sfx = deliver_wake(f, H.get(f), reg["wake"], line)
        # #86: delivery gets its own marker. The result is the durable
        # record; the marker says the notification landed. No marker =
        # finished-but-unacknowledged, surfaced at boot and on the board.
        # deliver_wake raises SystemExit when the pane cannot be reached,
        # so the marker is written only on real delivery.
        (f.runs_dir / f"{a.job}.delivered").write_text(S.now_utc() + "\n")
        print(f"woke {reg['wake']}: {line}" + sfx)
    except SystemExit as e:
        print(f"wake failed ({e}); result file stands — the agent reads it on boot (6.5)")
    return 0


def cmd_jobs(f: Codic, a) -> int:
    """#71: job records a fresh epoch can reconcile without the previous
    conversation: identity, ticket, age, exit, deadline. Completion already
    lands durable (6.5); this makes it attributable. A running job past its
    deadline wakes its watcher ONCE with the log tail.

    #106: delivery is not acknowledgment. `--ack <job>` records that an
    agent has read the result; the boot manifest lists finished jobs that
    lack the ack, so a wake lost with its recipient still reaches the
    successor. The durable result file stays the authority either way."""
    if getattr(a, "ack", ""):
        rf = f.runs_dir / f"{a.ack}.result"
        if not rf.exists():
            sys.exit(f"no finished result for job {a.ack}: nothing to acknowledge")
        (f.runs_dir / f"{a.ack}.ack").write_text(S.now_utc() + "\n")
        print(f"job {a.ack} acknowledged")
        return 0
    if not f.runs_dir.exists():
        print("(no jobs)")
        return 0
    now = time.time()
    for wf in sorted(f.runs_dir.glob("*.wake")):
        job = wf.stem
        try:
            reg = json.loads(wf.read_text() or "{}")
        except Exception:
            reg = {}
        tick = f" ticket={reg['ticket']}" if reg.get("ticket") else ""
        rf = f.runs_dir / f"{job}.result"
        if rf.exists():
            try:
                res = json.loads(rf.read_text())
            except Exception:
                res = {}
            ack = "" if (f.runs_dir / f"{job}.ack").exists() else \
                (" [wake undelivered]" if not (f.runs_dir / f"{job}.delivered").exists()
                 else " [unacknowledged]")
            print(f"{job} finished exit={res.get('exit', '?')} "
                  f"at {res.get('finished', '?')} wake={reg.get('wake', '?')}{tick}{ack}")
            continue
        line = (f"{job} running age {int(now - wf.stat().st_mtime)}s "
                f"wake={reg.get('wake', '?')} "
                f"{reg.get('label') or str(reg.get('cmd', ''))[:60]}{tick}")
        dl = int(reg.get("deadline") or 0)
        if dl and now > dl and reg.get("wake"):
            tail = ""
            logf = f.runs_dir / f"{job}.log"
            if logf.exists():
                tail = "; log: " + " / ".join(
                    logf.read_text(errors="replace").splitlines()[-5:])
            line += f" OVERDUE by {int(now - dl)}s{tail}"
            marker = f.runs_dir / f"{job}.deadline-woken"
            if not marker.exists():
                with S.state_lock(f, "jobs"):
                    if not marker.exists():  # re-test inside the lock: wake ONCE
                        try:
                            sfx = deliver_wake(f, H.get(f), reg["wake"],
                                               f"job {job} overdue by {int(now - dl)}s, "
                                               f"no result yet{tail}")
                            marker.write_text(S.now_utc() + "\n")
                            line += f"; watcher woken{sfx}"
                        except SystemExit as e:
                            line += f"; wake FAILED ({e})"
        print(line)
    return 0


# ------------------------------------------------------------- window ----
def cmd_window(f: Codic, a) -> int:
    """#79: admission to an exclusive resource is a command, not an echo.
    The governance check runs INSIDE admission (no check-to-use gap: the
    transiently-clean check followed by a red-pin execution is the
    incident), the slot is fenced (a retired epoch has no admission
    authority), and the marker binds holder + ticket + exact contract +
    governance revisions - the state the admission was granted against."""
    res = a.resource
    if a.action == "open":
        _freshness(f, a.as_agent)
        _authz(f, a.as_agent, "window")
        _fence(f, a.as_agent, "admit work to a device window")
        _integrity(f, "admit work to a device window")
        if not a.ticket:
            sys.exit("codic window open needs --ticket <id>: admission without a "
                     "bound contract is the heuristic this command replaces")
        p = _find_ticket(f, a.ticket)
        t = T.load(p)
        declared = str(t.get("resource") or "")
        if declared != res:
            sys.exit(f"ticket {t['id']} declares resource {declared!r}, not {res!r}: "
                     "admission binds the ticket's declared device")
        if p.parent.name not in ("doing", "held"):
            sys.exit(f"ticket {t['id']} is in {p.parent.name}; a window admits work in "
                     "flight (doing/held), not queued or finished contracts")
        r = subprocess.run([sys.executable, str(f.root / "bin" / "codic"), "check"],
                           capture_output=True, text=True, cwd=str(f.repo))
        if r.returncode != 0:
            reds = [ln for ln in (r.stdout + r.stderr).splitlines() if "FAIL" in ln]
            sys.exit("admission refused: the governance check is RED at the admission "
                     "moment (6.11):\n  " + "\n  ".join(reds)[:600])
        fm, _ = T.split(p)
        rev = S.state_rev(f)
        f.resources_dir.mkdir(parents=True, exist_ok=True)
        marker = f.resources_dir / f"{res}.open"
        bound = {"holder": a.holder or a.as_agent or "unknown", "ticket": str(t["id"]),
                 "contract-sha": T.contract_sha(fm), "opened": S.now_utc(),
                 "law": rev["law"], "ledger": rev["ledger"]}
        try:
            fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            sys.exit(f"{res}.open already exists ({marker.read_text().strip()[:80]}): "
                     "the device is held; close the window before admitting")
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(bound) + "\n")
        print(f"window {res}: admitted ticket {t['id']} for {bound['holder']}; bound "
              f"contract {bound['contract-sha'][:12]} at law {rev['law']}")
        return 0
    if a.action == "close":
        _freshness(f, a.as_agent)
        _authz(f, a.as_agent, "window")
        _fence(f, a.as_agent, "close a device window")
        marker = f.resources_dir / f"{res}.open"
        if not marker.exists():
            print(f"window {res}: already closed")
            return 0
        print(f"window {res}: closed (was {marker.read_text().strip()[:100]})")
        marker.unlink()
        return 0
    sys.exit(f"unknown window action {a.action}")


# ------------------------------------------------------------ harness ----
def cmd_harness(f: Codic, a) -> int:
    """#82: maintainer-facing audit of the install identity. Detection, not
    prevention: the fleet's own check compares tree to clone HEAD, and a
    determined fleet can move HEAD too - this command compares against the
    live upstream, which the fleet's repo cannot rewrite."""
    head = subprocess.run(["git", "-C", str(f.root), "rev-parse", "HEAD"],
                          capture_output=True, text=True)
    if head.returncode != 0:
        sys.exit("install tree is not a git clone; identity unverifiable (6.12)")
    drift = S.install_drift(f)
    print(f"install HEAD: {head.stdout.strip()}")
    anchor = f.gates_dir / "harness.toml"
    if anchor.exists():
        print(f"approved anchor: {anchor.read_text().strip() or '<none>'}")
    print("governance dirs: clean" if not drift[1]
          else f"drift: {', '.join(drift[1])}")
    url = subprocess.run(["git", "-C", str(f.root), "remote", "get-url", "origin"],
                         capture_output=True, text=True)
    print(f"origin: {url.stdout.strip() or '<none>'}")
    if a.remote:
        rem = subprocess.run(["git", "-C", str(f.root), "ls-remote", a.remote, "HEAD"],
                             capture_output=True, text=True)
        if rem.returncode != 0:
            sys.exit(f"cannot reach remote {a.remote!r}: {rem.stderr.strip()[:120]}")
        up = rem.stdout.split()[0]
        print(f"remote HEAD:  {up}")
        same = up == head.stdout.strip()
        print("identity: matches upstream" if same else
              "identity: DIVERGED from upstream - the fleet runs its own fork; "
              "merge or re-clone")
        return 0 if same and not drift[1] else 1
    print("next: `codic harness audit --remote origin` compares against live upstream")
    return 0 if not drift[1] else 1


# ------------------------------------------------------------- law audit ----
ENFORCE_CLASSES = ("mechanical", "review", "maintainer", "advisory", "none")


def cmd_law_audit(f: Codic, a) -> int:
    """#89: make enforcement relationships visible. state/gates/laws.toml
    maps each Law line to an enforcement class; judgment-dependent lines
    stay binding via the review class - nothing is auto-demoted. The audit
    reports unmapped lines and stale mechanism citations."""
    lines = S.law_lines(f)
    mapped = {}
    mp = f.gates_dir / "laws.toml"
    if mp.exists():
        mapped = tomllib.loads(mp.read_text())
    problems = []
    counts = {c: 0 for c in ENFORCE_CLASSES}
    rule_src = (f.root / "lib" / "codic" / "check.py").read_text(errors="replace")
    for ll in lines:
        cite = ll["cite"]
        if not ll.get("ok_shape"):
            continue
        entry = mapped.get(cite)
        if entry is None:
            problems.append(f"{cite}: no enforcement mapping - classify it "
                            "(mechanical|review|maintainer|advisory|none) in state/gates/laws.toml")
            continue
        cls = entry.get("class", "")
        if cls not in ENFORCE_CLASSES:
            problems.append(f"{cite}: unknown class {cls!r} (known: {', '.join(ENFORCE_CLASSES)})")
            continue
        counts[cls] += 1
        if cls == "mechanical":
            rule = str(entry.get("rule", ""))
            if not rule:
                problems.append(f"{cite}: mechanical class requires rule = \"I<n>\"")
            elif f'"{rule}"' not in rule_src:
                problems.append(f"{cite}: cites {rule} which no longer exists in check - "
                                "the Law is enforced by nothing")
        elif cls == "review":
            if not str(entry.get("mechanism", "")).strip():
                problems.append(f"{cite}: review class must name its mechanism "
                                "(e.g. verdict ladder, I19 reject cap)")
    unmapped_extra = sorted(set(mapped) - {ll["cite"] for ll in lines if ll.get("ok_shape")})
    for cite in unmapped_extra:
        problems.append(f"{cite}: mapping exists but the Law line is gone; drop the entry")
    print(f"law audit: {sum(counts.values())} mapped "
          + ", ".join(f"{c}={counts[c]}" for c in ENFORCE_CLASSES if counts[c]))
    for p in problems:
        print(f"  AUDIT {p}")
    if not problems and lines:
        print("law audit: every line classified, every mechanism exists")
    return 1 if problems else 0


# ------------------------------------------------------------ config ----
def cmd_config(f: Codic, a) -> int:
    print(json.dumps(f.cfg, indent=1))
    print(f"\nroot:   {f.root}\nrepo:   {f.repo}\nstate:  {f.state}\nscenarios: {f.scenarios}")
    return 0


# ---------------------------------------------------------- parser ----
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="codic", description="codic harness: state layer for agent-built software")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="scaffold state, config, gitignore wiring")
    s.add_argument("--backend", choices=("herdr", "tmux", "none"))
    s.add_argument("--agent", help="default coding agent (omp, claude, codex, opencode, ...)")
    s.add_argument("--force", action="store_true")
    s.add_argument("--no-agents-md", action="store_true", help="do not touch AGENTS.md/CLAUDE.md")

    bp = sub.add_parser("board", help="regenerate BOARD.md + Census")
    bp.add_argument("--as", dest="as_agent", default="", metavar="AGENT",
                    help="reading slot; an expired epoch gets the rotate directive (6.9)")
    sub.add_parser("check", help="enforce invariants I1-I24")
    sub.add_parser("status", help="roster, resources, jobs")
    s = sub.add_parser("sweep", help="claimed work: report landed? silent slots: what they are saying")
    s.add_argument("--lines", type=int, default=12, help="pane tail lines for unreported slots")

    s = sub.add_parser("launch", help="start a named agent per config")
    s.add_argument("role")
    s.add_argument("--name")
    s.add_argument("--mode", choices=("pane", "tab", "window", "workspace"))
    s.add_argument("--dir", help="working directory (default: repo root)")
    s.add_argument("--force", action="store_true",
                   help="launch past the role's configured count (human override; "
                        "check still fails the over-cap roster, I17)")

    s = sub.add_parser("stop", help="close an agent codic launched")
    s.add_argument("name")
    s = sub.add_parser("forget", help="drop a stale roster entry")
    s.add_argument("name")

    s = sub.add_parser("prompt", help="dispatch to a named agent (names only, R2)")
    s.add_argument("name")
    s.add_argument("text")
    s.add_argument("--no-wait", action="store_true")
    s.add_argument("--timeout", type=int, default=120000)

    s = sub.add_parser("read", help="read a named agent's recent output")
    s.add_argument("name")
    s.add_argument("--lines", type=int, default=120)

    s = sub.add_parser("ledger", help="append a ledger entry")
    s.add_argument("--role", default="orchestrator")
    s.add_argument("--title", required=True)
    s.add_argument("--body", default="")
    s.add_argument("--supersedes")

    s = sub.add_parser("law", help="append a law line with shape enforcement; audit maps enforcement")
    s.add_argument("action", choices=("add", "audit"))
    s.add_argument("--owner", choices=("maintainer", "orchestrator"),
                   help="required for add")
    s.add_argument("--cite", help="required for add")
    s.add_argument("--text", default="", help="required for add")
    s.add_argument("--force", action="store_true")

    s = sub.add_parser("ticket", help="ticket lifecycle helpers")
    s.add_argument("action", choices=("new", "move", "show"))
    s.add_argument("--as", dest="as_agent", default="", metavar="AGENT",
                   help="acting slot; a retired epoch is fenced from new/move (6.9)")
    s.add_argument("id", nargs="?", default="")
    s.add_argument("state", nargs="?", default="")
    s.add_argument("--role")
    s.add_argument("--title")
    s.add_argument("--question")
    s.add_argument("--worktree")
    s.add_argument("--engine")
    s.add_argument("--resource")
    s.add_argument("--file", action="append")
    s.add_argument("--accept", action="append")
    s.add_argument("--blocked-by")
    s.add_argument("--parent", default="", metavar="ID",
                   help="lineage root for the inherited burn budget (6.13)")
    s.add_argument("--scenario", action="append")
    s.add_argument("--defer", action="append",
                   help="path this ticket deliberately leaves to another ticket; "
                        "annotate '(since YYYY-MM-DD: unblock condition)'")
    s.add_argument("--body")
    s.add_argument("--note")

    s = sub.add_parser("gate", help="frozen gates: pin, check, run, triage")
    s.add_argument("action", choices=("pin", "check", "run", "triage"))
    s.add_argument("path_or_name", nargs="?", default="")
    s.add_argument("--name")
    s.add_argument("--against", default="", metavar="DEFECT",
                   help="pin only after the gate is shown RED against this defect "
                        "patch on a throwaway copy (#38)")
    s.add_argument("--scope", action="append", default=[], metavar="GLOB",
                   help="files this gate watches (fnmatch glob, repeatable); "
                        "triage uses it to tell in-scope reds from flaky ones (#40)")
    s.add_argument("--provisional", action="store_true")

    s = sub.add_parser("scenario", help="holdout scenarios")
    s.add_argument("action", choices=("new", "retire", "list"))
    s.add_argument("id", nargs="?", default="")
    s.add_argument("--title")
    s.add_argument("--predicate")
    s.add_argument("--predicate-file")
    s.add_argument("--designated")
    s.add_argument("--reason")

    s = sub.add_parser("dispatch", help="generate a dispatch from ticket frontmatter (6.6)")
    s.add_argument("id")
    s.add_argument("--as", dest="as_agent", default="", metavar="AGENT",
                   help="dispatching slot; a retired epoch is fenced (6.9)")
    s.add_argument("--delta", default="first dispatch")
    s.add_argument("--budget", default="default model, no extra slots")
    s.add_argument("--send", help="also prompt this agent name")
    s.add_argument("--fresh", action="store_true",
                   help="with --send: stop the slot if live, relaunch it fresh, then send "
                        "(one ticket per session, 6.1)")
    s.add_argument("--force", action="store_true",
                   help="with --send: dispatch anyway when the slot's boot already "
                        "reported another ticket (#28); the stamp-time refusal still stands")
    s.add_argument("--no-watch", action="store_true", help="do not arm the silence watchdog")

    s = sub.add_parser("report", help="worker completion report: wakes the orchestrator, disarms the watchdog")
    s.add_argument("id", help="ticket id")
    s.add_argument("status", choices=("done", "blocked"))
    s.add_argument("line", help="one-line summary, with the evidence path")
    s.add_argument("--as", dest="as_agent", required=True, metavar="AGENT", help="your slot name")
    s.add_argument("--wake", default="", help="who to wake (default: [watchdog] wake or the orchestrator)")

    s = sub.add_parser("verdict", help="machine-written reviewer verdict with commit and contract pin (I7/I14)")
    s.add_argument("id", help="ticket id")
    s.add_argument("status", choices=("accept", "reject"))
    s.add_argument("--commit", required=True, help="exact sha reviewed (I14)")
    s.add_argument("--model", default="", help="model the review ran on (I15)")
    s.add_argument("--note", default="", help="verdict prose")
    s.add_argument("--evidence", choices=("said", "pointed", "walked", "ran", "reproduced"),
                   default="walked",
                   help="how far the review walked (pstack ladder): said, pointed, "
                        "walked (read the diff, default), ran (acceptance checks run), "
                        "reproduced (end to end)")
    s.add_argument("--advance", default="", metavar="N",
                   help="this accept advances objective N (1-based in STATE.md ## Objectives); "
                        "the verdict becomes the event's provenance (6.15)")
    s.add_argument("--as", dest="as_agent", default="", metavar="AGENT", help="reviewing slot")

    s = sub.add_parser("trail", help="per-ticket decision trail: append a row, or print the live chain")
    s.add_argument("ticket")
    s.add_argument("decision", nargs="?", default="", help="the decision row to append (omit to print)")
    s.add_argument("--replaces", type=int, default=0, metavar="ROW",
                   help="supersede row N; the old row stays in the file")

    s = sub.add_parser("ask", help="queue a human decision (6.8): question, options, recommendation")
    s.add_argument("ticket")
    s.add_argument("question")
    s.add_argument("--option", action="append", default=[], metavar="OPTION")
    s.add_argument("--recommend", default="", metavar="OPTION")
    s.add_argument("--topic", default="", help="recurrence group (default: question prefix)")
    s.add_argument("--as", dest="as_agent", default="", metavar="AGENT")

    s = sub.add_parser("answer", help="answer an open ask; the decider is the human")
    s.add_argument("ask", help="ask file stem (or its unique ticket suffix)")
    s.add_argument("decision")
    s.add_argument("--as", dest="as_agent", default="", metavar="AGENT",
                   help="answering slot; a retired epoch is fenced (6.9)")

    s = sub.add_parser("asks", help="decision-queue stats: recurrence and overrides per topic")
    s.add_argument("--since", default="", help="ISO timestamp prefix, e.g. 2026-11")

    s = sub.add_parser("merge", help="serialized landing of reviewed worktrees (SPEC 6.7)")
    s.add_argument("action", choices=("next", "status"))
    s.add_argument("--as", dest="as_agent", default="", metavar="AGENT",
                   help="merging slot; a retired epoch is fenced (6.9)")
    s.add_argument("--force", action="store_true", help="take over a held merge lock")

    s = sub.add_parser("run", help="detached job with wake registration (6.5)")
    s.add_argument("--wake", required=True)
    s.add_argument("--as", dest="as_agent", default="", metavar="AGENT",
                   help="launching slot; role authority gates the job (6.14)")
    s.add_argument("--label")
    s.add_argument("--ticket", default="", metavar="ID",
                   help="ticket this job serves; recorded on the job for cross-epoch reconciliation (6.5)")
    s.add_argument("--deadline", type=int, default=0, metavar="SECS",
                   help="wake the watcher with a log tail if the job has no result after SECS (6.5)")
    s.add_argument("cmd_args", nargs=argparse.REMAINDER)


    s = sub.add_parser("jobs", help="detached job records: exit, age, ticket, deadline (6.5)")
    s.add_argument("--ack", default="", metavar="JOB",
                   help="record that the result of JOB has been read (6.5); "
                        "delivery alone is not acknowledgment")

    s = sub.add_parser("watch", help="watchdog: wake the watcher if an agent goes silent")
    s.add_argument("action", choices=("arm", "cancel", "list"))
    s.add_argument("id_or_agent", nargs="?", default="")
    s.add_argument("--after", type=int, default=0, help="seconds (default: [watchdog] after_secs)")
    s.add_argument("--why", help="what you are waiting on (ticket id, question)")
    s.add_argument("--wake", help="who to wake (default: [watchdog] wake or the orchestrator)")

    s = sub.add_parser("_watchfire", help=argparse.SUPPRESS)
    s.add_argument("id")

    s = sub.add_parser("_wakeup", help=argparse.SUPPRESS)
    s.add_argument("job")

    s = sub.add_parser("epoch", help="bounded orchestration epochs: status, rotate (6.9)")
    s.add_argument("action", choices=("status", "rotate"))
    s.add_argument("slot", nargs="?", default="", help="slot to rotate (default: orchestrator)")

    s = sub.add_parser("_epochswap", help=argparse.SUPPRESS)
    s.add_argument("slot")

    s = sub.add_parser("harness", help="install identity audit (6.12)")
    s.add_argument("action", choices=("audit",))
    s.add_argument("--remote", default="", metavar="NAME",
                   help="compare install HEAD against this remote's live HEAD")

    s = sub.add_parser("window", help="exclusive-resource admission bound to contract and governance (6.11)")
    s.add_argument("action", choices=("open", "close"))
    s.add_argument("resource")
    s.add_argument("--ticket", default="", metavar="ID")
    s.add_argument("--holder", default="", metavar="WHO")
    s.add_argument("--as", dest="as_agent", default="", metavar="AGENT",
                   help="admitting slot; a retired epoch is fenced (6.9)")

    s = sub.add_parser("config", help="print resolved config")
    return p


def cmd_gate_dispatch(f: Codic, a) -> int:
    a.name = a.path_or_name if a.action in ("run", "triage") else a.name
    a.path = a.path_or_name if a.action == "pin" else ""
    return cmd_gate(f, a)


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    f = Codic()
    if args.cmd == "ticket" and args.action in ("move", "show") and not args.id:
        sys.exit(f"codic ticket {args.action} needs a ticket id")
    if args.cmd == "scenario" and args.action == "new" and not (args.title and (args.predicate or args.predicate_file)):
        sys.exit("codic scenario new needs --title and --predicate or --predicate-file")
    if args.cmd == "ticket" and args.action == "new":
        missing = [x for x in ("id", "role", "title", "question") if not getattr(args, x)]
        if missing:
            sys.exit(f"codic ticket new missing: {', '.join('--' + m.replace('_', '-') for m in missing)}")
    if args.cmd == "run":
        args.cmd_args = [c for c in args.cmd_args if c != "--"]
        if not args.cmd_args:
            sys.exit("codic run needs a command after --")
    handlers = {
        "init": cmd_init, "board": cmd_board, "check": cmd_check, "status": cmd_status,
        "sweep": cmd_sweep,
        "launch": cmd_launch, "stop": cmd_stop, "forget": cmd_forget,
        "prompt": cmd_prompt, "read": cmd_read, "ledger": cmd_ledger, "law": cmd_law,
        "ticket": cmd_ticket, "gate": cmd_gate_dispatch, "scenario": cmd_scenario,
        "dispatch": cmd_dispatch, "run": cmd_run, "watch": cmd_watch, "report": cmd_report,
        "verdict": cmd_verdict, "trail": cmd_trail,
        "ask": cmd_ask, "answer": cmd_answer, "asks": cmd_asks,
        "epoch": cmd_epoch, "_epochswap": cmd_epochswap, "jobs": cmd_jobs,
        "window": cmd_window, "harness": cmd_harness,
        "merge": cmd_merge,
        "_watchfire": cmd_watchfire, "_wakeup": cmd_wakeup, "config": cmd_config,
    }
    return handlers[args.cmd](f, args)
