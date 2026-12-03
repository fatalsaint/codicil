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
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

AMEND_SCOPES = ("none", "in_scope", "all")
METERED_MODES = ("deny", "allow")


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
        return cls(
            spend_classes=[str(x) for x in auth.get("spend_classes", [])],
            auto_amend=auto,
            scope_files=[str(x) for x in amend.get("scope_files", [])],
            metered=metered,
            cap_claims=cap,
        )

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
