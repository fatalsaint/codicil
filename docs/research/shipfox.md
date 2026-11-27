# Shipfox (ShipfoxHQ/shipfox)

Researched 2026-11-24 from `git clone --depth 1 https://github.com/ShipfoxHQ/shipfox`
(`/tmp/rs-shipfox`, MIT, pnpm/TypeScript monorepo: `apps/`, `libs/`, `infra/`;
shipfox.io docs). Cloud or self-hosted (`compose.yml`).

## 1. What it is

A platform for running coding agents like CI pipelines — "the same platform Stripe,
Spotify and Uber built." Workflows live as YAML in the repo and mix agent steps,
shell steps, and gates; triggers are tickets, PRs, alerts, failed checks, or
schedules; runs execute on isolated runners with full logs and per-run cost;
results arrive as reviewable PRs, and a comment resumes the workflow. "Shippy AI"
watches runs and proposes workflow improvements (new workflow, step fix, cheaper
model for a step, dependency caching) as PRs the team approves.

## 2. Mechanism inventory

| mechanism | file | what it does |
| --- | --- | --- |
| gate = check + restart, separated | `apps/docs/content/docs/understand/feedback-loops.mdx`, `examples/workflow-schema/gate.yml` | `gate.success` is the pass expression; `gate.on_failure.restart_from` names the step to re-run; files persist across the loop so the agent continues from its own changes; docs stress keeping retries "safe and limited" (bounded loop attempts) |
| trigger surface | README, workflow schema docs | ticket/PR/alert/failed-check/schedule events start runs |
| mixed steps | workflow schema | agent steps (model decides) beside `run:` steps (exact commands); per-step model choice |
| run observability + cost | README, `libs/api/*` | full log + cost per run; team dashboards |
| comment-resume | README diagram/flow | a PR comment resumes a finished workflow run |
| Shippy improvement loop | README §improves itself | meta-agent proposes workflow edits as PRs; human approves; platform then runs the better version |
| repo governance docs | `DESIGN.md`, `PRODUCT.md`, `WRITING.md`, `AGENTS.md`, `cubic.yaml`, `publication-closure.json` | the repo itself engineered with design/product/voice contracts and a publication-closure manifest |

## 3. Against Codicil

| mechanism | verdict |
| --- | --- |
| gate check separated from bounce rule | have-it — pinned gate = check; reviewer rejection + re-dispatch = restart; but Codicil's rejection loop is UNBOUNDED (same gap Archon exposed) |
| bounded loop attempts | gap — no attempt cap on implement↔review cycles (see archon.md take 2; shipfox independently lands on the same rule) |
| triggers (alerts, checks, schedules) | wrong-shape now — Codicil is event-pulled by the orchestrator session; only the watchdog timer exists; an event daemon is the line Codicil doesn't cross |
| per-step model, mixed steps | have-it — role models in `codic.toml`, gates are exact commands |
| cost per run | gap, unfixable client-side — neither herdr nor tmux reports provider spend; dispatch budget declarations are the control |
| comment-resume | have-it, stronger — wake messages + claims re-enter work at file truth, not run state |
| Shippy meta-improvement | same posture, different mechanism — Codicil's agents propose Law/skill changes and only the maintainer merges (Law owner tag); an agent editing the fleet's own law files autonomously is what the approver split exists to prevent |
| hosted runners, dashboards, Slack | wrong-shape — panes + board are the runtime and UI |

## 4. Takes

1. **Bounded fix loops, confirmed (take — same as archon.md take 2)** — evidence: `feedback-loops.mdx` ("keep these retries safe and limited") + Archon's "every loop has a round limit." Two independent platforms shipping the same rule; the counter + warn-at-2 rejected-rounds plan in the Archon note now has double evidence. Promote it above maybe-status when the batch ships.
2. **Gate bounce vocabulary (fold into archon.md take 3)** — evidence: gate.yml `success`/`on_failure` split. When the merge-queue in-scope/out-of-scope split lands, record bounces as ledger kinds (`bounce(scope)`, `bounce(flaky, rerun-1)`) mirroring the check/restart separation so flakiness counts are greppable.

## 5. Non-takes

- **YAML workflow engine with `restart_from`** — process-as-graph executed by a daemon; Codicil keeps the graph in Law + role skills and the execution in file states an LLM session drives.
- **Event-trigger platform (alerts, webhooks)** — needs a resident listener; Codicil's timers are per-arm detached processes, deliberately finite.
- **Shippy autonomous workflow-editing** — the improvement loop's PRs would target exactly the files (law, skills, gates) that Codicil reserves to the maintainer by design.
- **Hosted cloud, cost dashboards, Slack community machinery** — commercial platform surface, nothing file-state about it.
- **`publication-closure.json`-style manifests** — Codicil's clone + `bin/codic` resolve everything from git.

**One-line verdict:** a well-built third instance of the platform archetype (Archon's commercial cousin); the only transferable rules are the two its docs and Archon's constitution agree on — bound your loops, separate the check from the bounce.
