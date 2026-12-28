# Design: revision and fact invalidation semantics (Phase 2)

Status: design deliverable, implemented on `phase5-policy-lifecycle` (validation green; see `docs/validation/PRE-CUTOVER-ACCEPTANCE.md`).
Depends on: `policy-authority.md`. Companion: `knowledge-model.md`.

## 1. Principle

Historical facts are immutable. Eligibility is computed, never stored. A fact
satisfies a current requirement only when its recorded binding matches what the
requirement demands now. Changing a revision therefore never edits history; it
changes which historical facts still count.

## 2. The binding tuple

Every recorded fact pins the components that exist at its recording:

```
binding = { ticket, contract_digest, contract_rev, commit,
            evidence_digest, policy_revision, integration_target }
```

Absent components are null and simply cannot match a requirement that names
them.

## 3. Change events and their effect

| Change | Journaled event | Effect on fact eligibility |
|---|---|---|
| New submission / resubmission | `submit` (new commit) | Facts bound to the prior commit no longer satisfy `bound=current_revision` requirements |
| Contract amendment | `ticket.amend` (rev bump, new digest) | Facts bound to the prior contract digest fail `bound=current_contract` requirements (qualification, pinned contract) |
| Evidence change | `submit` / `evidence.attach` (new digest) | With `bound=current_evidence_pair`, a verdict binds to (commit, evidence); a new evidence digest rebinds the requirement to a fresh verdict |
| Integration target moved | recorded by Fleet's integration attempt | Integration/check facts bound to a stale target commit do not satisfy current-target requirements; re-evaluation required before publish |
| Policy revision change | `policy.apply` | Prospective only (§policy-authority 5); no automatic fact invalidation |
| Policy revocation | `policy.revoke` | Named fact classes become ineligible going forward, with audit |

## 4. Binding strictness is policy, not kernel law

The `bound` argument on each precondition selects strictness:

- `current_revision`: commit must equal the ticket's current commit.
- `current_contract`: contract digest must equal the current digest.
- `current_evidence_pair`: commit and evidence digest pair must match; this is
  where today's #252 evidence-rebased resubmission behavior lives once
  hardcoded logic leaves the kernel.
- `any`: historical fact suffices (rare; for facts like "a decision was made").

Ninox's policy pack selects the strictness that reproduces current behavior.
A project that wants looser rules declares looser rules.

## 5. Immutability and audit rules

- Invalidation is never deletion or mutation. Superseded-binding facts remain
  in the journal, remain visible in `codic events` and history queries, and
  are simply not counted by current-requirement evaluation.
- Every transition evaluation records which facts it counted and which it
  refused as stale-bound, so "why was this refused" is answerable from the
  journal alone.
- Deterministic replay is unaffected: eligibility is a pure fold of the same
  events.

## 6. Scope enforcement relocation without weakening

Today: Core scans changed paths against declared `files` before merge and
fails closed. After relocation:

1. Fleet performs the mechanical scan in the execution environment (it owns
   the worktree and the commit).
2. Fleet records `scope_check(pass|fail, changed_paths_digest, bound=commit)`
   under the `scope_check.record` authority.
3. The project's precondition on `done`/integration includes
   `scope_check_passed(bound=current_revision)`.
4. Core refuses the transition without a passing, correctly bound check.

Net effect: the scan still happens mechanically, the result is still bound to
the exact revision, the refusal is still deterministic, and the authority to
record the check is separated from the authority to integrate. The guarantee is
relocated, not weakened. The same pattern covers gate re-runs (`check_passed`)
and acceptance windows.

Per ADR 0001 Amendment B, from Phase 5 this enforcement is project-declared
rather than kernel-default: a project that wants scope enforcement declares the
`scope_check_passed` precondition and protects the files it cares about; a
project that does not, imposes nothing on its agents. The relocation mechanism
above is what makes the declared form as strong as the hardcoded form was.

## 7. Interaction with knowledge entries

Knowledge entries are not revision-bound facts; they carry applicability
conditions instead. A decision that becomes wrong because a contract changed is
handled by supersession (a new decision supersedes it), not by automatic
invalidation, because "when is knowledge still true" is an engineering
judgment Core must not make.

## 8. Open questions for review

1. Should `submit` with an unchanged commit but new evidence be expressible
   under `current_revision` too, or is `current_evidence_pair` the only correct
   strictness for evidence-sensitive verdicts (proposal: the latter).
2. Whether integration-target move detection is recorded by Fleet as a fact
   (`target_moved`) or evaluated at evaluation time from git state (proposal:
   Fleet records; Core never touches git).
