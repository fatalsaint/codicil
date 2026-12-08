"""codic.capacity — the dynamic generic worker-pool capacity model (SPEC 7).

Worker slots are fungible execution capacity, never fixed per-role seats. This
module loads the pool configuration and answers two questions used by the
runner and the controller:

  select_model(role, usage, differ_families)
      the first eligible model for a role that has capacity, a usable provider,
      satisfies spending authorization, and (for review/approval) whose model
      family differs from the given families. None means "hold" — do not run
      non-independently or on an unauthorized paid model. With `restrict` (an
      execution profile) the restricted list replaces the role order and
      bounds eligibility; no usable restricted model means hold, never a
      downgrade outside the profile.

  admit(role, model, resources, usage)
      whether a new worker for (role, model) with these resources fits every
      independent concurrency limit and leaves its exclusive resources free.

`usage` is always DERIVED from the journal's active leases (see usage_from),
never from an in-memory counter, so a restart recomputes it and a failed or
uncertain launch cannot leak capacity. Concurrency (global/role/model/provider)
is kept strictly separate from provider availability, quota and spending
authorization, which gate eligibility but are not concurrency. A quota that
cannot be measured is "unknown"; it is never a fabricated balance and never a
claim to enforce a limit the provider does not expose.

If no capacity file is present the pool is unconfigured and unlimited: a
deployment that has not declared limits still runs.
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

QUOTA_STATES = ("unknown", "available", "exhausted")

# Lightweight priority classes (Kubernetes PriorityClass at heart): names map
# to integers, higher runs first. `normal` is the default for anything that
# does not name a class.
DEFAULT_PRIORITY_CLASSES = {"low": -100, "normal": 0, "high": 100,
                            "urgent": 1000}
DEFAULT_PRIORITY_CLASS = "normal"

# Execution profiles (SPEC: task-specific model capability selection): named
# maintainer-configured model eligibility AND preference lists per lifecycle
# stage. Distinct from priority: priority orders eligible work, a profile
# restricts which models may do the work. An empty stage list means "no
# restriction beyond the role configuration". A profile never overrides
# dependencies, independence, capacity, policy or spending authority.
DEFAULT_PROFILE = "standard"
PROFILE_STAGES = ("implementation", "review", "approval")


class CapacityError(Exception):
    pass


@dataclass
class Usage:
    global_used: int = 0
    role: dict = field(default_factory=dict)
    model: dict = field(default_factory=dict)
    provider: dict = field(default_factory=dict)
    resources: dict = field(default_factory=dict)   # resource -> count held


ASSESSMENT_ROLES = ("reviewer", "approver")


def stage_charge(role: str) -> str:
    """Which concurrency pool an implement-stage (claim) worker is charged to.

    Issue #173: a ticket's role describes WHO may do the work (eligibility,
    model profiles); the claim itself always runs the IMPLEMENT stage. A
    review-typed ticket implemented through a claim must not consume the
    reviewer pool - one such claim under [roles.reviewer] limit = 1 froze
    every genuine review dispatch and every later claim on that ticket."""
    return "implementer" if role in ASSESSMENT_ROLES else role


def usage_from(state) -> Usage:
    """Derive current concurrency usage and held resources from the durable
    reservation ledger (active worker slots), never from an in-memory counter.
    A slot is held from worker.start / claim until worker.end / the ticket
    leaving implementing / lease expiry, so a restart recomputes it exactly."""
    u = Usage()
    for r in state.reservations.values():
        if r.get("kind") == "window":
            continue        # a validation window is not a worker slot
        u.global_used += 1
        role = r.get("role")
        if role:
            u.role[role] = u.role.get(role, 0) + 1
        if r.get("model"):
            u.model[r["model"]] = u.model.get(r["model"], 0) + 1
        if r.get("provider"):
            u.provider[r["provider"]] = u.provider.get(r["provider"], 0) + 1
        for res in r.get("resources", []) or []:
            u.resources[res] = u.resources.get(res, 0) + 1
    return u


@dataclass
class Capacity:
    global_limit: int | None = None
    roles: dict = field(default_factory=dict)
    models: dict = field(default_factory=dict)
    providers: dict = field(default_factory=dict)
    resources: dict = field(default_factory=dict)
    integration_branch: str = "main"
    integration_gates: list = field(default_factory=list)
    integration_submission_gates: list = field(default_factory=list)
    integration_timeout: int = 300
    harness: dict = field(default_factory=dict)
    coding_agents: dict = field(default_factory=dict)
    coding_agent_default: str = ""
    strict_family_separation: bool = True
    pairings: list = field(default_factory=list)
    notification_command: str = ""
    notification_timeout: int = 30
    priority_classes: dict = field(
        default_factory=lambda: dict(DEFAULT_PRIORITY_CLASSES))
    priority_default: str = DEFAULT_PRIORITY_CLASS
    profiles: dict = field(
        default_factory=lambda: {DEFAULT_PROFILE: {
            "implementation": [], "review": [], "approval": [], "escalate_to": ""}})
    profile_default: str = DEFAULT_PROFILE
    max_escalations: int = 1
    # #179: implementation admission requires an explicit architectural
    # qualification bound to the current contract digest, unless the project
    # sets [qualification] required = false. A project without an architect
    # role cannot qualify anything, so enforcement is inert there by design.
    qual_required: bool = True

    @property
    def enabled(self) -> bool:
        return self.global_limit is not None or bool(self.roles)

    @property
    def qualification_enforced(self) -> bool:
        return bool(self.qual_required and self.role_models("architect"))

    @classmethod
    def load(cls, path: Path) -> "Capacity":
        path = Path(path)
        if not path.exists():
            return cls()   # unconfigured -> unlimited
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)
        pool = raw.get("pool", {})
        gl = pool.get("global")
        if gl is not None and int(gl) < 0:
            raise CapacityError("pool.global must be >= 0")
        cap = cls(global_limit=None if gl is None else int(gl))
        cap.roles = {r: dict(v) for r, v in raw.get("roles", {}).items()}
        cap.models = {m: dict(v) for m, v in raw.get("models", {}).items()}
        cap.providers = {p: dict(v) for p, v in raw.get("providers", {}).items()}
        cap.resources = {r: dict(v) for r, v in raw.get("resources", {}).items()}
        integ = raw.get("integration", {})
        cap.integration_branch = integ.get("branch", "main")
        gates = integ.get("gates", [])
        if isinstance(gates, str):
            gates = [gates]
        cap.integration_gates = [str(g) for g in gates]
        # Parity by default (#156): with no explicit list the pre-submit
        # check runs the SAME gates as integration, so a gate can never be
        # first executed after review and approval were spent. A project
        # with slow integration gates (test suites, GPU builds) names its
        # fast deterministic subset here to keep finalize cheap.
        sgate = integ.get("submission_gates", gates)
        if isinstance(sgate, str):
            sgate = [sgate]
        cap.integration_submission_gates = [str(g) for g in sgate]
        cap.integration_timeout = int(integ.get("timeout_secs", 300) or 300)
        if cap.integration_timeout < 1:
            raise CapacityError("integration.timeout_secs must be >= 1")
        cap.harness = dict(raw.get("harness", {}))
        for key in ("idle_grace_secs", "correction_grace_secs"):
            if cap.harness.get(key) is not None:
                try:
                    val = int(cap.harness[key])
                except (TypeError, ValueError):
                    raise CapacityError(f"harness.{key} must be an integer")
                if val < 0:
                    raise CapacityError(f"harness.{key} must be >= 0")
                cap.harness[key] = val
        cap.coding_agents = {k: dict(v) for k, v in raw.get("coding_agents", {}).items()}
        cap.coding_agent_default = str(raw.get("coding_agent", {}).get("default", ""))
        cap.strict_family_separation = bool(
            raw.get("policy", {}).get("strict_family_separation", True))
        cap.pairings = [dict(x) for x in raw.get("pairings", [])]
        notif = raw.get("notifications", {})
        cap.notification_command = str(notif.get("command", "") or "")
        cap.notification_timeout = int(notif.get("timeout_secs", 30) or 30)
        if cap.notification_timeout < 1:
            raise CapacityError("notifications.timeout_secs must be >= 1")
        prio = raw.get("priority", {})
        if not isinstance(prio, dict):
            raise CapacityError("[priority] must be a table")
        classes = prio.get("classes")
        if classes is None:
            classes = dict(DEFAULT_PRIORITY_CLASSES)
        if not isinstance(classes, dict) or not classes:
            raise CapacityError("priority.classes must be a non-empty table")
        parsed: dict[str, int] = {}
        for name, value in classes.items():
            key = str(name).strip()
            if not key:
                raise CapacityError("priority class name must not be empty")
            if isinstance(value, bool) or not isinstance(value, int):
                raise CapacityError(
                    f"priority class {key!r} must map to an integer")
            parsed[key] = int(value)
        if DEFAULT_PRIORITY_CLASS not in parsed:
            raise CapacityError(
                f"priority.classes must include {DEFAULT_PRIORITY_CLASS!r}")
        default = str(prio.get("default", DEFAULT_PRIORITY_CLASS)).strip()
        if default.lower() != DEFAULT_PRIORITY_CLASS:
            raise CapacityError(
                f"priority.default must be {DEFAULT_PRIORITY_CLASS!r}")
        cap.priority_classes = parsed
        cap.priority_default = DEFAULT_PRIORITY_CLASS
        prof = raw.get("profile", {})
        if not isinstance(prof, dict):
            raise CapacityError("[profile] must be a table")
        pclasses = prof.get("classes")
        profiles: dict[str, dict] = {}
        if pclasses is None:
            profiles = {DEFAULT_PROFILE: {"implementation": [], "review": [],
                                          "approval": [], "escalate_to": ""}}
        else:
            if not isinstance(pclasses, dict) or not pclasses:
                raise CapacityError("profile.classes must be a non-empty table")
            for name, entry in pclasses.items():
                key = str(name).strip()
                if not key:
                    raise CapacityError("profile name must not be empty")
                if not isinstance(entry, dict):
                    raise CapacityError(f"profile {key!r} must be a table")
                item = {"implementation": [], "review": [], "approval": [],
                        "escalate_to": ""}
                for stage_key, stage_v in entry.items():
                    stage_key = str(stage_key)
                    if stage_key in PROFILE_STAGES:
                        models_v = stage_v
                        if isinstance(models_v, str):
                            models_v = [models_v]
                        if not isinstance(models_v, list) or any(
                                not isinstance(m, str) or not m.strip()
                                for m in models_v):
                            raise CapacityError(
                                f"profile {key!r}.{stage_key} must be a list "
                                f"of model names")
                        if len(set(models_v)) != len(models_v):
                            raise CapacityError(
                                f"profile {key!r}.{stage_key} repeats a model")
                        item[stage_key] = [str(m) for m in models_v]
                    elif stage_key == "escalate_to":
                        item["escalate_to"] = str(stage_v or "").strip()
                    else:
                        raise CapacityError(
                            f"profile {key!r} has unknown key {stage_key!r}; "
                            f"expected {list(PROFILE_STAGES) + ['escalate_to']}")
                profiles[key] = item
        pdefault = str(prof.get("default", DEFAULT_PROFILE)).strip()
        if pdefault not in profiles:
            raise CapacityError(
                f"profile.default {pdefault!r} is not a configured profile "
                f"({sorted(profiles)})")
        maxesc = prof.get("max_escalations", 1)
        if isinstance(maxesc, bool) or not isinstance(maxesc, int):
            raise CapacityError("profile.max_escalations must be an integer")
        if maxesc < 0:
            raise CapacityError("profile.max_escalations must be >= 0")
        cap.profiles = profiles
        cap.profile_default = pdefault
        cap.max_escalations = int(maxesc)
        qual = raw.get("qualification", {})
        if not isinstance(qual, dict):
            raise CapacityError("[qualification] must be a table")
        rq = qual.get("required", True)
        if not isinstance(rq, bool):
            raise CapacityError("qualification.required must be a boolean")
        cap.qual_required = rq
        cap._validate()
        return cap

    # -- priority classes --------------------------------------------------
    def resolve_priority(self, value) -> tuple[int, str]:
        """Resolve a class name, integer or None (default class) to
        (integer value, canonical class name). Unknown names fail closed."""
        if value is None:
            name = self.priority_default
            return int(self.priority_classes[name]), name
        if isinstance(value, bool):
            raise ValueError("priority must be a class name or an integer")
        if isinstance(value, int):
            return int(value), self.priority_class_name(int(value))
        key = str(value).strip()
        if key in self.priority_classes:
            return int(self.priority_classes[key]), key
        matches = [n for n in self.priority_classes if n.lower() == key.lower()]
        if len(matches) == 1:
            name = matches[0]
            return int(self.priority_classes[name]), name
        try:
            number = int(key)
        except ValueError:
            raise ValueError(
                f"unknown priority {value!r}; classes are "
                f"{sorted(self.priority_classes)} or an integer") from None
        return number, self.priority_class_name(number)

    def priority_value(self, value) -> int:
        return self.resolve_priority(value)[0]

    def priority_class_name(self, value) -> str:
        number = int(value)
        for name in sorted(self.priority_classes):
            if int(self.priority_classes[name]) == number:
                return name
        return str(number)

    # -- execution profiles -------------------------------------------------
    def resolve_profile(self, value) -> str:
        """Canonical profile name for a declared value (None/"" -> default).
        Unknown names fail closed; there is no silent fallback."""
        if value is None or not str(value).strip():
            return self.profile_default
        key = str(value).strip()
        if key in self.profiles:
            return key
        matches = [n for n in self.profiles if n.lower() == key.lower()]
        if len(matches) == 1:
            return matches[0]
        raise ValueError(
            f"unknown execution profile {value!r}; configured profiles are "
            f"{sorted(self.profiles)}")

    def profile_stage(self, name, stage: str) -> list[str]:
        """Ordered preference list for one stage; [] means unrestricted."""
        if stage not in PROFILE_STAGES:
            return []
        return list(self.profiles.get(name or self.profile_default,
                                      {}).get(stage, []))

    def profile_eligible(self, name, stage: str,
                         role_models: list[str]) -> list[str] | None:
        """Ordered eligible models for (profile, stage) intersected with the
        role's configured models (role eligibility is never widened). None
        means the profile does not restrict this stage."""
        listed = self.profile_stage(name, stage)
        if not listed:
            return None
        allowed = set(role_models or [])
        return [m for m in listed if m in allowed]

    def profile_escalate(self, name) -> str:
        """The profile a failed ticket escalates to, or "" when the profile
        chain ends (escalation is opt-in per profile)."""
        return str(self.profiles.get(name or self.profile_default,
                                     {}).get("escalate_to", ""))

    def _validate(self) -> None:
        for role, rc in self.roles.items():
            for m in rc.get("models", []):
                if m not in self.models:
                    raise CapacityError(f"role {role} references unknown model {m!r}")
        for m, mc in self.models.items():
            prov = mc.get("provider")
            if prov and prov not in self.providers:
                raise CapacityError(f"model {m} references unknown provider {prov!r}")
        for p, pc in self.providers.items():
            q = pc.get("quota", "unknown")
            if q not in QUOTA_STATES:
                raise CapacityError(f"provider {p} quota must be one of {QUOTA_STATES}")
        for pr in self.pairings:
            if pr.get("decision") not in ("permitted", "prohibited"):
                raise CapacityError("pairing decision must be 'permitted' or 'prohibited'")
            if "actor" not in pr or "target" not in pr:
                raise CapacityError("pairing needs 'actor' and 'target'")
        for name, item in self.profiles.items():
            for stage in PROFILE_STAGES:
                for m in item.get(stage, []):
                    if m not in self.models:
                        raise CapacityError(
                            f"profile {name} references unknown model {m!r}")
            tgt = item.get("escalate_to", "")
            if tgt and tgt not in self.profiles:
                raise CapacityError(
                    f"profile {name} escalates to unknown profile {tgt!r}")

    # -- model / provider eligibility -------------------------------------
    def family(self, model: str) -> str:
        return self.models.get(model, {}).get("family", model)

    def provider_of(self, model: str) -> str | None:
        return self.models.get(model, {}).get("provider")

    # -- real coding-agent mapping (V1 [coding_agents]/[agents] vocabulary) ---
    def agent_model(self, model: str) -> str | None:
        """The upstream model string a real launcher receives for this logical
        model (e.g. 'opencode-go/deepseek-v4.1-flash#low'). None means the
        deployment did not bind a real agent model to this logical model."""
        return self.models.get(model, {}).get("agent_model")

    def agent_kind(self, model: str) -> str:
        """Which [coding_agents.<kind>] launcher runs this logical model."""
        mc = self.models.get(model, {})
        return str(mc.get("agent") or self.coding_agent_default or "")

    def coding_agent(self, kind: str) -> dict:
        return dict(self.coding_agents.get(kind, {}))

    def real_agent_ready(self) -> bool:
        """True only when every role model can be launched by a configured
        real agent launcher (launch + agent_model). A production run must
        fail closed rather than silently fall back to mock workers."""
        for name in self.models:
            if not self.agent_model(name):
                return False
            kind = self.agent_kind(name)
            if not kind or not self.coding_agent(kind).get("launch"):
                return False
        return bool(self.models) and bool(self.coding_agents)

    def model_cost(self, model: str) -> str:
        """Declared cost class for monetary authority/budget, separate from
        concurrency and provider quota. 'free'/'local' need no spend authority;
        'unknown' is never treated as free; any other class (prepaid, metered,
        api, ...) is a metered class requiring standing spend authority."""
        mc = self.models.get(model, {})
        c = mc.get("cost")
        if c is not None:
            c = str(c)
            return "free" if c in ("free", "local") else c
        if mc.get("paid"):
            return "metered"
        return "free"

    def is_metered(self, model: str) -> bool:
        return self.model_cost(model) != "free"

    def model_usable(self, model: str) -> bool:
        mc = self.models.get(model)
        if not mc:
            return False
        prov = self.providers.get(mc.get("provider", ""), {})
        if prov.get("available", True) is False:
            return False
        if prov.get("quota", "unknown") == "exhausted":
            return False
        if mc.get("paid") and not prov.get("spend_authorized", False):
            return False   # no automatic escalation to unauthorized paid
        return True

    def role_models(self, role: str) -> list[str]:
        return list(self.roles.get(role, {}).get("models", []))

    def role_resources(self, role: str) -> list[str]:
        return list(self.roles.get(role, {}).get("resources", []))

    def independent_of(self, role: str) -> list[str]:
        return list(self.roles.get(role, {}).get("independent_of", []))

    # -- resource policy (generic; no GPU/provider specifics hardcoded) ----
    def resource_capacity(self, name: str) -> int:
        rc = self.resources.get(name, {})
        if rc.get("exclusive"):
            return 1
        return int(rc.get("capacity", 1))

    def resource_exclusive(self, name: str) -> bool:
        return bool(self.resources.get(name, {}).get("exclusive"))

    def resource_deps(self, name: str) -> list[str]:
        return list(self.resources.get(name, {}).get("depends_on", []))

    def resource_hooks(self, name: str) -> dict:
        return dict(self.resources.get(name, {}).get("hooks", {}))

    @property
    def device_resource(self) -> str:
        """#210: the fleet's device lane - the resource a contract with
        `requires_device` must hold for its whole attempt. Declared once
        in capacity.toml ([harness] device_resource = "gpu0") so the
        contract names the obligation, not the machine."""
        return str(self.harness.get("device_resource") or "")

    # -- build-cache GC (#211) --------------------------------------------
    @property
    def cache_root(self) -> str:
        """The fleet's build cache root (the dir holding ``target/`` keyed
        by worktree path). Empty disables the GC sweep."""
        return str(self.harness.get("cache_root") or "")

    def cache_max_bytes(self) -> int:
        """LRU backstop for the cache; 0 means no cap."""
        return int(self.harness.get("cache_max_bytes", 0) or 0)

    def cache_grace_secs(self) -> int:
        """A cache dir touched more recently than this is never deleted
        (external builds touch their target dir continuously)."""
        return int(self.harness.get("cache_grace_secs", 3600) or 3600)

    def cache_gc_interval_secs(self) -> int:
        return int(self.harness.get("cache_gc_interval_secs", 300) or 300)

    def resource_drains(self, name: str) -> list[str]:
        """Resources a window on this resource must suspend and drain first."""
        return [str(r) for r in self.resources.get(name, {}).get("drains", [])]

    def model_resources(self, model: str) -> list[str]:
        """Managed services/resources a model depends on, via the model or its
        provider. A worker using such a model holds these for its lifetime."""
        mc = self.models.get(model, {})
        out = [str(r) for r in (mc.get("depends_on") or [])]
        prov = self.provider_of(model)
        if prov:
            out += [str(r) for r in
                    ((self.providers.get(prov) or {}).get("depends_on") or [])]
        seen, deduped = set(), []
        for r in out:
            if r not in seen:
                seen.add(r)
                deduped.append(r)
        return deduped

    def resource_usable(self, name: str, ledger: dict) -> bool:
        """A model may use a service resource only while it is free/ready and
        not drained or fenced."""
        e = ledger.get(name, {}) if ledger else {}
        if e.get("drained"):
            return False
        return e.get("phase", "free") in ("free", "ready")

    def resource_needs_restore(self, name: str) -> bool:
        h = self.resource_hooks(name)
        return bool(h.get("restore") or h.get("health"))

    def resource_recovery_deadline(self, name: str) -> int:
        return int(self.resources.get(name, {}).get("recovery_deadline_secs", 300))

    def resource_closure(self, names: list[str]) -> list[str]:
        """Transitive dependency closure of the requested resources, deps
        first, deduped. Reserving a resource reserves what it depends on."""
        out: list[str] = []
        seen: set[str] = set()

        def visit(n: str, stack: set[str]):
            if n in seen:
                return
            if n in stack:
                raise CapacityError(f"resource dependency cycle at {n!r}")
            stack = stack | {n}
            for d in self.resource_deps(n):
                visit(d, stack)
            seen.add(n)
            out.append(n)
        for n in names:
            visit(n, set())
        return out

    @staticmethod
    def _match(pattern: str, model: str | None, family_of) -> bool:
        if pattern in ("*", None, ""):
            return True
        if pattern.startswith("family:"):
            fam = pattern.split(":", 1)[1]
            return bool(model) and family_of(model) == fam
        return bool(model) and model == pattern

    def pairing(self, actor_model: str | None, target_model: str | None) -> str | None:
        """Explicit maintainer decision for an (actor, target) pairing:
        'permitted', 'prohibited', or None when no rule matches. The first
        matching rule wins; a prohibited rule is never overridden."""
        for pr in self.pairings:
            if (self._match(pr.get("actor"), actor_model, self.family)
                    and self._match(pr.get("target"), target_model, self.family)):
                return pr.get("decision")
        return None

    def select_model(self, role: str, usage: Usage,
                     differ_families: set[str] | None = None,
                     ledger: dict | None = None,
                     restrict: list[str] | None = None) -> str | None:
        """First eligible model for the role. `restrict` (an execution
        profile's ordered eligible list) replaces the role's declaration
        order as the preference AND bounds eligibility: when no restricted
        model is usable, the answer is None (hold) — the ticket never
        silently downgrades to a model outside its profile."""
        differ_families = differ_families or set()
        order = self.role_models(role) if restrict is None else list(restrict)
        for m in order:
            if not self.model_usable(m):
                continue
            if ledger is not None and any(
                    not self.resource_usable(r, ledger)
                    for r in self.model_resources(m)):
                continue
            if self.family(m) in differ_families:
                continue
            ok, _ = self._model_capacity(m, usage)
            if not ok:
                continue
            return m
        return None

    # -- concurrency admission --------------------------------------------
    def _model_capacity(self, model: str, usage: Usage):
        mc = self.models.get(model, {})
        if mc.get("limit") is not None and usage.model.get(model, 0) >= int(mc["limit"]):
            return False, f"model {model} at concurrency limit {mc['limit']}"
        prov = self.provider_of(model)
        pc = self.providers.get(prov, {}) if prov else {}
        if pc.get("limit") is not None and usage.provider.get(prov, 0) >= int(pc["limit"]):
            return False, f"provider {prov} at shared concurrency limit {pc['limit']}"
        return True, ""

    def admit(self, role: str, model: str, resources: list[str], usage: Usage):
        if self.global_limit is not None and usage.global_used >= self.global_limit:
            return False, f"global worker limit {self.global_limit} reached"
        rc = self.roles.get(role, {})
        used = usage.role.get(role, 0)
        if rc.get("limit") is not None and used >= int(rc["limit"]):
            return False, f"role {role} at concurrency limit {rc['limit']}"
        if self.global_limit is not None:
            reserved = int(rc.get("reserved", 0))
            total_reserved = sum(int(r.get("reserved", 0)) for r in self.roles.values())
            shared = max(0, self.global_limit - total_reserved)
            shared_used = sum(max(0, usage.role.get(n, 0) - int(r.get("reserved", 0)))
                              for n, r in self.roles.items())
            if used >= reserved and shared_used >= shared:
                return False, (f"role {role} reserved capacity {reserved} used and "
                               f"shared pool ({shared}) full")
        if model is not None:
            if not self.model_usable(model):
                return False, f"model {model} not usable (provider/quota/spend)"
            ok, why = self._model_capacity(model, usage)
            if not ok:
                return False, why
        return True, ""
