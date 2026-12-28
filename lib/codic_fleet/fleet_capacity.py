"""codic_fleet.fleet_capacity — model selection, provider quota semantics,
family map, pairing policy, cost classes and real-agent mapping.

These read the parsed capacity.toml config (codic.capacity.Capacity holds the
data) and answer execution-policy questions. They live in Fleet because they
are execution policy: which model runs which role, which provider quota
binds, which family a model belongs to, which actor/target pairings a
maintainer permitted, what a model costs, and which real launcher string a
model maps to. Core keeps only generic slot counting and resource
reservation (docs/design/core-fleet-interface.md).

Every function takes the parsed `cap` as its first argument; nothing here
mutates it.
"""
from __future__ import annotations

from codic.capacity import Usage


def family(cap, model: str) -> str:
    """The model family map: a model's declared family, defaulting to the
    model name itself."""
    return cap.models.get(model, {}).get("family", model)


def provider_of(cap, model: str) -> str | None:
    return cap.models.get(model, {}).get("provider")


# -- cost classes (monetary authority input; accounting lives in spend) ----
def model_cost(cap, model: str) -> str:
    """Declared cost class for monetary authority/budget, separate from
    concurrency and provider quota. 'free'/'local' need no spend authority;
    'unknown' is never treated as free; any other class (prepaid, metered,
    api, ...) is a metered class requiring standing spend authority."""
    mc = cap.models.get(model, {})
    c = mc.get("cost")
    if c is not None:
        c = str(c)
        return "free" if c in ("free", "local") else c
    if mc.get("paid"):
        return "metered"
    return "free"


def is_metered(cap, model: str) -> bool:
    return model_cost(cap, model) != "free"


# -- provider availability / quota -----------------------------------------
def model_usable(cap, model: str) -> bool:
    """Provider availability, quota state and standing spend authorization
    for the model's cost class. A quota that cannot be measured is 'unknown':
    never a fabricated balance, never enforced."""
    mc = cap.models.get(model)
    if not mc:
        return False
    prov = cap.providers.get(mc.get("provider", ""), {})
    if prov.get("available", True) is False:
        return False
    if prov.get("quota", "unknown") == "exhausted":
        return False
    if mc.get("paid") and not prov.get("spend_authorized", False):
        return False   # no automatic escalation to unauthorized paid
    return True


def model_capacity(cap, model: str, usage: Usage):
    """Per-model and per-provider shared concurrency limits."""
    mc = cap.models.get(model, {})
    if mc.get("limit") is not None and usage.model.get(model, 0) >= int(mc["limit"]):
        return False, f"model {model} at concurrency limit {mc['limit']}"
    prov = provider_of(cap, model)
    pc = cap.providers.get(prov, {}) if prov else {}
    if pc.get("limit") is not None and usage.provider.get(prov, 0) >= int(pc["limit"]):
        return False, f"provider {prov} at shared concurrency limit {pc['limit']}"
    return True, ""


def model_resources(cap, model: str) -> list[str]:
    """Managed services/resources a model depends on, via the model or its
    provider. A worker using such a model holds these for its lifetime."""
    mc = cap.models.get(model, {})
    out = [str(r) for r in (mc.get("depends_on") or [])]
    prov = provider_of(cap, model)
    if prov:
        out += [str(r) for r in
                ((cap.providers.get(prov) or {}).get("depends_on") or [])]
    seen, deduped = set(), []
    for r in out:
        if r not in seen:
            seen.add(r)
            deduped.append(r)
    return deduped


# -- pairing policy ----------------------------------------------------------
def _match(pattern: str, model: str | None, family_of) -> bool:
    if pattern in ("*", None, ""):
        return True
    if pattern.startswith("family:"):
        fam = pattern.split(":", 1)[1]
        return bool(model) and family_of(model) == fam
    return bool(model) and model == pattern


def pairing(cap, actor_model: str | None, target_model: str | None):
    """Explicit maintainer decision for an (actor, target) pairing:
    'permitted', 'prohibited', or None when no rule matches. The first
    matching rule wins; a prohibited rule is never overridden."""
    for pr in cap.pairings:
        if (_match(pr.get("actor"), actor_model, lambda m: family(cap, m))
                and _match(pr.get("target"), target_model,
                           lambda m: family(cap, m))):
            return pr.get("decision")
    return None


# -- model selection ---------------------------------------------------------
def select_model(cap, role: str, usage: Usage,
                 differ_families: set[str] | None = None,
                 ledger: dict | None = None,
                 restrict: list[str] | None = None) -> str | None:
    """First eligible model for the role: usable provider/quota/spend, its
    managed resources free, family differs where required, and within
    model/provider concurrency. `restrict` (an execution profile's ordered
    eligible list) replaces the role's declaration order as the preference
    AND bounds eligibility: when no restricted model is usable, the answer
    is None (hold) — the ticket never silently downgrades outside its
    profile."""
    differ_families = differ_families or set()
    order = cap.role_models(role) if restrict is None else list(restrict)
    for m in order:
        if not model_usable(cap, m):
            continue
        if ledger is not None and any(
                not cap.resource_usable(r, ledger)
                for r in model_resources(cap, m)):
            continue
        if family(cap, m) in differ_families:
            continue
        ok, _ = model_capacity(cap, m, usage)
        if not ok:
            continue
        return m
    return None


# -- real coding-agent mapping (V1 [coding_agents]/[agents] vocabulary) ---
def agent_model(cap, model: str):
    """The upstream model string a real launcher receives for this logical
    model (e.g. 'opencode-go/deepseek-v4.1-flash#low'). None means the
    deployment did not bind a real agent model to this logical model."""
    return cap.models.get(model, {}).get("agent_model")


def agent_kind(cap, model: str) -> str:
    """Which [coding_agents.<kind>] launcher runs this logical model."""
    mc = cap.models.get(model, {})
    return str(mc.get("agent") or cap.coding_agent_default or "")


def coding_agent(cap, kind: str) -> dict:
    return dict(cap.coding_agents.get(kind, {}))


def real_agent_ready(cap) -> bool:
    """True only when every role model can be launched by a configured
    real agent launcher (launch + agent_model). A production run must
    fail closed rather than silently fall back to mock workers."""
    for name in cap.models:
        if not agent_model(cap, name):
            return False
        kind = agent_kind(cap, name)
        if not kind or not coding_agent(cap, kind).get("launch"):
            return False
    return bool(cap.models) and bool(cap.coding_agents)
