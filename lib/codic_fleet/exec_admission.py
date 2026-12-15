"""codic_fleet.exec_admission — execution admission moved out of Core.

Core's claim owns the lease transaction and generic integrity only. Model
selection, provider resolution, resource-closure admission, concurrency
admission, family attribution, and window drain resolution are execution
policy: they read capacity.toml and decide whether a claim may run and on
what. They live here and are installed on the Controller as `exec_admission`.

A Core-only controller (no hook) claims with the caller-supplied model and
resources and performs no capacity admission — the declared-mode behavior.
"""
from __future__ import annotations


def admission(c):
    """Return a bound execution-admission hook for Controller `c`.

    hook(state, t, model_id, resources, is_window, is_acceptance) -> dict with
    keys model, provider, resources, family, drains, charge_role,
    resource_restore. Raises codic.controller.Rejection to refuse the claim.
    """
    from codic import eligibility, model as cmodel, resources as res_mod
    from codic import capacity as capacity_mod
    from codic.capacity import usage_from
    from codic.controller import Rejection as _Rejection

    def hook(state, t, model_id, resources, is_window, is_acceptance):
        cap = c.capacity
        provider = None
        explicit = list(resources or [])
        ticket_res = [str(r) for r in (t.contract.get("resources", []) or [])]
        if explicit:
            # A manual claim names its exact resources (low-level protocol).
            res = explicit + [r for r in ticket_res if r not in explicit]
        else:
            # Normal scheduling: role defaults plus the ticket's additions.
            res = list(cap.role_resources(t.role))
            for r in ticket_res:
                if r not in res:
                    res.append(r)
        if bool(t.contract.get("requires_device")):
            # #210: the contract-level device obligation resolves to the
            # fleet's configured lane, so the exclusive resource serializes
            # the attempt and the hooks wrap it.
            dev = cap.device_resource
            if dev and dev not in res:
                res.append(dev)
        sel_model = model_id
        usage = usage_from(state) if cap.enabled else None
        if cap.enabled and (not is_window or is_acceptance):
            # The ticket's execution profile bounds eligibility: an explicitly
            # named model outside the profile is refused, and selection stays
            # within the profile; work waits rather than silently downgrading.
            restricted = eligibility.profile_models(cap, t, t.role)
            prof_name = cmodel.effective_profile(t, cap.profile_default)
            if sel_model is None:
                sel_model = cap.select_model(t.role, usage,
                                             ledger=state.resource_ledger,
                                             restrict=restricted)
                if sel_model is None:
                    if restricted is not None:
                        raise _Rejection(
                            f"no eligible model with capacity for role "
                            f"{t.role!r} under execution profile "
                            f"{prof_name!r} (profile allows "
                            f"{restricted or 'nothing'}; limits, provider "
                            f"or spend refuse the rest)")
                    raise _Rejection(
                        f"no eligible model with capacity for role "
                        f"{t.role!r} (limits, provider or spend)")
            elif restricted is not None and sel_model not in restricted:
                raise _Rejection(
                    f"model {sel_model!r} is not eligible for ticket {t.id} "
                    f"under execution profile {prof_name!r} (eligible: "
                    f"{restricted or 'none'}); refusing rather than silently "
                    f"switching capability class")
            provider = cap.provider_of(sel_model)
            for r in cap.model_resources(sel_model):
                if r not in res:
                    res.append(r)
        if res:
            # reserve the resource dependency closure atomically with the
            # lease; a drained, fenced, or full resource refuses.
            res = cap.resource_closure(res)
            ok, why = res_mod.admit(cap, state.resource_ledger, res)
            if not ok:
                raise _Rejection(f"resource: {why}")
        if cap.enabled and (not is_window or is_acceptance):
            # #173: concurrency is charged by the stage being executed.
            ok, why = cap.admit(capacity_mod.stage_charge(t.role),
                                sel_model, res, usage)
            if not ok:
                raise _Rejection(f"capacity: {why}")
        drains: list[str] = []
        if is_window:
            for r in res:
                if not cap.resource_needs_restore(r):
                    raise _Rejection(
                        f"window resource {r!r} needs restore/health hooks; "
                        f"refusing an unverifiable external window")
                for d in cap.resource_drains(r):
                    if d not in drains and d not in res:
                        drains.append(d)
        family = cap.family(sel_model) if (cap.enabled and sel_model) else ""
        charge_role = (capacity_mod.stage_charge(t.role)
                       if cap.enabled else t.role)
        resource_restore = {r: cap.resource_needs_restore(r) for r in res}
        return {"model": sel_model, "provider": provider, "resources": res,
                "family": family, "drains": drains, "charge_role": charge_role,
                "resource_restore": resource_restore}

    return hook


def install(c):
    c.exec_admission = admission(c)
