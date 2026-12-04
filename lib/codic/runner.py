"""codic.runner — the lightweight autonomous runner (M1/M2).

A foreground, restart-safe supervisor loop. It is NOT a system daemon, network
service, or database: it is a process the maintainer starts (`codic run`) and
can stop at any time. Each tick takes the single-writer lock only for the
controller transactions it needs, then releases it, so CLI commands and workers
interleave under the same lock. There is exactly one controller implementation
shared by the CLI, the runner, and the workers.

A tick does:
  1. reconcile  — classify external sessions, expire dead leases, release slots
                  of dead review/approval workers, quarantine uncertain ownership.
  2. schedule   — claim dependency-ready tickets (ranked by how much they
                  unblock) and launch a worker for each. The claim reserves a
                  fungible pool slot + resources atomically and pins the model.
  3. dispatch   — launch an independent reviewer for each review_ready ticket,
                  reserving a slot and selecting a model of a different family.

Workers are separate processes that call the CLI; the runner never holds the
lock while they run. Killing and restarting the runner reconciles: usage is
recomputed from the durable reservation ledger, so it never double-launches or
leaks capacity, and never trusts a stray session.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

from datetime import datetime, timedelta, timezone

from . import blockers, eligibility, laws, objectives as obj_mod
from .backend import BackendError
from .capacity import usage_from
from .controller import Controller, Rejection, _fmt, _parse
from .fs import now_utc, sha256_bytes
from .intents import Intents
from .merge import GitMergeBackend, MockMergeBackend
from .reconciler import reconcile
from .supervisor import Supervisor


def _plus(seconds: int) -> str:
    return _fmt(_parse(now_utc()) + timedelta(seconds=int(seconds)))

IMPL = {"role": "implementer", "id": "runner"}
REV = {"role": "reviewer", "id": "runner"}
APP = {"role": "approver", "id": "runner"}
MERGE = {"role": "controller", "id": "runner"}
RES = {"role": "supervisor", "id": "runner"}
INTEG = {"role": "integrator", "id": "runner"}
CONT = {"role": "controller", "id": "runner"}


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def _slug(tid: str) -> str:
    """A Herdr-safe name fragment for a ticket id (names are [a-z][a-z0-9_-]*).
    Numeric ids are unchanged, so existing behaviour is preserved."""
    import re
    s = re.sub(r"[^a-z0-9_-]", "-", str(tid).lower()).strip("-")
    return (s or "t")[:20]


class Runner:
    def __init__(self, c: Controller, backend, *, control: str = "", cwd: str = "",
                 max_workers: int = 3, bin_path: str = "", merge_backend=None,
                 supervisor=None):
        self.c = c
        self.backend = backend
        self.intents = Intents(c.f.intents_dir)
        self.control = control
        self.cwd = cwd or str(c.f.root)
        self.max_workers = max_workers   # fallback global when no capacity file
        self.bin = bin_path or str(Path(__file__).resolve().parents[2] / "bin" / "codic")
        self.merge = merge_backend or MockMergeBackend(c.f.sessions_dir / "refs")
        self.sup = supervisor or Supervisor(c.f.state / "supervisors")
        self.target = c.capacity.integration_branch
        # Real vs simulated execution is decided by the backend, never guessed
        # per worker: herdr panes run real agents; the mock backend runs mocks.
        self.execution = "real" if getattr(backend, "name", "") == "herdr" else "mock"
        # Native Herdr agents (visible, named) when the backend provides them.
        self.agents = getattr(backend, "agents", None) if self.execution == "real" else None
        if self.execution == "real":
            # agent_worker prompt builders read these; bind them for in-process use.
            os.environ.setdefault("CODIC_ROOT", str(c.f.root))
            os.environ.setdefault("CODIC_BIN", str(self.bin))

    def tick(self, *, now: str | None = None) -> dict:
        try:
            self.c.reload_config()   # live config: applies to new work only
        except Exception:  # noqa: BLE001 - a bad edit keeps the last good config
            pass
        report = reconcile(self.c, self.backend, now=now, supervisor=self.sup)
        report["finalized"] = self._finalize_agents()
        report["acceptance"] = self._acceptance()
        report["scheduled"] = self._schedule()
        report["resources"] = self._resources()
        report["reviewed"] = self._dispatch_reviews()
        report["approved"] = self._dispatch_approvals()
        report["merged"] = self._merge()
        report["planned"] = self._plan()
        report["decisions"] = self._sync_decisions()
        return report

    def run(self, *, interval: float = 1.0, max_ticks: int = 0) -> None:
        if self.agents is not None:
            # Resolve our workspace BEFORE the first reconcile. An unresolved
            # workspace must never become an unscoped sweep of the session.
            try:
                self.agents.ensure_workspace(str(self.c.f.repo))
            except Exception:  # noqa: BLE001
                pass
        ticks = 0
        while True:
            self.tick()
            ticks += 1
            if max_ticks and ticks >= max_ticks:
                return
            time.sleep(interval)

    # -- milestone/project acceptance gates --------------------------------
    def _spec_for(self, obj) -> str:
        raw = obj.spec or str(self.c.f.spec_path)
        p = Path(raw)
        if p.is_absolute():
            return str(p)
        for base in (self.c.f.repo, self.c.f.root):
            if (base / p).exists():
                return str(base / p)
        return str(self.c.f.repo / p)

    def _acceptance(self) -> list[str]:
        """Create at most one gate per objective boundary. The controller owns
        creation; a temporary integrator only judges the gate once scheduled."""
        state = self.c.state()
        declared = obj_mod.load(self.c.f.objectives_path)
        if not declared:
            return []
        report = {p["id"]: p for p in obj_mod.report(state, declared)}
        created: list[str] = []
        for obj in declared:
            prog = report.get(obj.id)
            if not prog or not prog.get("ready"):
                continue
            cand = obj_mod.gate_candidate(state, obj, prog)
            if cand is None:
                continue
            try:
                self.c.add_ticket(
                    f"gate-{cand['id']}", cand["id"],
                    title=f"Accept objective {obj.id}",
                    role=cand["role"],
                    question=(f"Does the integrated product satisfy objective "
                              f"{obj.id} ({obj.title or obj.id})?"),
                    acceptance=("Independent acceptance at one commit: the "
                                "configured commands pass and the integration "
                                "review finds no unaddressed cohesion gap."),
                    files=[], deps=cand["deps"], priority=None, actor=CONT,
                    objective=obj.id, kind="acceptance",
                    gate_for=obj.id, scope_digest=cand["scope_digest"],
                    spec=self._spec_for(obj), commands=cand["commands"],
                    attempt=cand["attempt"], acceptance_timeout=0)
                created.append(cand["id"])
            except Rejection:
                continue    # e.g. no integrator role; blockers surface it
        return created

    def _acceptance_evidence(self, t, cwd: str, epoch: int | None = None) -> tuple[str, str, bool]:
        """Run the objective's pinned commands in the integrated repository.
        The agent judges this output; it does not get to fabricate the commands."""
        commands = [str(c) for c in (t.contract.get("commands") or [])]
        timeout = int(t.contract.get("acceptance_timeout") or 300)
        head_cp = subprocess.run(["git", "-C", cwd, "rev-parse", "HEAD"],
                                 capture_output=True, text=True)
        head = head_cp.stdout.strip() if head_cp.returncode == 0 else ""
        lines = [f"# Acceptance evidence for {t.id}",
                 f"objective: {t.contract.get('gate_for', '')}",
                 f"commit: {head or '(no git HEAD)'}", ""]
        ok = bool(commands)
        env = dict(os.environ)
        env.update({"CODIC_ROOT": str(self.c.f.root),
                    "CODIC_EXECUTION": self.execution})
        for cmd in commands:
            lines.append(f"$ {cmd}")
            try:
                cp = subprocess.run(["bash", "-lc", cmd], cwd=cwd, env=env,
                                    capture_output=True, text=True, timeout=timeout)
                rc = cp.returncode
                out = (cp.stdout or "")[-20000:]
                err = (cp.stderr or "")[-8000:]
            except subprocess.TimeoutExpired:
                rc, out, err = 124, "", f"timed out after {timeout}s"
            except OSError as e:  # noqa: BLE001
                rc, out, err = 127, "", f"cannot run command: {e}"
            ok = ok and rc == 0
            lines += [f"exit: {rc}"]
            if out:
                lines += ["stdout:", out]
            if err:
                lines += ["stderr:", err]
            lines.append("")
        path = self.c.f.state / "acceptance" / f"{_slug(t.id)}-e{epoch or t.lease_epoch}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines))
        return str(path), head, ok

    # -- schedule: claim + launch implementers ----------------------------
    def _schedule(self) -> list[str]:
        if self.execution == "real" and self.agents is not None:
            return self._schedule_native()
        state = self.c.state()
        if state.admission != "running":
            return []
        cap = self.c.capacity
        ready = eligibility.claimable(state)
        if not cap.enabled:
            implementing = sum(1 for r in state.reservations.values()
                               if r.get("kind") == "implement")
            ready = ready[:max(0, self.max_workers - implementing)]
        launched = []
        for t in ready:
            attempt = t.attempts + 1
            slug = _slug(t.id)
            is_window = str(t.contract.get("kind", "")) == "validation"
            is_acceptance = str(t.contract.get("kind", "")) == "acceptance"
            session = (f"win-{slug}-a{attempt}" if is_window
                       else (f"gate-{slug}-a{attempt}" if is_acceptance
                             else f"w-{slug}-a{attempt}"))
            try:
                out = self.c.claim(f"claim-{t.id}-a{attempt}", t.id, worker=f"w-{slug}",
                                   actor=IMPL, session=session)
            except Rejection:
                continue   # capacity/eligibility/law: try the next ticket
            if out.deduped:
                continue
            if is_acceptance:
                epoch = int(out.result.get("lease_epoch") or t.lease_epoch)
                ev_path, head, ok = self._acceptance_evidence(t, str(self.c.f.repo), epoch)
                try:
                    text = Path(ev_path).read_text(errors="replace")
                    self.c.acceptance_evidence(
                        f"aev-{t.id}-{attempt}", t.id, worker=f"w-{slug}",
                        lease_epoch=epoch, commit=head, evidence=text, ok=ok,
                        actor=CONT)
                except (OSError, Rejection):
                    try:
                        self.c.attempt_fail(f"af-{t.id}-{attempt}", t.id,
                                            worker=f"w-{slug}", lease_epoch=epoch,
                                            reason="acceptance evidence record failed",
                                            actor=IMPL)
                    except Rejection:
                        pass
                    continue
                env = self._env(
                    t.id, ticket_extra={
                        "CODIC_EPOCH": str(epoch), "CODIC_WORKER": f"w-{slug}",
                        "CODIC_ACCEPTANCE": "1",
                        "CODIC_ACCEPTANCE_EVIDENCE": ev_path,
                        "CODIC_ACCEPTANCE_OK": "1" if ok else "0",
                        "CODIC_GATE_FOR": str(t.contract.get("gate_for", "")),
                        "CODIC_SPEC": str(t.contract.get("spec", "")),
                        "CODIC_COMMIT": head},
                    model=out.result.get("model"))
                cmd = [sys.executable, self.bin, "worker"]
                self.intents.record(f"launch-{t.id}-{attempt}", kind="acceptance",
                                    ticket=t.id, session=session, cmd=cmd, cwd=str(self.c.f.repo),
                                    env=env, lease_epoch=epoch)
                if self._launch(session, cmd, env):
                    launched.append(t.id)
                continue
            if is_window:
                self.intents.record(
                    f"window-{t.id}-{attempt}", kind="window", ticket=t.id,
                    session=session, cmd=[], cwd=str(self.c.f.repo),
                    env={"worker": f"w-{slug}", "commit": self._head(),
                         "epoch": str(out.result["lease_epoch"]),
                         "workload": out.result.get("workload", ""),
                         "workload_timeout": out.result.get("workload_timeout", 0),
                         "drains": out.result.get("drains", [])},
                    lease_epoch=out.result["lease_epoch"])
                launched.append(t.id)
                continue
            env = self._env(t.id, ticket_extra={"CODIC_EPOCH": str(out.result["lease_epoch"]),
                                                "CODIC_WORKER": f"w-{slug}"},
                            model=out.result.get("model"))
            cmd = [sys.executable, self.bin, "worker"]
            self.intents.record(f"launch-{t.id}-{attempt}", kind="worker", ticket=t.id,
                                session=session, cmd=cmd, cwd=self.cwd, env=env,
                                lease_epoch=out.result["lease_epoch"])
            # If the ticket needs a resource with pre-execution hooks, the
            # worker waits until that resource is ready (driven by _resources);
            # otherwise launch immediately.
            res = out.result.get("resources") or []
            needs_pre = any(self.c.capacity.resource_hooks(r).get("pre_exec") for r in res)
            if needs_pre:
                continue
            if self._launch(session, cmd, env):
                launched.append(t.id)
        return launched

    # -- native Herdr agents (visible, named) ----------------------------
    def _laws_text(self) -> str:
        d = self.c.f.laws_dir
        if not d.exists():
            return ""
        return "\n\n".join(p.read_text() for p in sorted(d.glob("*.md")))

    def _worker_resources(self, role: str, model: str | None) -> list[str]:
        cap = self.c.capacity
        out = list(cap.role_resources(role))
        if model:
            for r in cap.model_resources(model):
                if r not in out:
                    out.append(r)
        return out

    def _evidence_text(self, t) -> str:
        if not t.evidence:
            return ""
        try:
            return (self.c.f.evidence_dir / t.evidence).read_text(errors="replace")
        except OSError:
            return ""

    def _head(self) -> str:
        cp = subprocess.run(["git", "-C", str(self.c.f.repo), "rev-parse", "HEAD"],
                            capture_output=True, text=True)
        return cp.stdout.strip() if cp.returncode == 0 else ""

    def _write_agent_model(self, cwd, model: str) -> None:
        """Give the interactive agent its role model via a per-clone config,
        removed before the controller commits."""
        real = self.c.capacity.agent_model(model)
        if real:
            (Path(cwd) / "opencode.json").write_text(json.dumps({"model": real}))

    def _schedule_native(self) -> list[str]:
        from . import agent_worker, worktree
        state = self.c.state()
        if state.admission != "running":
            return []
        cap = self.c.capacity
        launched: list[str] = []
        for t in eligibility.claimable(state):
            attempt = t.attempts + 1
            slug = _slug(t.id)
            is_window = str(t.contract.get("kind", "")) == "validation"
            is_acceptance = str(t.contract.get("kind", "")) == "acceptance"
            session = (f"win-{slug}-a{attempt}" if is_window
                       else (f"gate-{slug}-a{attempt}" if is_acceptance
                             else f"impl-{slug}-a{attempt}"))[:32]
            try:
                out = self.c.claim(f"claim-{t.id}-a{attempt}", t.id, worker=f"w-{slug}",
                                   actor=IMPL, session=session)
            except Rejection:
                continue
            if out.deduped:
                continue
            epoch = out.result["lease_epoch"]
            if is_acceptance:
                agent = session
                model = out.result.get("model")
                try:
                    if not model:
                        raise RuntimeError("no model selected for an acceptance gate")
                    worktree.remove(self.c.f.repo, t.id, epoch)
                    clone = worktree.ensure(self.c.f.repo, t.id, epoch, self.target)
                    self._write_agent_model(clone, model)
                    ev_path, head, ok = self._acceptance_evidence(t, str(clone), epoch)
                    try:
                        raw_ev = Path(ev_path).read_text(errors="replace")
                        self.c.acceptance_evidence(
                            f"aev-{t.id}-{attempt}", t.id, worker=f"w-{slug}",
                            lease_epoch=epoch, commit=head, evidence=raw_ev,
                            ok=ok, actor=CONT)
                    except (OSError, Rejection) as e:
                        raise RuntimeError(f"acceptance evidence: {e}")
                    spec_path = str(t.contract.get("spec", ""))
                    try:
                        spec_text = Path(spec_path).read_text(errors="replace")
                    except OSError:
                        spec_text = ""
                    try:
                        evidence_text = Path(ev_path).read_text(errors="replace")
                    except OSError:
                        evidence_text = ""
                    kind = cap.agent_kind(model)
                    self.agents.start(agent, kind, str(clone),
                                      args=agent_worker.native_agent_args(cap, model))
                    self.agents.prompt(agent, agent_worker.acceptance_prompt(
                        t.id, t.projection(), spec_text, evidence_text, ok,
                        self._laws_text()))
                    if cap.coding_agent(kind).get("submit_enter"):
                        self.agents.press_enter(agent)
                except Exception as e:  # noqa: BLE001
                    try:
                        self.c.attempt_fail(f"af-{t.id}-{attempt}", t.id,
                                            worker=f"w-{slug}", lease_epoch=epoch,
                                            reason=f"acceptance launch: {e}", actor=IMPL)
                    except Rejection:
                        pass
                    continue
                self.intents.record(
                    f"launch-{t.id}-{attempt}", kind="acceptance", ticket=t.id,
                    session=agent, cmd=[], cwd=str(clone),
                    env={"model": model, "commit": head, "worker": f"w-{slug}",
                         "evidence": ev_path, "spec": spec_path,
                         "ok": "1" if ok else "0",
                         "gate_for": str(t.contract.get("gate_for", ""))},
                    lease_epoch=epoch)
                launched.append(t.id)
                continue
            if is_window:
                # A validation window has no agent: the detached supervisor runs
                # the contract's workload under the resource lifecycle.
                self.intents.record(
                    f"window-{t.id}-{attempt}", kind="window", ticket=t.id,
                    session=session, cmd=[], cwd=str(self.c.f.repo),
                    env={"worker": f"w-{slug}", "commit": self._head(),
                         "epoch": str(epoch),
                         "workload": out.result.get("workload", ""),
                         "workload_timeout": out.result.get("workload_timeout", 0),
                         "drains": out.result.get("drains", [])},
                    lease_epoch=epoch)
                launched.append(t.id)
                continue
            agent = session
            model = out.result.get("model")
            try:
                if not model:
                    raise RuntimeError("no model selected for a real agent")
                # Fresh project directory per launch: opencode pins a project
                # to the model chosen on first use, so a reused clone keeps a
                # stale (often global) model even after opencode.json changes.
                worktree.remove(self.c.f.repo, t.id, epoch)
                clone = worktree.ensure(self.c.f.repo, t.id, epoch, self.target)
                self._write_agent_model(clone, model)
                kind = cap.agent_kind(model)
                self.agents.start(agent, kind, str(clone),
                                  args=agent_worker.native_agent_args(cap, model))
                self.agents.prompt(agent, agent_worker.implement_prompt(
                    t.id, t.projection(), self._laws_text()))
                if cap.coding_agent(kind).get("submit_enter"):
                    self.agents.press_enter(agent)
            except Exception as e:  # noqa: BLE001
                try:
                    self.c.attempt_fail(f"af-{t.id}-{attempt}", t.id, worker=f"w-{slug}",
                                        lease_epoch=epoch, reason=f"agent launch: {e}",
                                        actor=IMPL)
                except Rejection:
                    pass
                continue
            self.intents.record(f"launch-{t.id}-{attempt}", kind="worker", ticket=t.id,
                                session=agent, cmd=[], cwd=str(clone),
                                env={"model": model, "commit": ""}, lease_epoch=epoch)
            launched.append(t.id)
        return launched

    def _dispatch_reviews_native(self) -> list[str]:
        from . import agent_worker, worktree
        state = self.c.state()
        cap = self.c.capacity
        launched: list[str] = []
        candidates = [t for t in state.tickets.values()
                      if t.status == "review_ready" and t.commit]
        for t in eligibility.priority_order(state, candidates):
            c8 = t.commit[:8]
            agent = f"rev-{_slug(t.id)}-{_slug(c8)[:6]}"[:32]
            if self.agents.live(agent):
                continue
            differ = ({cap.family(t.model)}
                      if (cap.enabled and t.model and cap.strict_family_separation)
                      else set())
            model = cap.select_model("reviewer", usage_from(state), differ,
                                                 ledger=state.resource_ledger) if cap.enabled else None
            if cap.enabled and model is None:
                continue
            try:
                self.c.worker_start(f"wstart-{agent}", agent, role="reviewer",
                                    ticket=t.id, kind="review", model=model,
                                    resources=self._worker_resources("reviewer", model),
                                    actor=REV)
            except Rejection:
                continue
            clone = worktree.path_for(self.c.f.repo, t.id, t.lease_epoch)
            cwd = clone if (clone / ".git").exists() else self.c.f.repo
            try:
                worktree.cleanup(worktree.review_path(self.c.f.repo, agent))
                reviewdir = worktree.checkout_at(self.c.f.repo, agent, t.commit)
                self._write_agent_model(reviewdir, model)
            except Exception:  # noqa: BLE001
                reviewdir = cwd
            diff = ("" if str(t.contract.get("kind", "")) == "validation" else
                    subprocess.run(["git", "-C", str(self.c.f.repo), "show", t.commit],
                                   capture_output=True, text=True).stdout)
            try:
                self.agents.start(agent, cap.agent_kind(model), str(reviewdir),
                                  args=agent_worker.native_agent_args(cap, model))
                self.agents.prompt(agent, agent_worker.review_prompt(
                    t.id, t.projection(), t.commit, diff, self._laws_text(),
                    evidence=self._evidence_text(t)))
                if cap.coding_agent(cap.agent_kind(model)).get("submit_enter"):
                    self.agents.press_enter(agent)
            except Exception:  # noqa: BLE001
                worktree.cleanup(reviewdir)
                try:
                    self.c.worker_end(f"wend-{agent}", agent, actor=REV)
                except Rejection:
                    pass
                continue
            self.intents.record(f"review-{t.id}-{c8}", kind="review", ticket=t.id,
                                session=agent, cmd=[], cwd=str(reviewdir),
                                env={"model": model, "commit": t.commit},
                                lease_epoch=t.lease_epoch)
            launched.append(t.id)
        return launched

    def _dispatch_approvals_native(self) -> list[str]:
        from . import agent_worker, worktree
        state = self.c.state()
        cap = self.c.capacity
        launched: list[str] = []
        candidates = [t for t in state.tickets.values()
                      if t.status == "approval_ready" and t.commit]
        for t in eligibility.priority_order(state, candidates):
            c8 = t.commit[:8]
            agent = f"appr-{_slug(t.id)}-{_slug(c8)[:6]}"[:32]
            if self.agents.live(agent):
                continue
            differ = set()
            if (cap.enabled and cap.strict_family_separation
                    and str(t.contract.get("kind", "")) != "validation"):
                if t.impl_family:
                    differ.add(t.impl_family)
                if t.review.get("family"):
                    differ.add(t.review["family"])
            model = cap.select_model("approver", usage_from(state), differ,
                                                 ledger=state.resource_ledger) if cap.enabled else None
            if cap.enabled and model is None:
                continue
            try:
                self.c.worker_start(f"wstart-{agent}", agent, role="approver",
                                    ticket=t.id, kind="approve", model=model,
                                    resources=self._worker_resources("approver", model),
                                    actor=APP)
            except Rejection:
                continue
            clone = worktree.path_for(self.c.f.repo, t.id, t.lease_epoch)
            cwd = clone if (clone / ".git").exists() else self.c.f.repo
            try:
                worktree.cleanup(worktree.review_path(self.c.f.repo, agent))
                reviewdir = worktree.checkout_at(self.c.f.repo, agent, t.commit)
                self._write_agent_model(reviewdir, model)
            except Exception:  # noqa: BLE001
                reviewdir = cwd
            diff = ("" if str(t.contract.get("kind", "")) == "validation" else
                    subprocess.run(["git", "-C", str(self.c.f.repo), "show", t.commit],
                                   capture_output=True, text=True).stdout)
            try:
                self.agents.start(agent, cap.agent_kind(model), str(reviewdir),
                                  args=agent_worker.native_agent_args(cap, model))
                self.agents.prompt(agent, agent_worker.approve_prompt(
                    t.id, t.projection(), t.commit, diff, self._laws_text(),
                    evidence=self._evidence_text(t)))
                if cap.coding_agent(cap.agent_kind(model)).get("submit_enter"):
                    self.agents.press_enter(agent)
            except Exception:  # noqa: BLE001
                worktree.cleanup(reviewdir)
                try:
                    self.c.worker_end(f"wend-{agent}", agent, actor=APP)
                except Rejection:
                    pass
                continue
            self.intents.record(f"approve-{t.id}-{c8}", kind="approve", ticket=t.id,
                                session=agent, cmd=[], cwd=str(reviewdir),
                                env={"model": model, "commit": t.commit},
                                lease_epoch=t.lease_epoch)
            launched.append(t.id)
        return launched

    def _finalize_agents(self) -> list[str]:
        """Poll native agents; when one reports done (sentinel or DECISION), the
        controller finalizes the commit/verdict/approval and closes the agent."""
        if self.execution != "real" or self.agents is None:
            return []
        from . import agent_worker
        acts: list[str] = []
        for name, intent in list(self.intents.by_session().items()):
            kind = intent.get("kind")
            if kind not in ("worker", "review", "approve", "acceptance"):
                continue
            a = self.agents.get(name)
            status = a.get("agent_status") if a else "gone"
            if status not in ("idle", "done", "gone"):
                continue
            text = self.agents.read(name) if a else ""
            env = intent.get("env") or {}
            model = env.get("model", "")
            epoch = int(intent.get("lease_epoch") or 0)
            tid = str(intent.get("ticket") or "")
            clone = intent.get("cwd") or ""
            marker = (Path(clone) / ".codic") if clone else None
            if kind == "worker":
                done = (marker / "DONE") if marker else None
                if status != "done" and not (done and done.exists()):
                    continue
                if done and done.exists():
                    try:
                        text = done.read_text()
                    except OSError:
                        pass
                agent_worker.finalize_implement(
                    self.c.f.root, self.c.f.repo, self.bin, tid, epoch,
                    f"w-{_slug(tid)}", model, clone)
            elif kind == "review":
                dec = (marker / "decision") if marker else None
                if dec and dec.exists():
                    try:
                        text = dec.read_text()
                    except OSError:
                        pass
                elif status != "done":
                    continue
                if "DECISION:" not in text.upper():
                    continue
                agent_worker.finalize_review(self.c.f.root, self.bin, tid,
                                             env.get("commit", ""), f"r-{_slug(tid)}",
                                             model, text)
                try:
                    self.c.worker_end(f"wend-{name}", name, actor=REV)
                except Rejection:
                    pass
            elif kind == "approve":
                dec = (marker / "decision") if marker else None
                if dec and dec.exists():
                    try:
                        text = dec.read_text()
                    except OSError:
                        pass
                elif status != "done":
                    continue
                if "DECISION:" not in text.upper():
                    continue
                agent_worker.finalize_approve(self.c.f.root, self.bin, tid,
                                              env.get("commit", ""), f"a-{_slug(tid)}",
                                              model, text)
                try:
                    self.c.worker_end(f"wend-{name}", name, actor=APP)
                except Rejection:
                    pass
            elif kind == "acceptance":
                acc = (marker / "acceptance.json") if marker else None
                if not (acc and acc.exists()) and status != "done":
                    continue
                agent_worker.finalize_acceptance(
                    self.c.f.root, self.bin, tid, epoch,
                    env.get("worker", f"w-{_slug(tid)}"), env, clone)
                try:
                    self.c.worker_end(f"wend-{name}", name, actor=INTEG)
                except Rejection:
                    pass
            self.agents.stop(name)
            if kind in ("review", "approve") and "/.codic/state/reviews/" in str(clone):
                from . import worktree
                worktree.cleanup(clone)
            acts.append(name)
        return acts

    # -- resources: acquire, deferred launch, restore, release ------------
    def _resources(self) -> list[str]:
        from . import resources as res_mod
        c = self.c
        cap = c.capacity
        state = c.state()
        acts: list[str] = []
        by_sess = self.intents.by_session()

        # 1. bring reserved resources up. A validation window runs pre-exec,
        #    workload and restore in ONE detached supervisor; ordinary
        #    resources only run pre-exec hooks and defer the worker launch.
        for name, e in list(state.resource_ledger.items()):
            if e["phase"] != "free" or not e["holders"]:
                continue
            window = next((s for s in e["holders"]
                           if by_sess.get(s, {}).get("kind") == "window"), None)
            if window:
                intent = by_sess[window]
                env = intent.get("env") or {}
                drains = list(env.get("drains") or cap.resource_drains(name))
                ok, _why = res_mod.drains_clear(state.resource_ledger, drains)
                if not ok:
                    continue        # non-preemptive: wait for holders to finish
                hooks = cap.resource_hooks(name)
                if not (hooks.get("restore") or hooks.get("health")):
                    continue
                deadline = _plus(cap.resource_recovery_deadline(name))
                try:
                    c.resource_acquire(f"racq-{name}-{deadline}", name,
                                       session=window, deadline=deadline, actor=RES)
                    self.sup.launch_window(
                        window, pre=hooks.get("pre_exec") or [],
                        workload=str(env.get("workload", "")),
                        restore=hooks.get("restore") or [],
                        health=hooks.get("health") or [],
                        timeout=int(env.get("workload_timeout")
                                    or cap.resource_recovery_deadline(name)))
                    acts.append(f"window:{name}")
                except Rejection:
                    pass
                continue
            hooks = cap.resource_hooks(name).get("pre_exec") or []
            if not hooks:
                continue
            sup = f"sup-{name}-acq"
            deadline = _plus(cap.resource_recovery_deadline(name))
            try:
                c.resource_acquire(f"racq-{name}-{deadline}", name, session=sup,
                                   deadline=deadline, actor=RES)
                self.sup.launch(sup, hooks,
                                timeout=cap.resource_recovery_deadline(name))
                acts.append(f"acquire:{name}")
            except Rejection:
                pass

        # 2. launch workers deferred behind pre-exec readiness, highest
        #    effective priority first.
        waiting = [t for t in state.tickets.values()
                   if t.status == "implementing" and t.session]
        for t in eligibility.priority_order(state, waiting):
            if self.backend.live(t.session):
                continue
            intent = by_sess.get(t.session)
            if not intent or intent.get("kind") == "window":
                continue        # windows are driven by the supervisor, not a worker
            res = t.resources or []
            ready = all(state.resource_ledger.get(r, {}).get("phase") in
                        ("ready", "free") for r in res)
            needs_pre = any(cap.resource_hooks(r).get("pre_exec") for r in res)
            if needs_pre and not ready:
                continue
            if self._launch(t.session, intent["cmd"], intent.get("env") or {}):
                acts.append(f"launch:{t.id}")

        # 3. run restoration for draining resources that have no supervisor
        #    yet (the worker's completion put them here); free happens only
        #    after the reconciler verifies the restore/health hooks.
        for name, e in list(state.resource_ledger.items()):
            if e["phase"] == "draining" and not e.get("sup"):
                hooks = (cap.resource_hooks(name).get("restore") or []) + \
                        (cap.resource_hooks(name).get("health") or [])
                sup = f"sup-{name}-rel"
                deadline = _plus(cap.resource_recovery_deadline(name))
                try:
                    c.resource_restore(f"rrst-{name}-{deadline}", name, session=sup,
                                       deadline=deadline, actor=RES)
                    self.sup.launch(sup, hooks,
                                    timeout=cap.resource_recovery_deadline(name))
                    acts.append(f"restore:{name}")
                except Rejection:
                    pass
        return acts

    # -- dispatch: launch independent reviewers ---------------------------
    def _dispatch_reviews(self) -> list[str]:
        if self.execution == "real" and self.agents is not None:
            return self._dispatch_reviews_native()
        state = self.c.state()
        cap = self.c.capacity
        launched, held = [], []
        candidates = [t for t in state.tickets.values()
                      if t.status == "review_ready" and t.commit]
        for t in eligibility.priority_order(state, candidates):
            c8 = t.commit[:8]
            session = f"r-{_slug(t.id)}-{_slug(c8)}"
            if self.backend.live(session):
                continue
            differ = ({cap.family(t.model)}
                      if (cap.enabled and t.model and cap.strict_family_separation)
                      else set())
            model = cap.select_model("reviewer", usage_from(state), differ,
                                                 ledger=state.resource_ledger) if cap.enabled else None
            if cap.enabled and model is None:
                held.append(t.id)   # no independent reviewer capacity: hold
                continue
            try:
                self.c.worker_start(f"wstart-{session}", session, role="reviewer",
                                    ticket=t.id, kind="review", model=model,
                                    resources=self._worker_resources("reviewer", model),
                                    actor=REV)
            except Rejection:
                continue
            env = self._env(t.id, ticket_extra={"CODIC_COMMIT": t.commit,
                                                "CODIC_EPOCH": str(t.lease_epoch),
                                                "CODIC_REVIEWER": f"r-{_slug(t.id)}"}, model=model)
            cmd = [sys.executable, self.bin, "reviewer"]
            self.intents.record(f"review-{t.id}-{c8}", kind="review", ticket=t.id,
                                session=session, cmd=cmd, cwd=self.cwd, env=env)
            if self._launch(session, cmd, env):
                launched.append(t.id)
        self._held_reviews = held
        return launched

    # -- dispatch: launch independent approvers ---------------------------
    def _dispatch_approvals(self) -> list[str]:
        if self.execution == "real" and self.agents is not None:
            return self._dispatch_approvals_native()
        state = self.c.state()
        cap = self.c.capacity
        launched, held = [], []
        candidates = [t for t in state.tickets.values()
                      if t.status == "approval_ready" and t.commit]
        for t in eligibility.priority_order(state, candidates):
            c8 = t.commit[:8]
            session = f"a-{_slug(t.id)}-{_slug(c8)}"
            if self.backend.live(session):
                continue
            differ = set()
            if (cap.enabled and cap.strict_family_separation
                    and str(t.contract.get("kind", "")) != "validation"):
                if t.impl_family:
                    differ.add(t.impl_family)
                if t.review.get("family"):
                    differ.add(t.review["family"])
            model = cap.select_model("approver", usage_from(state), differ,
                                                 ledger=state.resource_ledger) if cap.enabled else None
            if cap.enabled and model is None:
                held.append(t.id)   # no independent approver capacity: hold
                continue
            try:
                self.c.worker_start(f"wstart-{session}", session, role="approver",
                                    ticket=t.id, kind="approve", model=model,
                                    resources=self._worker_resources("approver", model),
                                    actor=APP)
            except Rejection:
                continue
            env = self._env(t.id, ticket_extra={"CODIC_COMMIT": t.commit,
                                                "CODIC_EPOCH": str(t.lease_epoch),
                                                "CODIC_APPROVER": f"a-{_slug(t.id)}"}, model=model)
            cmd = [sys.executable, self.bin, "approver"]
            self.intents.record(f"approve-{t.id}-{c8}", kind="approve", ticket=t.id,
                                session=session, cmd=cmd, cwd=self.cwd, env=env)
            if self._launch(session, cmd, env):
                launched.append(t.id)
        self._held_approvals = held
        return launched

    # -- merge: serialize integration, verify before done -----------------
    def _merge(self) -> list[str]:
        state = self.c.state()
        merged = []
        # 1. move approved tickets into merging (re-checks the reviewed revision)
        approved = [t for t in state.tickets.values() if t.status == "merge_ready"]
        for t in eligibility.priority_order(state, approved):
            try:
                self.c.merge_start(f"ms-{t.id}-{t.commit[:8]}", t.id, actor=MERGE)
            except Rejection:
                continue
        # 2. integrate every merging ticket; verify against actual external state
        state = self.c.state()
        merging = [t for t in state.tickets.values()
                   if t.status == "merging" and t.commit]
        for t in eligibility.priority_order(state, merging):
            c8 = t.commit[:8]
            self.intents.record(f"merge-{t.id}-{c8}", kind="merge", ticket=t.id,
                                session=f"merge-{t.id}-{c8}", cmd=["merge", t.commit],
                                cwd=self.cwd, env={})
            viol = self._scope_violation(t)
            if viol:
                try:
                    self.c.merge_fail(f"mf-{t.id}-{c8}", t.id,
                                      reason=f"write-scope violation: {viol}",
                                      evidence=f"write-scope violation: {viol}",
                                      actor=MERGE)
                except Rejection:
                    pass
                continue
            if self.merge.contains(t.commit, self.target):
                # a prior attempt already landed it (crash after integrate):
                # reconcile to done from actual state, never re-merge blindly
                head = (self.merge.head(self.target)
                        if isinstance(self.merge, GitMergeBackend)
                        else f"merge-{t.commit}")
                self._complete(t.id, c8, head)
                self._cleanup_worktree(t)
                merged.append(t.id)
                continue
            if isinstance(self.merge, GitMergeBackend):
                res = None
                for _ in range(3):
                    res = self.merge.integrate_verified(
                        t.id, t.commit, self.target,
                        gates=self.c.capacity.integration_gates,
                        timeout=self.c.capacity.integration_timeout)
                    if not res.head_changed:
                        break
                if res is None:
                    continue
                if res.head_changed:
                    # re-evaluate against the new HEAD on the next tick
                    continue
                if res.ok and self.merge.contains(t.commit, self.target):
                    self._complete(t.id, c8, res.merge_commit)
                    self._cleanup_worktree(t)
                    merged.append(t.id)
                elif res.ok:
                    try:
                        self.c.merge_fail(
                            f"mf-{t.id}-{c8}", t.id,
                            reason="integration reported success but commit is not "
                                   "on the target branch",
                            evidence=res.evidence, actor=MERGE)
                    except Rejection:
                        pass
                else:
                    try:
                        self.c.merge_fail(f"mf-{t.id}-{c8}", t.id,
                                          reason=res.reason,
                                          evidence=res.evidence, actor=MERGE)
                    except Rejection:
                        pass
                continue
            res = self.merge.integrate(t.id, t.commit, self.target)
            if res.ok and self.merge.contains(t.commit, self.target):
                self._complete(t.id, c8, res.merge_commit)
                self._cleanup_worktree(t)
                merged.append(t.id)
            elif not res.ok:
                try:
                    self.c.merge_fail(f"mf-{t.id}-{c8}", t.id, reason=res.reason,
                                      evidence=res.evidence, actor=MERGE)
                except Rejection:
                    pass
        return merged

    def _complete(self, tid, c8, merge_commit) -> None:
        try:
            self.c.merge_complete(f"mc-{tid}-{c8}", tid, merge_commit=merge_commit, actor=MERGE)
        except Rejection:
            pass

    def _scope_violation(self, t) -> list[str]:
        """Changed paths in the commit outside the ticket's declared scope. Only
        real Git integration can verify this; the mock backend returns none."""
        from .merge import GitMergeBackend
        from . import worktree
        if str(t.contract.get("kind", "")) == "validation":
            return []       # a window's commit is its base, not a code change
        if not isinstance(self.merge, GitMergeBackend):
            return []
        return worktree.verify_scope(self.merge.repo, t.commit,
                                     list(t.contract.get("files", [])))

    def _cleanup_worktree(self, t) -> None:
        from .merge import GitMergeBackend
        from . import worktree
        if isinstance(self.merge, GitMergeBackend):
            try:
                worktree.remove(self.merge.repo, t.id, t.lease_epoch)
            except Exception:  # noqa: BLE001 - cleanup is best effort
                pass

    # -- human decisions and notifications --------------------------------
    def _sync_decisions(self) -> list[str]:
        """Journal new human decisions, resolve cleared ones, and notify the
        configured hook. Operational conditions (e.g. a pending planner trigger)
        are not human decisions and are not emitted."""
        state = self.c.state()
        declared = obj_mod.load(self.c.f.objectives_path)
        human = blockers.compute(
            state, capacity=self.c.capacity, policy=self.c.policy,
            laws_list=laws.load(self.c.f.laws_dir),
            objectives_declared=declared)
        opened = blockers.sync(self.c, human, actor=CONT)
        # Notify every open decision not yet delivered, not only those opened in
        # this tick: the decision may predate a restart or the notification
        # command. The intent key deduplicates across restarts.
        for did, rec in self.c.state().decisions.items():
            if rec.get("status") != "open":
                continue
            event = ("resource_incident"
                     if rec.get("kind") == "resource_quarantine" else "decision")
            self._notify(f"decision:{did}:g{rec.get('generation', 1)}", event,
                         {"event": event, "decision": rec})
        for obj in declared:
            if obj.kind != "project":
                continue
            prog = next((p for p in obj_mod.report(self.c.state(), declared)
                         if p["id"] == obj.id), None)
            if not prog or not prog["met"] or not prog.get("gate"):
                continue
            gate = self.c.state().get(prog["gate"]["id"])
            if gate is None or gate.status != "done" or not gate.commit:
                continue
            key = f"project-completion:{obj.id}:{gate.id}"
            self._notify(key, "project_completion", {
                "event": "project_completion", "objective": obj.id,
                "gate": gate.id, "commit": gate.commit,
                "scope_digest": gate.contract.get("scope_digest", ""),
                "at": now_utc()})
        return opened

    def _notify(self, key: str, kind: str, payload: dict) -> bool:
        """At-most-once, detached, bounded notification. A failure or timeout
        is ignored; engineering work continues."""
        command = str(self.c.capacity.notification_command or "")
        if not command:
            return False
        state = self.c.state()
        if key in state.notifications:
            return False
        path = self.c.f.state / "notifications" / f"{sha256_bytes(key.encode())[:16]}.json"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, sort_keys=True) + "\n")
        except OSError:
            return False
        try:
            self.c.notification_intent(f"notify-{sha256_bytes(key.encode())[:16]}",
                                       key, kind=kind, payload=payload, actor=CONT)
        except Rejection:
            return False
        try:
            hook = f"{command} < {shlex.quote(str(path))}"
            self.sup.launch(f"notify-{sha256_bytes(key.encode())[:16]}", [hook],
                            timeout=int(self.c.capacity.notification_timeout or 30))
            return True
        except Exception:  # noqa: BLE001 - notifications never break engineering
            return False

    def _plan(self) -> list[str]:
        """Adaptive planning: launch the SAME temporary planner agent bootstrap
        uses, only on genuine exhaustion and only once per distinct state."""
        if self.execution != "real":
            return []
        state = self.c.state()
        needs, sig = self.c.needs_planning(state)
        if not needs or self.backend.live("planner"):
            return []
        cmd = [sys.executable, self.bin, "planner"]
        context = ""
        for p in obj_mod.report(state, obj_mod.load(self.c.f.objectives_path)):
            if p.get("gate") and p["gate"].get("status") == "cancelled":
                context += (f"Objective {p['id']} acceptance failed at scope "
                            f"{p['gate'].get('scope_digest', '')[:12]}: "
                            f"{p['gate'].get('findings')}\n"
                            f"Acceptance commands: {p.get('acceptance')}\n\n")
        env = {"CODIC_ROOT": str(self.c.f.root), "CODIC_EXECUTION": "real",
               "CODIC_BIN": self.bin, "CODIC_CONTROL": self.control,
               "CODIC_PLAN_SIG": sig, "CODIC_PLAN_CONTEXT": context}
        try:
            self.c.worker_start(f"wstart-planner-{sig[:8]}", "planner", role="planner",
                                ticket="", kind="plan", model=None, actor=REV)
        except Rejection:
            return []
        self.intents.record(f"plan-{sig[:12]}", kind="plan", ticket="", session="planner",
                            cmd=cmd, cwd=self.cwd, env=env)
        if self.agents is not None:
            # The planner is a short-lived CLI that runs its own agent; it is
            # not a Herdr pane. Track its pid durably so a restart does not
            # launch a second planner for the same exhaustion signature.
            pidp = self.c.f.state / "planner.pid"
            try:
                pid = int(pidp.read_text().strip())
                if _pid_alive(pid):
                    return []
            except (OSError, ValueError):
                pass
            try:
                log = open(self.c.f.state / "planner.log", "ab")
                try:
                    proc = subprocess.Popen(
                        cmd, cwd=self.cwd, env={**os.environ, **env},
                        stdout=log, stderr=log, start_new_session=True)
                finally:
                    log.close()
                pidp.write_text(f"{proc.pid}\n")
                return ["planner"]
            except OSError:
                try:
                    self.c.worker_end(f"wend-planner-{sig[:8]}", "planner", actor=REV)
                except Rejection:
                    pass
                return []
        if self._launch("planner", cmd, env):
            return ["planner"]
        return []

    def _env(self, tid, *, ticket_extra, model=None) -> dict:
        env = {"CODIC_ROOT": str(self.c.f.root), "CODIC_TICKET": tid,
               "CODIC_CONTROL": self.control, "CODIC_BIN": self.bin,
               "CODIC_EXECUTION": self.execution}
        if model:
            env["CODIC_MODEL"] = model or ""
        env.update(ticket_extra)
        return env

    def _launch(self, session: str, cmd: list[str], env: dict) -> bool:
        try:
            self.backend.launch(session, cmd, self.cwd, env)
            return True
        except (BackendError, ValueError):
            return False  # already live or backend refused; reconciler will settle it
