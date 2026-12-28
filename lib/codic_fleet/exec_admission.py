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
from . import fleet_capacity as fc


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
            # the attempt and the hooks wrap it. #268: a lane configured
            # `window_scoped = true` is NOT claimed with the assignment -
            # the worker acquires it per workload via `codic-fleet window
            # open/close`, so local engineering proceeds while another
            # ticket holds the device.
            dev = cap.device_resource
            if dev and dev not in res and not cap.resource_window_scoped(dev):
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
                sel_model = fc.select_model(cap, t.role, usage,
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
            provider = fc.provider_of(cap, sel_model)
            for r in fc.model_resources(cap, sel_model):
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
            # Generic slot counting is Core's; per-model and per-provider
            # limits are provider quota semantics checked here in Fleet.
            ok, why = cap.admit(capacity_mod.stage_charge(t.role), usage)
            if not ok:
                raise _Rejection(f"capacity: {why}")
            if sel_model:
                ok, why = fc.model_capacity(cap, sel_model, usage)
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
        family = fc.family(cap, sel_model) if (cap.enabled and sel_model) else ""
        charge_role = (capacity_mod.stage_charge(t.role)
                       if cap.enabled else t.role)
        resource_restore = {r: cap.resource_needs_restore(r) for r in res}
        return {"model": sel_model, "provider": provider, "resources": res,
                "family": family, "drains": drains, "charge_role": charge_role,
                "resource_restore": resource_restore}

    return hook


def slot_admission(c):
    """Return a bound slot-admission hook for worker_start.

    hook(state, ticket, role, model_id, resources) -> provider | None.
    Execution-profile eligibility for the stage, generic slot concurrency,
    per-model/per-provider limits and provider attribution are Fleet
    policy; Core keeps only the durable reservation and resource ledger."""
    from codic import eligibility, model as cmodel
    from codic.capacity import usage_from
    from codic.controller import Rejection as _Rejection

    def hook(state, t, role, model_id, res):
        # The ticket's execution profile bounds non-claim workers too
        # (reviewers/approvers): a launch on an ineligible model is refused
        # before any spend happens.
        if t is not None and model_id:
            restricted = eligibility.profile_models(
                c.capacity, t, role)
            if restricted is not None and model_id not in restricted:
                raise _Rejection(
                    f"model {model_id!r} is not eligible to "
                    f"{eligibility.stage_for_role(role) or role} {t.id} under "
                    f"execution profile "
                    f"{cmodel.effective_profile(t, c.capacity.profile_default)!r} "
                    f"(eligible: {restricted or 'none'})")
        cap = c.capacity
        if not cap.enabled:
            return None
        usage = usage_from(state)
        ok, why = cap.admit(role, usage)
        if not ok:
            raise _Rejection(f"capacity: {why}")
        if model_id:
            ok, why = fc.model_capacity(cap, model_id, usage)
            if not ok:
                raise _Rejection(f"capacity: {why}")
            return fc.provider_of(cap, model_id)
        return None
    return hook


def stage_policy(c):
    """Return a bound stage-policy hook for verdict/approve.

    hook(role, model_id, family, ticket, action) -> resolved family.
    Execution-profile eligibility and model-family independence are Fleet
    policy. Identity self-certification (no self-review/self-approval) is an
    authority rule and stays in Core. Kernel family/pairing independence is
    the v2-compat profile: in declared mode independence is a declared
    precondition evaluated against recorded facts, not a kernel rule."""
    from codic import eligibility, model as cmodel
    from codic.controller import Rejection as _Rejection

    def hook(role, model_id, fam, t, action):
        if model_id:
            restricted = eligibility.profile_models(c.capacity, t, role)
            if restricted is not None and model_id not in restricted:
                raise _Rejection(
                    f"model {model_id!r} is not eligible to {action} {t.id} "
                    f"under execution profile "
                    f"{cmodel.effective_profile(t, c.capacity.profile_default)!r} "
                    f"(eligible: {restricted or 'none'})")
        cap = c.capacity
        if not cap.enabled or c.policy.precond_mode == "declared":
            return fam
        if str(t.contract.get("kind", "")) == "validation":
            # A window has no implementer model to separate from; identity
            # independence in Core still applies.
            return fam
        indep = cap.independent_of(role)
        if not indep:
            return fam
        targets = []
        if "implementer" in indep:
            targets.append(("implementer", t.impl_model, t.impl_family))
            # #243 (maintainer ruling): a SUBSTANTIVE integration delta makes
            # the DELTA author a party too. Pairing against only the original
            # implementer let the resolver's own family bless the resolver's
            # own delta (fleet T17: d5fca7 reviewed and approved by the same
            # model that authored the resolution).
            integ = t.integration or {}
            # #243: the delta author is a party for ANY recorded delta -
            # mechanical too. Mechanical carry keeps the prior verdict (no
            # re-review), but the ruling's incident was an APPROVAL from the
            # delta author's family: self-blessing is refused either way.
            if (c.policy.pairing_covers_deltas and integ.get("resolved")
                    and integ.get("delta_family")):
                targets.append(("delta author",
                                integ.get("delta_model"),
                                integ.get("delta_family")))
        if "reviewer" in indep and t.review:
            targets.append(("reviewer", t.review.get("model"),
                            t.review.get("family")))
        for tname, t_model, t_family in targets:
            decision = fc.pairing(cap, model_id, t_model)
            if decision == "prohibited":
                raise _Rejection(f"{role} independence violated: pairing "
                                 f"against {tname} model {t_model!r} is "
                                 f"prohibited")
            if decision == "permitted":
                continue   # explicit authorization: no ancestry inference
            if cap.strict_family_separation:
                if not fam:
                    raise _Rejection(f"cannot verify {role} independence: "
                                     f"actor model family unknown")
                if t_family and fam == t_family:
                    raise _Rejection(f"{role} independence violated: strict "
                                     f"family separation, {fam!r} matches "
                                     f"{tname}")
        return fam
    return hook


def family_of(c):
    """Return a bound model->family resolver (the family map is Fleet policy;
    Core records only what a caller states or this map resolves)."""
    def hook(model_id):
        if not c.capacity.enabled or not model_id:
            return ""
        return fc.family(c.capacity, model_id)
    return hook


def install(c):
    c.exec_admission = admission(c)
    c.slot_admission = slot_admission(c)
    c.stage_policy = stage_policy(c)
    c.family_of = family_of(c)
    # The monetary "authority" blocker (role has only metered models and no
    # spend authority) is Fleet semantics registered on Core's blocker view.
    from codic import blockers as _blockers
    from .attloop import attempt_loop_blocker
    from .spend import authority_blocker
    for det in (authority_blocker, attempt_loop_blocker):
        if det not in _blockers.EXTRA:
            _blockers.EXTRA.append(det)
