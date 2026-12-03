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

import sys
import time
from pathlib import Path

from . import eligibility
from .backend import BackendError
from .capacity import usage_from
from .controller import Controller, Rejection
from .intents import Intents
from .reconciler import reconcile

IMPL = {"role": "implementer", "id": "runner"}
REV = {"role": "reviewer", "id": "runner"}


class Runner:
    def __init__(self, c: Controller, backend, *, control: str = "", cwd: str = "",
                 max_workers: int = 3, bin_path: str = ""):
        self.c = c
        self.backend = backend
        self.intents = Intents(c.f.intents_dir)
        self.control = control
        self.cwd = cwd or str(c.f.root)
        self.max_workers = max_workers   # fallback global when no capacity file
        self.bin = bin_path or str(Path(__file__).resolve().parents[2] / "bin" / "codic")

    def tick(self, *, now: str | None = None) -> dict:
        report = reconcile(self.c, self.backend, now=now)
        report["scheduled"] = self._schedule()
        report["reviewed"] = self._dispatch_reviews()
        return report

    def run(self, *, interval: float = 1.0, max_ticks: int = 0) -> None:
        ticks = 0
        while True:
            self.tick()
            ticks += 1
            if max_ticks and ticks >= max_ticks:
                return
            time.sleep(interval)

    # -- schedule: claim + launch implementers ----------------------------
    def _schedule(self) -> list[str]:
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
            session = f"w-{t.id}-a{attempt}"
            try:
                out = self.c.claim(f"claim-{t.id}-a{attempt}", t.id, worker=f"w-{t.id}",
                                   actor=IMPL, session=session)
            except Rejection:
                continue   # capacity/eligibility/law: try the next ticket
            if out.deduped:
                continue
            env = self._env(t.id, ticket_extra={"CODIC_EPOCH": str(out.result["lease_epoch"]),
                                                "CODIC_WORKER": f"w-{t.id}"},
                            model=out.result.get("model"))
            cmd = [sys.executable, self.bin, "worker"]
            self.intents.record(f"launch-{t.id}-{attempt}", kind="worker", ticket=t.id,
                                session=session, cmd=cmd, cwd=self.cwd, env=env,
                                lease_epoch=out.result["lease_epoch"])
            if self._launch(session, cmd, env):
                launched.append(t.id)
        return launched

    # -- dispatch: launch independent reviewers ---------------------------
    def _dispatch_reviews(self) -> list[str]:
        state = self.c.state()
        cap = self.c.capacity
        launched, held = [], []
        for t in state.tickets.values():
            if t.status != "review_ready" or not t.commit:
                continue
            c8 = t.commit[:8]
            session = f"r-{t.id}-{c8}"
            if self.backend.live(session):
                continue
            differ = {cap.family(t.model)} if (cap.enabled and t.model) else set()
            model = cap.select_model("reviewer", usage_from(state), differ) if cap.enabled else None
            if cap.enabled and model is None:
                held.append(t.id)   # no independent reviewer capacity: hold
                continue
            try:
                self.c.worker_start(f"wstart-{session}", session, role="reviewer",
                                    ticket=t.id, kind="review", model=model, actor=REV)
            except Rejection:
                continue
            env = self._env(t.id, ticket_extra={"CODIC_COMMIT": t.commit,
                                                "CODIC_REVIEWER": f"r-{t.id}"}, model=model)
            cmd = [sys.executable, self.bin, "reviewer"]
            self.intents.record(f"review-{t.id}-{c8}", kind="review", ticket=t.id,
                                session=session, cmd=cmd, cwd=self.cwd, env=env)
            if self._launch(session, cmd, env):
                launched.append(t.id)
        self._held_reviews = held
        return launched

    def _env(self, tid, *, ticket_extra, model=None) -> dict:
        env = {"CODIC_ROOT": str(self.c.f.root), "CODIC_TICKET": tid,
               "CODIC_CONTROL": self.control, "CODIC_BIN": self.bin}
        if model:
            env["CODIC_MODEL"] = model or ""
        env.update(ticket_extra)
        return env

    def _launch(self, session: str, cmd: list[str], env: dict) -> bool:
        try:
            self.backend.launch(session, cmd, self.cwd, env)
            return True
        except BackendError:
            return False  # already live or backend refused; reconciler will settle it
