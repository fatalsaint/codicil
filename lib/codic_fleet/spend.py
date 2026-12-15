"""codic_fleet.spend — monetary admission and costing (moved out of Core).

Core owns the durable, generic reservation ledger and the atomic claim
transaction; it carries no monetary vocabulary and no model/cost policy.
This module is the Fleet-side policy that decides, for a metered claim, which
[budget.caps.*] apply, what the estimated cost is, and what reservations the
claim must hold. It returns a reservation spec (cap_locks) that Core folds
atomically with the lease, or raises Rejection to refuse admission.

Installed on the Controller as `spend_admission` by the Fleet runner (and by
tests that exercise the V2 budget path). A Core-only project installs nothing:
its claims carry no monetary reservations (declared-mode behavior).
"""
from __future__ import annotations

from codic import model
from codic.fs import now_utc
from codic.budgets import instance_key

from . import costing
from . import fleet_capacity as fc


class Rejection(Exception):
    """Re-raised from the Core rejection type so the caller's transaction
    treats a monetary refusal exactly like any other claim rejection."""


def metered_claims(c, state) -> int:
    """Conservatively reserved metered spend: active claims on metered
    models. Derived from the journal, so a restart recomputes it exactly."""
    if not c.capacity.enabled:
        return 0
    return sum(1 for t in state.tickets.values()
               if t.status == "implementing" and t.model
               and fc.is_metered(c.capacity, t.model))


def authority_blocker(state, *, capacity, policy) -> list:
    """Fleet's monetary blocker for Core's derived blocker view: a ready
    ticket whose role has only metered/unknown models and no standing spend
    authority. Registered on codic.blockers.EXTRA at Fleet composition."""
    from codic import blockers, model as cmodel
    out = []
    if not capacity.enabled:
        return out
    for t in state.tickets.values():
        if not cmodel.is_ready(state, t):
            continue
        usable = [m for m in capacity.role_models(t.role)
                  if fc.model_usable(capacity, m)]
        if usable and all(not policy.authorize_spend(fc.model_cost(capacity, m))[0]
                          for m in usable):
            out.append(blockers._condition(
                "authority", f"ticket {t.id}", "high",
                f"role {t.role!r} has only metered/unknown models and no "
                f"standing spend authority",
                tickets=[t.id],
                evidence={"role": t.role, "models": usable,
                          "costs": {m: fc.model_cost(capacity, m) for m in usable}},
                actions=[{"label": "grant spend authority or assign a free model",
                          "command": "codic policy"}],
                seed={"role": t.role, "models": sorted(usable)}))
    return out


def admission(c):
    """Return a bound admission hook for Controller `c`.

    Signature: hook(state, t, sel_model, declared) -> cap_locks dict.
    Raises codic.controller.Rejection to refuse the claim.
    """
    from codic.controller import Rejection as _Rejection

    def hook(state, t, sel_model, declared):
        cap, policy = c.capacity, c.policy
        # authority laws may restrict which cost classes may run (mechanical,
        # separate from policy): a spending_class law caps the cost classes.
        if sel_model:
            from codic import laws
            auth = laws.authority_spend_classes(laws.load(c.f.laws_dir))
            cost = fc.model_cost(cap, sel_model)
            if auth is not None and cost != "free" and cost not in auth:
                raise _Rejection(
                    f"authority law: cost class {cost!r} not permitted "
                    f"(allowed {sorted(auth)})")
        # monetary authority + budget headroom (separate from concurrency)
        if fc.is_metered(cap, sel_model):
            ok, why = policy.authorize_spend(fc.model_cost(cap, sel_model))
            if not ok:
                raise _Rejection(f"authority: {why}")
            if not declared:
                ok, why = policy.budget_allows(True, metered_claims(c, state))
                if not ok:
                    raise _Rejection(f"budget: {why}")
        # spend caps: bounded ceilings. A metered claim matches the caps
        # scoped to its ticket/profile/model; it reserves its estimated cost
        # against the window instance and is refused when the cap is
        # exhausted or the estimate exceeds the remaining budget. Unknown
        # cost fails closed unless the cap explicitly allows it.
        if declared:
            return {}
        cap_locks: dict[str, dict] = {}
        if fc.is_metered(cap, sel_model):
            prof = model.effective_profile(t, cap.profile_default)
            matching = policy.caps_for(ticket=str(t.id), profile=prof,
                                       model=sel_model)
            if policy.require_cap and not matching:
                raise _Rejection(
                    f"budget: metered model {sel_model!r} needs an open spend "
                    f"cap; no [budget.caps.*] matches ticket {t.id} "
                    f"profile {prof!r} (default-deny)")
            est = float(cap.models.get(sel_model, {}).get("est_usd", 0) or 0)
            today = now_utc()[:10]
            for cname, cc in sorted(matching.items()):
                ckey = instance_key(cname, cc["window"], str(t.id),
                                    t.lease_epoch + 1, today)
                ce = state.budgets.get(ckey) or {}
                if ce.get("exhausted"):
                    raise _Rejection(
                        f"budget: cap {cname!r} exhausted at "
                        f"{ce.get('spent_usd', 0)} USD / "
                        f"{ce.get('spent_tokens', 0)} tokens ({ckey})")
                if cc["limit_usd"] and est > 0:
                    remaining = cc["limit_usd"] - ce.get("spent_usd", 0.0) \
                        - ce.get("reserved_usd", 0.0)
                    if est > remaining + 1e-9:
                        raise _Rejection(
                            f"budget: estimated cost {est} USD for "
                            f"{sel_model} exceeds the remaining "
                            f"{round(remaining, 6)} USD of cap {cname!r}")
                if not cc["allow_unknown"] and not costing.cost_reportable(
                        cap, sel_model):
                    raise _Rejection(
                        f"budget: cap {cname!r} requires readable cost; no "
                        f"cost reader for agent kind "
                        f"{fc.agent_kind(cap, sel_model)!r} (set allow_unknown "
                        f"only for trusted free-tier keys)")
                cap_locks[cname] = {"key": ckey, "est": est,
                                    "window": cc["window"],
                                    "limit_usd": cc["limit_usd"],
                                    "limit_tokens": cc["limit_tokens"],
                                    "on_exhaustion": cc["on_exhaustion"]}
        return cap_locks

    return hook


def install(c):
    """Attach the monetary admission hook to a Controller."""
    c.spend_admission = admission(c)
