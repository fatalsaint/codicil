# Acceptance report — real-agent remediation

Date: 2026-12-03. This closes the audit remediation with executable evidence from
a real run in `~/sampler` using `opencode-go/deepseek-v4.1-flash` through Herdr.
No mocks were used in the successful run.

## Verified operator workflow

Commands below were run through the installed `codic` (editable install in a
clean venv: `pip install -e .`; `codic --version` -> `2.0.0-m0`).

| Step | Command | Evidence |
|---|---|---|
| Install | `python -m pip install -e .` | venv `codic --version` works; console script present |
| Init | `codic init` | wrote `capacity.toml`, `policy.toml`, `objectives.toml`, `SPEC.md` |
| Configure | edit `capacity.toml` (models/roles/`[coding_agents]`/`[harness]`) | real agent configured; `real_agent_ready` true |
| Bootstrap | `codic boot --from SPEC.md` | planner agent returned `{"added":["T1","T2"]}`; applied |
| Start | `codic run --backend herdr` | runner launched real `opencode` agents in a dedicated Herdr session |
| Implement | (automatic) | T1 commit `ba1f119`; T2 commit `97108b1`, each in an isolated clone |
| Review | (automatic) | real reviewer `verdict.record` accept, bound to commit |
| Approve | (automatic) | real approver accept |
| Integrate | (automatic) | real `git merge --no-ff`: `e829dc6` (T1), `99fdcb9` (T2) |
| Objective | `codic objectives` | `{"id":"ship","done":["T1","T2"],"met":true,"remaining":0}` |
| Result | `python -m pytest -q` | `1 passed` in the integrated checkout |

## Quiescence

After stopping the runner:

- `codic status` -> `{"counts":{"done":2}}`; no active work.
- `codic blockers` -> `[]`; `codic doctor` -> no projection drift, no quarantined
  resources, `needs_planning: false`.
- Open worker reservations reconstructed from the journal -> `{}` (no leaked
  claims).
- Per-ticket clones left on disk -> none.
- Herdr panes -> back to baseline (1); no leaked panes.
- Working tree -> clean except untracked `SPEC.md`.

## What is real vs simulated

| Capability | Real | Notes |
|---|---|---|
| Event journal, single-writer lock, fencing, idempotency | yes | exercised by the run |
| Planner bootstrap from `SPEC.md` | yes | real `opencode` planner agent |
| Implementer / reviewer / approver | yes | real `opencode` agents, real commits/verdicts |
| Isolated per-ticket checkout + changed-path write scope | yes | clone per ticket outside the repo; scope checked before merge |
| Git integration | yes | `GitMergeBackend`, `--no-ff`, ancestor-verified |
| Objective advancement | yes | derived from integrated tickets; `met: true` |
| Fail-closed real execution | yes | `run`/`boot` refuse herdr without a configured agent |
| `--backend mock` | simulation | explicit dev/test only |
| TUI | absent | allowed by SPEC |

## Audit findings: status

Resolved with evidence above:

- P0 real agent adapter (was MISSING).
- P0 isolated worktrees / write-scope / changed-path verification (was P2).
- P0 install + README (were MISSING).
- Init config scaffold (was PARTIAL).
- Bootstrap from SPEC.md via planning agent (was MISSING).
- Real Git merge wired into the operator path (was SIMULATED).
- Live config reload for capacity/policy (was MISSING; see limitations).
- Top-level `start/pause/resume/drain/stop`, `decisions/decide`,
  `law validate/explain`, `policy validate`, `ticket prioritize`,
  `ticket amend --file`, `plan --from`, `boot`, `planner`, `runner status/stop`.
- Non-numeric ticket ids, unknown-role proposals, agent `PWD` confinement,
  settled-session pane cleanup, and missing contract fields in the projection
  were fixed when the live pilot exposed them.

Still open / not yet exercised live (honest limits):

- Live config reload is implemented (runner re-reads capacity/policy each tick,
  prospective only, last-good on error) but was not stress-demonstrated under a
  deliberate mid-run edit.
- Authority (`spending_class`) and judgment laws are implemented (mechanically
  enforced / injected into prompts) but the live run used a free single-family
  model, so neither was exercised end to end.
- Independence was enforced by agent identity; `strict_family_separation` was
  off because one model family was available.
- Reviewers/approvers run inside the implementer's clone (isolated from the
  operator checkout) rather than a separate sandbox.
- Interrupted-agent recovery, lease expiry, provider exhaustion/fallback, and
  resource windows remain covered by the unit suite, not demonstrated live.
- Worktree isolation uses a clone per ticket (heavier than a linked worktree,
  but required because coding agents resolve linked worktrees to the outer
  project root).
- Security is cooperative: fencing and role authority stop a confused agent,
  not a hostile process with shell access.

## Why the implementer is not in `herdr agent list`

Codicil launches each worker as a plain command in a pane
(`herdr pane run <pane> "codic worker"`), and that wrapper runs `opencode` as a
child. Herdr therefore shows an unnamed agent with `agent_status: unknown`, and
it lives in the dedicated `sampler` session. To see it:

```bash
herdr --session sampler agent list
herdr --session sampler pane list
```

Making it a named, lifecycle-tracked agent would require launching via
`herdr agent start --kind opencode` and prompting it (V1's interactive model)
instead of the current headless wrapper.
