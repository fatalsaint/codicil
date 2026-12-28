"""codic.policy — maintainer authority and monetary budget (SPEC 4, 8).

Two concerns kept strictly separate from concurrency (capacity.toml) and from
provider quota:

  authority   standing grants the maintainer gives ONCE. A routine operation
              inside an approved scope is auto-authorized and never re-asked;
              anything outside the grant raises a specific blocker. Default is
              deny for every privileged grant, and agents cannot grant
              themselves authority.

  budget      a monetary ceiling on metered work, counted conservatively from
              the journal (each metered claim reserves its authorized spend).
              Separate from concurrency and from provider quota. Unknown cost
              classification is never silently treated as free.

No policy DSL: this is a small TOML allowlist with fixed keys. An unknown key
is ignored, an unknown enum value fails closed at load.
"""
from __future__ import annotations

import fnmatch
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

AMEND_SCOPES = ("none", "in_scope", "all")
METERED_MODES = ("deny", "allow")
CAP_WINDOWS = ("assignment", "ticket", "day")
CAP_ACTIONS = ("stop", "quarantine", "refuse")
# #243 (maintainer ruling): what review pairing must be bound to.
# "implementation" keeps the original implementer as the only authored party;
# "implementation+deltas" also binds substantive integration/conflict-
# resolution deltas to the DELTA author's identity.
PAIRING_SCOPES = ("implementation", "implementation+deltas")


class PolicyError(Exception):
    pass


@dataclass
class Policy:
    # standing spend authority: which metered cost classes may run without a
    # per-action maintainer ask. "free" is always allowed; "unknown" is never
    # auto-authorized (it must be resolved to a known class first).
    spend_classes: list = field(default_factory=list)
    # standing amendment authority: none | in_scope | all
    auto_amend: str = "none"
    scope_files: list = field(default_factory=list)   # globs for in_scope
    # monetary budget for metered work
    metered: str = "deny"          # deny | allow  (standing metered spend)
    cap_claims: int = 0            # 0 = uncapped; else max metered claims
    # spend caps: bounded, auditable, revocable monetary/token ceilings for
    # metered work ([budget.caps.<name>]). A cap scopes to ticket, profile,
    # models or any combination; it never authorizes a model for a ticket it
    # does not match. require_cap turns metered admission into default-deny:
    # a metered claim with no open matching cap is refused.
    require_cap: bool = False
    currency: str = "USD"          # the only currency caps are expressed in
    caps: dict = field(default_factory=dict)
    # write paths no dynamic scope reservation may ever grant (globs):
    # requirements, policy, controller state, protected holdouts. An agent
    # touching these requires an explicit maintainer amendment.
    protected: list = field(default_factory=list)
    # #243: review-pairing scope ("[pairing] scope" in policy.toml).
    pairing_scope: str = "implementation"
    # Phase 4 (knowledge model): which actor roles may set accepted/refuted
    # standing, and may supersede ("[knowledge]" in policy.toml). Authority is
    # a policy grant; Core never judges engineering truth, only who may record
    # which standing.
    knowledge_validate_roles: list = field(
        default_factory=lambda: ["maintainer"])
    knowledge_supersede_roles: list = field(
        default_factory=lambda: ["maintainer"])
    # Phase 4 (context reconstruction): default estimated-token budgets per
    # view and session-note retention ("[context]" in policy.toml).
    context_ticket: int = 6000
    context_objective: int = 8000
    context_project: int = 10000
    context_notes_per_ticket: int = 2
    # Phase 5 (policy-authority.md): precondition mode + declared rules, and
    # the authority grant table. Empty grants = the built-in baseline table.
    precond_mode: str = "v2-compat"
    precond_rules: list = field(default_factory=list)
    grants: dict = field(default_factory=dict)
    # Amendment B: write-scope enforcement is project-declared. None follows
    # the mode (v2-compat enforces, declared does not); protected globs are
    # always enforced, in both modes.
    scope_enforce: "bool | None" = None
    scope_protected: list = field(default_factory=list)
    # Declared-mode advisory architect scoping opt-in (approved plan):
    # ticket ids the scheduler may auto-advice exactly once per contract
    # digest. Advisory only: never a claim gate in any mode, and ignored
    # entirely in v2-compat (enforced qualification governs there).
    advisory_scope_tickets: tuple = ()

    # baseline verb set (policy-authority.md §3). Extending it is a Core
    # release decision; projects select from it, never invent.
    BASELINE_VERBS = (
        "ticket.add", "ticket.amend", "claim", "submit", "verdict.record",
        "ticket.qualify", "ticket.scope",
        "integration.record", "execution.report", "scope_check.record",
        "attestation.record", "check.record", "knowledge.add",
        "knowledge.validate", "knowledge.supersede", "knowledge.dispute",
        "knowledge.link", "knowledge.withdraw", "note.add",
        "checkpoint.record", "checkpoint.verify", "decision.resolve",
        "policy.apply", "policy.revoke", "authority.delegate",
        "override.record",
    )

    # Built-in grant baseline: reproduces the V2 role checks for the new
    # generic verbs. Privileged verbs stay maintainer-only.
    BUILTIN_GRANTS = {
        "maintainer": ["*"],
        "implementer": ["claim", "submit", "execution.report", "note.add",
                        "checkpoint.record", "knowledge.add",
                        "knowledge.dispute", "knowledge.link",
                        "knowledge.withdraw"],
        "reviewer": ["verdict.record:review", "knowledge.add",
                     "knowledge.dispute", "note.add", "checkpoint.verify"],
        "approver": ["verdict.record:approval", "knowledge.add", "note.add",
                     "checkpoint.verify"],
        "architect": ["ticket.qualify", "verdict.record:qualification",
                      "knowledge.add", "knowledge.dispute"],
        "integrator": ["integration.record", "verdict.record:integration",
                       "note.add", "checkpoint.record", "knowledge.add"],
        "planner": ["ticket.add", "knowledge.add"],
        "supervisor": ["checkpoint.verify", "execution.report",
                       "scope_check.record", "attestation.record",
                       "check.record", "knowledge.add"],
        "controller": ["execution.report", "check.record"],
    }

    @property
    def scope_enforced(self) -> bool:
        """Effective write-scope enforcement: explicit [scope] enforce wins,
        else v2-compat enforces and declared mode does not (Amendment B:
        Core imposes no write-scope restriction by default)."""
        if self.scope_enforce is not None:
            return self.scope_enforce
        return self.precond_mode != "declared"

    def authorize(self, actor: dict, verb: str, kind: str | None = None):
        """Grant check with default deny. kind-scoped grants apply to
        verdict.record (Amendment A.2)."""
        grants = self.grants or dict(self.BUILTIN_GRANTS)
        probe = [f"actor:{actor.get('id', '')}", str(actor.get("role", ""))]
        for key in probe:
            for g in grants.get(key, []) or []:
                if g == "*" or g == verb:
                    return True, key
                if verb == "verdict.record" and kind and \
                        g == f"verdict.record:{kind}":
                    return True, key
        return False, "default deny"

    @classmethod
    def load(cls, path: Path) -> "Policy":
        path = Path(path)
        if not path.exists():
            return cls()   # no policy file: default-deny metered, no auto-amend
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)
        auth = raw.get("authority", {})
        amend = raw.get("amendment", {})
        budget = raw.get("budget", {})
        auto = str(amend.get("auto", "none"))
        if auto not in AMEND_SCOPES:
            raise PolicyError(f"amendment.auto must be one of {AMEND_SCOPES}")
        metered = str(budget.get("metered", "deny"))
        if metered not in METERED_MODES:
            raise PolicyError(f"budget.metered must be one of {METERED_MODES}")
        cap = int(budget.get("cap_claims", 0))
        if cap < 0:
            raise PolicyError("budget.cap_claims must be >= 0")
        scope = str((raw.get("pairing") or {}).get("scope", "implementation"))
        if scope not in PAIRING_SCOPES:
            raise PolicyError(f"pairing.scope must be one of {PAIRING_SCOPES}")
        currency = str(budget.get("currency", "USD"))
        if currency.upper() != "USD":
            raise PolicyError("budget.currency: USD is the only supported cap currency")
        caps: dict = {}
        for name, cc in (budget.get("caps") or {}).items():
            key = str(name).strip()
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", key):
                raise PolicyError(f"budget.caps name {name!r} is not key-safe")
            if not isinstance(cc, dict):
                raise PolicyError(f"budget.caps.{key} must be a table")
            if cc.get("limit_usd") is None and cc.get("limit_tokens") is None:
                raise PolicyError(f"budget.caps.{key} needs limit_usd and/or limit_tokens")
            limit_usd = 0.0
            if cc.get("limit_usd") is not None:
                limit_usd = float(cc["limit_usd"])
                if limit_usd <= 0:
                    raise PolicyError(f"budget.caps.{key}.limit_usd must be > 0")
            limit_tokens = 0
            if cc.get("limit_tokens") is not None:
                limit_tokens = int(cc["limit_tokens"])
                if limit_tokens <= 0:
                    raise PolicyError(f"budget.caps.{key}.limit_tokens must be > 0")
            window = str(cc.get("window", "assignment"))
            if window not in CAP_WINDOWS:
                raise PolicyError(f"budget.caps.{key}.window must be one of {CAP_WINDOWS}")
            action = str(cc.get("on_exhaustion", "stop"))
            if action not in CAP_ACTIONS:
                raise PolicyError(f"budget.caps.{key}.on_exhaustion must be one of {CAP_ACTIONS}")
            caps[key] = {
                "ticket": str(cc["ticket"]) if cc.get("ticket") is not None else "",
                "profile": str(cc["profile"]) if cc.get("profile") is not None else "",
                "models": [str(m) for m in (cc.get("models") or [])],
                "limit_usd": limit_usd,
                "limit_tokens": limit_tokens,
                "window": window,
                "on_exhaustion": action,
                # unknown/unreadable cost fails closed unless explicit
                "allow_unknown": bool(cc.get("allow_unknown", False)),
            }
        protected = []
        for g in (raw.get("scope") or {}).get("protected", []) or []:
            g = str(g).strip()
            if not g or any(c in g for c in "\r\n"):
                raise PolicyError("scope.protected entries must be non-empty globs")
            protected.append(g)

        def _roles(section, key, default):
            vals = (raw.get(section) or {}).get(key)
            if vals is None:
                return list(default)
            if not isinstance(vals, list) or not all(
                    isinstance(v, str) and v.strip() for v in vals):
                raise PolicyError(f"[{section}] {key} must be a list of role names")
            return [str(v).strip() for v in vals]

        def _posint(section, key, default):
            try:
                v = int((raw.get(section) or {}).get(key, default))
            except (TypeError, ValueError):
                raise PolicyError(f"[{section}] {key} must be an integer")
            if v <= 0:
                raise PolicyError(f"[{section}] {key} must be > 0")
            return v

        from . import preconditions as pre_mod
        pre = raw.get("preconditions") or {}
        mode = str(pre.get("mode", "v2-compat"))
        if mode not in pre_mod.MODES:
            raise PolicyError(f"[preconditions] mode must be one of "
                              f"{pre_mod.MODES}")
        try:
            rules = pre_mod.parse_rules(pre.get("rule"))
        except pre_mod.PreconditionError as e:
            raise PolicyError(str(e))
        sc = raw.get("scope") or {}
        scope_enforce = sc.get("enforce", None)
        if scope_enforce is not None and not isinstance(scope_enforce, bool):
            raise PolicyError("[scope] enforce must be a boolean when set")
        scope_protected = [str(x) for x in (sc.get("protected") or [])]
        adv = raw.get("advisory_scope") or {}
        adv_tickets = adv.get("tickets") or []
        if not isinstance(adv_tickets, list) or not all(
                isinstance(x, str) and x.strip() for x in adv_tickets):
            raise PolicyError(
                "[advisory_scope] tickets must be a list of ticket ids")
        grants: dict = {}
        for gk, gv in ((auth.get("grants") or {}).items()):
            if not isinstance(gv, list) or not all(
                    isinstance(x, str) and x.strip() for x in gv):
                raise PolicyError(
                    f"[authority.grants] {gk} must be a list of verbs")
            for g in gv:
                base = str(g).split(":")[0]
                if str(g) != "*" and base not in cls.BASELINE_VERBS:
                    raise PolicyError(
                        f"[authority.grants] {gk}: verb {g!r} is outside the "
                        "Core baseline verb set; projects select, never invent")
            grants[str(gk)] = [str(x) for x in gv]

        return cls(
            spend_classes=[str(x) for x in auth.get("spend_classes", [])],
            auto_amend=auto,
            scope_files=[str(x) for x in amend.get("scope_files", [])],
            metered=metered,
            cap_claims=cap,
            require_cap=bool(budget.get("require_cap", False)),
            currency=currency.upper(),
            caps=caps,
            protected=protected,
            pairing_scope=scope,
            knowledge_validate_roles=_roles("knowledge", "validate_roles",
                                            ["maintainer"]),
            knowledge_supersede_roles=_roles("knowledge", "supersede_roles",
                                             ["maintainer"]),
            context_ticket=_posint("context", "ticket", 6000),
            context_objective=_posint("context", "objective", 8000),
            context_project=_posint("context", "project", 10000),
            context_notes_per_ticket=_posint("context", "notes_per_ticket", 2),
            precond_mode=mode,
            precond_rules=rules,
            grants=grants,
            scope_enforce=scope_enforce,
            scope_protected=scope_protected,
            advisory_scope_tickets=tuple(str(x) for x in adv_tickets),
        )

    @property
    def pairing_covers_deltas(self) -> bool:
        """#243: substantive integration deltas get their own pairing."""
        return self.pairing_scope == "implementation+deltas"

    # -- protected write paths --------------------------------------------
    def is_protected(self, path: str) -> bool:
        """Whether a write path falls under a protected glob. A directory
        protected root also protects everything below it."""
        p = str(path).strip().rstrip("/")
        while p.startswith("./"):
            p = p[2:]
        for g in self.protected:
            gg = str(g).strip().rstrip("/")
            while gg.startswith("./"):
                gg = gg[2:]
            if fnmatch.fnmatch(p, gg) or p == gg \
                    or p.startswith(gg.rstrip("/*") + "/"):
                return True
        return False

    # -- cap matching ------------------------------------------------------
    def caps_for(self, *, ticket: str = "", profile: str = "",
                 model: str = "") -> dict:
        """Caps matching this (ticket, profile, model) triple. A field the cap
        does not set matches anything; a field it sets must match exactly, so
        a cap naming ticket 24 never matches ticket 25."""
        out = {}
        for name, cc in self.caps.items():
            if cc["ticket"] and cc["ticket"] != str(ticket):
                continue
            if cc["profile"] and cc["profile"] != str(profile):
                continue
            if cc["models"] and model not in cc["models"]:
                continue
            out[name] = cc
        return out

    # -- standing spend authority -----------------------------------------
    def authorize_spend(self, cost_class: str):
        """Whether a model of this cost class may run under standing authority.
        Returns (ok, reason). 'free' is always allowed; 'unknown' is never
        auto-authorized; a metered class needs both the standing grant and the
        metered budget enabled (checked separately)."""
        if cost_class == "free":
            return True, ""
        if cost_class == "unknown":
            return False, ("model cost classification is unknown; not treated as "
                           "free — declare the cost class or grant explicit authority")
        if cost_class not in self.spend_classes:
            return False, (f"spend class {cost_class!r} is not in the standing "
                           f"authority (granted: {self.spend_classes or 'none'})")
        return True, ""

    def budget_allows(self, metered: bool, metered_claims: int):
        """Monetary budget gate, separate from concurrency. Returns (ok, reason)."""
        if not metered:
            return True, ""
        if self.metered == "deny":
            return False, "metered spend is not authorized by standing budget"
        if self.cap_claims and metered_claims >= self.cap_claims:
            return False, (f"metered budget cap of {self.cap_claims} claims reached "
                           f"({metered_claims} reserved)")
        return True, ""

    # -- standing amendment authority -------------------------------------
    def authorize_amend(self, files: list[str]):
        """Whether an amendment touching these files is auto-authorized.
        Returns (ok, reason). 'all' authorizes anything; 'in_scope' requires
        every file to match a configured scope glob; 'none' never does."""
        if self.auto_amend == "all":
            return True, ""
        if self.auto_amend == "none":
            return False, "no standing amendment authority; needs a maintainer decision"
        # in_scope
        if not files:
            return False, "amendment scope cannot be verified (no files declared)"
        for f in files:
            if not any(fnmatch.fnmatch(f, g) for g in self.scope_files):
                return False, (f"amendment touches {f!r}, outside the standing "
                               f"in-scope globs {self.scope_files}")
        return True, ""
