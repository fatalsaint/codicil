"""codic.runner — the lightweight autonomous runner (M1).

A foreground, restart-safe supervisor loop. It is NOT a system daemon,
network service, or database: it is a process the maintainer starts
(`codic run`) and can stop at any time. Each tick takes the single-writer
lock only for the controller transactions it needs, then releases it, so CLI
commands and workers interleave with it under the same lock. There is exactly
one controller implementation shared by the CLI, the runner, and the workers.

A tick does three things:
  1. reconcile  — classify external sessions, expire dead leases, quarantine
                  uncertain ownership (see reconciler).
  2. schedule   — claim dependency-ready tickets (up to role concurrency) and
                  launch a worker session for each, recording the intent
                  first. A fresh process per attempt is the rotation.
  3. dispatch   — launch a reviewer for each review_ready ticket.

Workers are separate processes that call the CLI to heartbeat/checkpoint/
submit; the runner never holds the lock while they run. Killing and restarting
the runner reconciles: it never double-launches (stable session names +
intent dedupe) and never trusts a stray session (the reconciler).
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

from . import eligibility
from .backend import BackendError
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
        self.max_workers = max_workers
        self.bin = bin_path or str(Path(__file__).resolve().parents[2] / "bin" / "codic")

    # -- one scheduling tick ----------------------------------------------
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

    # -- schedule: claim + launch workers ---------------------------------
    def _schedule(self) -> list[str]:
        state = self.c.state()
        if state.admission != "running":
            return []
        implementing = sum(1 for t in state.tickets.values() if t.status == "implementing")
        slots = max(0, self.max_workers - implementing)
        launched = []
        for t in eligibility.claimable(state)[:slots]:
            attempt = t.attempts + 1
            try:
                out = self.c.claim(f"claim-{t.id}-a{attempt}", t.id,
                                   worker=f"w-{t.id}", actor=IMPL)
            except Rejection:
                continue
            if out.deduped:
                continue
            epoch = out.result["lease_epoch"]
            session = f"w-{t.id}-e{epoch}"
            env = {"CODIC_ROOT": str(self.c.f.root), "CODIC_TICKET": t.id,
                   "CODIC_EPOCH": str(epoch), "CODIC_WORKER": f"w-{t.id}",
                   "CODIC_CONTROL": self.control, "CODIC_BIN": self.bin}
            cmd = [sys.executable, self.bin, "worker"]
            self.intents.record(f"launch-{t.id}-{epoch}", kind="worker", ticket=t.id,
                                session=session, cmd=cmd, cwd=self.cwd, env=env,
                                lease_epoch=epoch)
            if self._launch(session, cmd, env):
                launched.append(t.id)
        return launched

    # -- dispatch: launch reviewers ---------------------------------------
    def _dispatch_reviews(self) -> list[str]:
        state = self.c.state()
        launched = []
        for t in state.tickets.values():
            if t.status != "review_ready" or not t.commit:
                continue
            c8 = t.commit[:8]
            session = f"r-{t.id}-{c8}"
            if self.backend.live(session):
                continue
            env = {"CODIC_ROOT": str(self.c.f.root), "CODIC_TICKET": t.id,
                   "CODIC_COMMIT": t.commit, "CODIC_REVIEWER": f"r-{t.id}",
                   "CODIC_CONTROL": self.control, "CODIC_BIN": self.bin}
            cmd = [sys.executable, self.bin, "reviewer"]
            self.intents.record(f"review-{t.id}-{c8}", kind="review", ticket=t.id,
                                session=session, cmd=cmd, cwd=self.cwd, env=env)
            if self._launch(session, cmd, env):
                launched.append(t.id)
        return launched

    def _launch(self, session: str, cmd: list[str], env: dict) -> bool:
        try:
            self.backend.launch(session, cmd, self.cwd, env)
            return True
        except BackendError:
            return False  # already live or backend refused; reconciler will settle it
