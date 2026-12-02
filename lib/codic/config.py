"""codic.config — locate the .codic root, load codic.toml with defaults.

Root model: this package lives inside the clone (the `.codic` directory).
ROOT is the clone directory; REPO is its parent, the user's repository.
FLEET_ROOT env overrides ROOT for tests.
"""
from __future__ import annotations

import copy
import os
import shlex
import tomllib
from pathlib import Path

ROLES = ("orchestrator", "architect", "implementer", "reviewer", "approver", "supervisor")

# Every [agents.<role>] table, built-in or custom, is merged over this template
# at load: declaring a new role is one table, not a restatement of every key
# (issue #4). prefix defaults to the role name.
ROLE_DEFAULTS = {"count": 1, "agent": "", "model": "", "args": [], "skill_budget": 1500}
# #85: the canonical mutation boundaries an authz list may name. [] = all.
AUTHORITIES = ("dispatch", "merge", "verdict", "ticket", "window", "ask",
               "answer", "run", "report")
STATE_DIRS = ("ready", "doing", "review", "reviewed", "held", "blocked", "done")

# Budgets are law (SPEC 4.2): not configurable per repo. Only the token
# estimate divisor is tunable for non-English repos.
BUDGET_LAW = 2048
BUDGET_CENSUS = 1024
BUDGET_BOARD = 8192
BUDGET_DISPATCH = 512

DEFAULTS: dict = {
    "codic": {
        "state_dir": "state",
        "scenarios_path": "",          # empty -> <state_dir>/scenarios; may point outside the repo
        "chars_per_token": 4,
    },
    "harness": {
        "backend": "herdr",            # herdr | tmux | none
        "launch_mode": "pane",         # pane | tab | window (alias of workspace)
        "split_direction": "right",    # right | down, pane mode only
        "tmux_session": "codic",
        "herdr_session": "",           # empty -> inherited session
        "workspace": "",               # herdr tab mode: pin the placement workspace
                                       # (empty -> follows client focus)
    },
    "coding_agent": {
        "default": "omp",
    },
    # #67: bounded orchestration epochs. A long-lived orchestrator session is
    # the context-rot failure: it externalizes state but nothing forces it to
    # operate from the externalized state. When enabled, wakes to a managed
    # role's slot check the epoch (age, wake count, Law revision drift) and
    # either command a rotation (directive) or swap the session at the wake
    # boundary (rotate). Default off: rollout behind config per the brief.
    "epoch": {
        "enabled": False,
        "roles": ["orchestrator"],
        "max_age_secs": 86400,         # 0 = no age limit
        "max_wakes": 60,               # 0 = no wake limit
        "mode": "rotate",              # directive | rotate
    },
    "watchdog": {
        "after_secs": 1800,              # 30 min: wake the watcher if no report landed
        "wake": "",                      # who the watchdog wakes; empty -> orchestrator slot
    },
    # #83: sessions spent on a lineage. Burn accumulates per dispatch and is
    # inherited through parent edges, so a successor ticket cannot restart a
    # dead investigation on a fresh counter. The budget is per package (the
    # parent closure), computed at dispatch; exhaustion freezes the package
    # and raises one ask, never unrelated work.
    "burn": {
        "package": 12,                   # dispatches per package before the freeze
    },
    # #88: absence of advancement evidence per objective, in days. Codicil
    # detects the absence and raises one scoped ask; the project decides
    # what advancement means and interprets the gap. 0 disables.
    "progress": {
        "window_days": 14,
    },
    "llm": {
        "model": "",                   # global default model; per-role overrides win
        "env": {},                     # extra env vars for launched agent processes
    },
    "coding_agents": {
        # Known launchers. `launch` is the executable, `model_flag` how the
        # model reaches it ("" = model is not passed on the command line),
        # `herdr_kind` the recognized agent kind in herdr ("" = no recognition,
        # the command is run as a plain pane command instead).
        "omp":       {"launch": "omp",       "model_flag": "--model", "herdr_kind": "omp"},
        "claude":    {"launch": "claude",    "model_flag": "--model", "herdr_kind": "claude"},
        "codex":     {"launch": "codex",     "model_flag": "-m",      "herdr_kind": "codex"},
        "opencode":  {"launch": "opencode",  "model_flag": "-m",      "herdr_kind": "opencode"},
        "gemini":    {"launch": "gemini",    "model_flag": "-m",      "herdr_kind": "gemini"},
        "qwen":      {"launch": "qwen",      "model_flag": "-m",      "herdr_kind": "qwen"},
    },
    # One table per agent role: count of concurrent slots, which coding agent,
    # which model, extra native args ({model} placeholder is substituted),
    # name prefix for slots, and the role skill budget in tokens.
    "review": {"cross_family": False},
    "check": {
        # I14 sha sources beyond the fleet repo and the install tree, by
        # explicit name only - never a directory scan (a planted repo must
        # not become a valid source for fabricated pins). Relative to the
        # install tree; paths escaping it are refused by check.
        "satellite_roots": ["state", "tools"],
    },
    "agents": {
        "orchestrator": {"count": 1, "agent": "", "model": "", "args": [], "prefix": "orchestrator", "skill_budget": 1500},
        "architect":    {"count": 1, "agent": "", "model": "", "args": [], "prefix": "arch",         "skill_budget": 1500},
        "implementer":  {"count": 3, "agent": "", "model": "", "args": [], "prefix": "impl",         "skill_budget": 1500},
        "reviewer":     {"count": 1, "agent": "", "model": "", "args": [], "prefix": "rev",          "skill_budget": 1500},
        "approver":     {"count": 1, "agent": "", "model": "", "args": [], "prefix": "appr",         "skill_budget": 1500},
        "supervisor":   {"count": 1, "agent": "", "model": "", "args": [], "prefix": "sup",          "skill_budget": 1500},
    },
    # #85: fencing answers WHO is acting (identity/epoch); this answers WHAT
    # that identity may do. A role's authority list gates the canonical
    # mutation boundaries; empty list = every authority (current behavior).
    # The table is generic - no organizational structure is hardcoded.
    "authz": {
        # #104: strict = true requires every consequential mutation to name
        # a roster-recognized slot whose role is listed below; maintainer
        # operation uses CODIC_MAINTAINER=1. Default off: cooperative mode.
        "strict": False,
        "orchestrator": ["dispatch", "merge", "verdict", "ticket", "window", "ask", "answer", "run"],
        "architect":    ["verdict", "ask", "answer"],
        "implementer":  ["report", "ask"],
        "reviewer":     ["verdict", "ask"],
        "approver":     ["merge", "verdict", "ticket", "window"],
        "supervisor":   ["run", "report", "window"],
    },
}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


class Codic:
    """Resolved paths + config for one codic installation."""

    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root else Path(os.environ.get("FLEET_ROOT") or
                                                 Path(__file__).resolve().parents[2])
        self.repo = self.root.parent
        self.config_path = self.root / "codic.toml"
        data = {}
        if self.config_path.exists():
            with open(self.config_path, "rb") as f:
                data = tomllib.load(f)
        self.cfg = _merge(DEFAULTS, data)
        for role, rc in list(self.cfg["agents"].items()):
            unknown = set(rc) - set(ROLE_DEFAULTS) - {"prefix"}
            if unknown:
                raise SystemExit(f"codic.toml [agents.{role}]: unknown key(s) "
                                 f"{', '.join(sorted(unknown))} "
                                 f"(known: prefix, {', '.join(ROLE_DEFAULTS)})")
            self.cfg["agents"][role] = {**copy.deepcopy(ROLE_DEFAULTS), "prefix": role, **rc}
        # #85: authority names are validated at load, not at refusal time
        _authz_tbl = self.cfg.get("authz") or {}
        if "strict" in _authz_tbl and not isinstance(_authz_tbl["strict"], bool):
            raise SystemExit("codic.toml [authz]: strict must be a boolean")
        bad = {r: sorted(set(v) - set(AUTHORITIES))
               for r, v in _authz_tbl.items()
               if r != "strict" and (not isinstance(v, list) or set(v) - set(AUTHORITIES))}
        if bad:
            raise SystemExit("codic.toml [authz]: unknown authority name(s) "
                             + "; ".join(f"{r}: {', '.join(v)}" for r, v in sorted(bad.items()))
                             + f" (known: {', '.join(AUTHORITIES)}; [] = all)")
        st = self.cfg["codic"]["state_dir"]
        self.state = (self.root / st) if not Path(st).is_absolute() else Path(st)
        sp = self.cfg["codic"]["scenarios_path"]
        if sp:
            self.scenarios = Path(sp) if Path(sp).is_absolute() else (self.root / sp)
        else:
            self.scenarios = self.state / "scenarios"
        self.queue = self.state / "queue"
        self.law_path = self.state / "STATE.md"
        self.ledger_path = self.state / "NOTES.md"
        self.board_path = self.queue / "BOARD.md"
        self.roster_path = self.state / "roster.json"
        self.gates_dir = self.state / "gates"
        self.pins_path = self.gates_dir / "pins.toml"
        self.skills_dir = self.state / "skills"
        self.evidence_dir = self.state / "evidence"
        self.dispatch_dir = self.state / "dispatch"
        self.runs_dir = self.state / "runs"
        self.watches_dir = self.state / "watches"
        self.reports_dir = self.state / "reports"
        # the human's decision queue (SPEC 6.8): typed questions with options,
        # answered out-of-band; open asks render on the board
        self.asks_dir = self.state / "asks"
        # epoch handoff checkpoints land here (#67): pointers, not copies
        self.epoch_dir = self.state / "epoch"
        # per-ticket ownership registrations written by dispatch --send (epoch
        # fencing): a zombie's late report is refused, a dead slot strands the
        # work visibly
        self.claims_dir = self.state / "claims"
        # retired tickets rest here (issue #17): outside queue/ so the board
        # and invariant scans skip it, but its ids stay spent forever
        self.archive_dir = self.state / "archive"
        self.resources_dir = self.state / "resources"
        self.chain_dir = self.state / ".chain"
        self.templates = self.root / "templates"

    @property
    def initialized(self) -> bool:
        return self.law_path.exists() and self.queue.exists()

    # -- role helpers -------------------------------------------------------
    def role_cfg(self, role: str) -> dict:
        if role not in self.cfg["agents"]:
            raise SystemExit(f"unknown agent role '{role}' (known: {', '.join(sorted(self.cfg['agents']))})")
        rc = self.cfg["agents"][role]
        agent = rc["agent"] or self.cfg["coding_agent"]["default"]
        model = rc["model"] or self.cfg["llm"]["model"]
        return {"count": int(rc["count"]), "agent": agent, "model": model,
                "args": list(rc["args"]), "prefix": rc["prefix"],
                "skill_budget": int(rc["skill_budget"])}

    def launcher(self, agent: str) -> dict:
        ca = self.cfg["coding_agents"]
        if agent not in ca:
            raise SystemExit(f"unknown coding agent '{agent}' — add a [coding_agents.{agent}] table "
                             f"to codic.toml with launch/model_flag/herdr_kind")
        return ca[agent]

    def agent_command(self, role: str) -> list[str]:
        """Compose the launch command for a role: launcher + model flag + args."""
        rc = self.role_cfg(role)
        ca = self.launcher(rc["agent"])
        cmd = shlex.split(ca["launch"])
        if rc["model"] and ca["model_flag"]:
            cmd += [ca["model_flag"], rc["model"]]
        for a in rc["args"]:
            cmd.append(a.replace("{model}", rc["model"]))
        return cmd

    def tokens(self, text: str) -> int:
        cpt = int(self.cfg["codic"]["chars_per_token"]) or 4
        return -(-len(text) // cpt)  # ceil

    def launch_mode(self) -> str:
        m = str(self.cfg["harness"]["launch_mode"]).lower()
        if m == "window":
            m = "workspace"
        if m not in ("pane", "tab", "workspace"):
            raise SystemExit(f"harness.launch_mode must be pane|tab|window, found '{m}'")
        return m

    def backend_name(self) -> str:
        b = str(self.cfg["harness"]["backend"]).lower()
        if b not in ("herdr", "tmux", "none"):
            raise SystemExit(f"harness.backend must be herdr|tmux|none, found '{b}'")
        return b
