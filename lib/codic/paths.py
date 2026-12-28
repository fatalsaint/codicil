"""codic.paths — the V2 on-disk layout (SPEC 5).

The clone lives at `.codic` inside the user's repository. `root` is that
directory. Contracts and laws are human-editable inputs; `state/events` is
the authoritative journal; `state/tickets` and `state/BOARD.md` are
regenerable projections that are never a source of truth.
"""
from __future__ import annotations

from pathlib import Path


class Codic:
    def __init__(self, root: Path):
        self.root = Path(root)

    # inputs (human-editable, versioned by digest)
    @property
    def laws_dir(self) -> Path:
        return self.root / "laws"

    @property
    def capacity_path(self) -> Path:
        return self.root / "capacity.toml"

    @property
    def policy_path(self) -> Path:
        return self.root / "policy.toml"

    @property
    def objectives_path(self) -> Path:
        return self.root / "objectives.toml"

    @property
    def contracts_dir(self) -> Path:
        return self.root / "contracts"

    # authoritative operational state
    @property
    def state(self) -> Path:
        return self.root / "state"

    # #248: HMAC key for supervisor handoffs. Lives with the authoritative
    # state so the deploy split (controller identity owns it, workers get
    # only the read-only socket) is the isolation boundary.
    @property
    def handoff_key_path(self) -> Path:
        return self.state / "handoff.key"

    @property
    def events_dir(self) -> Path:
        return self.state / "events"

    @property
    def evidence_dir(self) -> Path:
        return self.state / "evidence"

    @property
    def snapshots_dir(self) -> Path:
        return self.state / "snapshots"

    # #256: worker-run gate output captured DURING an attempt (long host
    # suites the collect harness cannot re-run), keyed per ticket+epoch,
    # ingested into the submission evidence by the next finalize.
    @property
    def attachments_dir(self) -> Path:
        return self.state / "attachments"

    # external-action intent journal: intent recorded BEFORE the action.
    # Not the operational truth; it is the reconciler's record of what the
    # controller intended to do to the outside world, so a restart can tell
    # "did not happen" from "happened but unacknowledged".
    @property
    def intents_dir(self) -> Path:
        return self.state / "intents"

    # mock backend session bookkeeping (pidfiles); real backends have their
    # own external state (Herdr panes, tmux panes) and use none of this.
    @property
    def sessions_dir(self) -> Path:
        return self.state / "sessions"

    # isolated Git worktrees, one per in-flight implementation, so parallel
    # agents never touch each other's checkout or the integration branch.
    @property
    def worktrees_dir(self) -> Path:
        return self.state / "worktrees"

    # the user's repository (the `.codic` clone's parent) and its spec
    @property
    def repo(self) -> Path:
        return self.root.parent

    @property
    def spec_path(self) -> Path:
        return self.repo / "SPEC.md"

    @property
    def runner_pid_path(self) -> Path:
        return self.state / "runner.pid"

    @property
    def runner_log_path(self) -> Path:
        return self.state / "runner.log"

    @property
    def runner_heartbeat_path(self) -> Path:
        # #283: durable runner liveness record ({pid, at, log}), written
        # every tick by Runner; read by `codic runner status`.
        return self.state / "lifecycle" / "runner-heartbeat.json"

    # regenerable projections (never authoritative)
    @property
    def tickets_dir(self) -> Path:
        return self.state / "tickets"

    @property
    def board_path(self) -> Path:
        return self.state / "BOARD.md"

    @property
    def knowledge_path(self) -> Path:
        """Curated knowledge projection (Phase 4). Generated, verifiable,
        never authoritative: the journal is the truth."""
        return self.state / "knowledge.md"

    # control
    @property
    def locks_dir(self) -> Path:
        return self.state / "locks"

    @property
    def writer_lock(self) -> Path:
        return self.locks_dir / "writer.lock"

    def ensure(self) -> None:
        for d in (self.laws_dir, self.contracts_dir, self.events_dir,
                  self.evidence_dir, self.snapshots_dir, self.intents_dir,
                  self.sessions_dir, self.worktrees_dir, self.tickets_dir,
                  self.locks_dir):
            d.mkdir(parents=True, exist_ok=True)

    def write_defaults(self) -> list[str]:
        """Scaffold editable config for a new project. Never overwrites an
        existing file. The templates are fully commented, so an unedited file
        parses to the safe defaults (unconfigured capacity, deny policy, no
        objectives) and a production run fails closed rather than guessing."""
        written: list[str] = []
        for path, text in (
                (self.capacity_path, CAPACITY_TEMPLATE),
                (self.policy_path, POLICY_TEMPLATE),
                (self.objectives_path, OBJECTIVES_TEMPLATE),
                (self.spec_path, SPEC_TEMPLATE)):
            if not path.exists():
                path.write_text(text)
                written.append(str(path))
        return written


CAPACITY_TEMPLATE = """\
# capacity.toml -- worker pool, models, providers, roles, harness.
# Fully commented: uncomment and edit. A production run (`codic boot`,
# `codic run --backend herdr`) fails closed unless every role model has a real
# [coding_agents.*] launcher and an `agent_model`. Tests/dev may use
# `codic run --backend mock`.
#
# [pool]
# global = 3                       # concurrent worker slots (fungible)
#
# [providers.opencode]
# available = true
# quota = "available"              # available | exhausted | unknown
#
# [models.impl]
# family = "deepseek"
# provider = "opencode"
# cost = "free"                    # free | local | prepaid | metered | unknown
# agent_model = "opencode-go/deepseek-v4.1-flash#low"
# agent = "opencode"
#
# [roles.implementer]
# models = ["impl"]
# [roles.reviewer]
# models = ["rev"]
# independent_of = ["implementer"]
# [roles.approver]
# models = ["app"]
# independent_of = ["implementer", "reviewer"]
# [roles.integrator]              # temporary milestone/project acceptance reviewer
# models = ["app"]
#
# [integration]
# branch = "main"
# gates = ["python -m pytest -q"]  # run in the tentative merged tree
# timeout_secs = 300
#
# [harness]
# backend = "herdr"                # herdr | mock | none
# herdr_session = "myproject"
# workspace = "codic"
# idle_grace_secs = 120            # settled agent without a submission gets
#                                  # one correction request after this idle time
# correction_grace_secs = 120      # still no submission -> fence the attempt
#                                  # (repair/requeue); lease expiry is the
#                                  # last-resort fallback
#
# [coding_agent]
# default = "opencode"
#
# [coding_agents.opencode]
# launch = "opencode run"          # headless; split on spaces
# model_flag = "--model"
# extra_args = ["--auto"]
# herdr_kind = "opencode"
#
# [policy]
# strict_family_separation = false # false only when one model family is all you have
#
# [priority]                       # named classes; higher values run first
# default = "normal"
# [priority.classes]
# low = -100
# normal = 0
# high = 100
# urgent = 1000
#
# [profile]                        # execution profiles: capability tiers per
# default = "standard"             #   stage; independent of priority
# max_escalations = 1              # bounded upgrades after substantive fails
# [profile.classes.standard]       # stage list = eligible + preferred models;
#                                  #   omit a stage to keep the role default
# implementation = ["impl"]
# review = ["rev"]
# approval = ["app"]
# escalate_to = "deep"             # optional; absent ends the chain
# [profile.classes.deep]           # higher-capability tier for risky work
# implementation = ["impl"]
# review = ["rev"]
# approval = ["app"]
#
# [notifications]
# command = "notify-send codic"   # JSON event on stdin; detached, bounded
# timeout_secs = 30
"""

POLICY_TEMPLATE = """\
# policy.toml -- standing authority + monetary budget (default deny).
#
# V3 default lifecycle: generic declared mode. With no [[preconditions.rule]]
# entries a ticket moves proposed -> active -> done with no qualification,
# review, approval, integration, or file-scope requirement. Add typed rules to
# declare exactly the gates this project needs. To reproduce the V2 pipeline
# (qualification + review + approval + integration gates, strict scope) instead,
# set mode = "v2-compat"; that profile is compatibility, not the default.
[preconditions]
mode = "declared"
#
# [authority]
# spend_classes = ["prepaid"]      # metered classes runnable without asking
# [amendment]
# auto = "none"                    # none | in_scope | all
# scope_files = ["src/*"]
# [budget]
# metered = "deny"                 # deny | allow
# cap_claims = 0                   # 0 = uncapped
# require_cap = false              # true: metered work refuses unless an
#                                  #      open cap matches (default deny)
# currency = "USD"                 # the only supported cap currency
# [budget.caps.t24_glm]            # bounded, auditable, revocable spend
# ticket = "24"                    # optional: only this ticket
# profile = "glm_24"               # optional: only this execution profile
# models = ["glm_plan"]            # optional: only these models
# limit_usd = 5.00                 # monetary ceiling (and/or limit_tokens)
# limit_tokens = 2000000           # secondary ceiling where tokens are reliable
# window = "assignment"            # assignment | ticket | day
# on_exhaustion = "stop"           # stop | quarantine | refuse
# allow_unknown = false            # unreadable cost fails closed
#
# [scope]
# protected = ["policy.toml", "capacity.toml", "objectives.toml",
#              ".codic/**"]        # globs no dynamic write reservation
#                                  # may grant; maintainer amendment only
"""

OBJECTIVES_TEMPLATE = """\
# objectives.toml -- milestones and project acceptance.
#
# A ticket being done is NOT milestone acceptance. An objective with
# `acceptance` is met only when its independent acceptance gate is accepted at
# the current scope. Acceptance commands run in the integrated repository.
#
# [[objective]]
# id = "m1"
# title = "First milestone"
# tickets = ["T1", "T2"]
# kind = "milestone"
# acceptance = ["python3 -m pytest -q", "python3 -m app --selftest"]
# resources = []                  # optional contested resources
# role = "integrator"             # configured temporary assessment role
# max_attempts = 3
#
# One project objective gates SPEC fulfilment. It waits for its milestones.
# [[objective]]
# id = "project"
# title = "Ship the product"
# kind = "project"
# deps = ["m1"]
# spec = "SPEC.md"
# acceptance = ["python3 -m app --end-to-end"]
# role = "integrator"
"""

SPEC_TEMPLATE = """\
# Project specification

A temporary AI planning agent reads this file (and an optional PLAN.md) and
proposes tickets. Keep it small and concrete.

## Goal

What should be built, and why.

## Constraints

- Language, libraries, style, non-goals.

## Acceptance

- Observable checks that define done.
"""

