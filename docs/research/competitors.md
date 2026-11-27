# Software-factory competitive landscape

Source: [varun1505/awesome-software-factories](https://github.com/varun1505/awesome-software-factories)
(CC0, ~104 stars), open-source factories section plus adjacent sections; star counts pulled live
from the GitHub API 2026-11-14. Companion to `comparison.md` (design-time spec tools: EGM,
Spec Kit, OpenSpec, Superpowers).

Codicil's claimed ground, restated for scoring: run-time fleet state in git (law/census,
generated board, tickets, evidence), append-only ledger, named agents on herdr/tmux panes,
wake mechanisms (report-back, armed watchdog), hash-pinned gates, holdout scenarios, budget
enforcement, and a mechanical invariant checker (I1-I12) over the whole state tree.

## Direct competitors (end-to-end factories with standing fleets)

| repo | stars | what it is | overlap with Codicil | what it lacks |
| --- | --- | --- | --- | --- |
| gastownhall/gastown | 18.8k | Yegge's orchestrator: Mayor dispatches 20-30 agents, Witness/Deacon supervise, Beads as memory | standing named fleet, role hierarchy, supervision, persistent memory | Beads is a task DB, not a tamper-evident ledger; no invariant checker over state; no holdouts; no watchdog wake |
| openai/symphony | 28.1k | OpenAI's spec + Elixir reference impl; the issue tracker is the control plane | ticket-driven dispatch, isolation, autonomous runs | external tracker owns state; no gates/holdouts/ledger; reference impl, not a product |
| superplanehq/superplane | 10.1k | self-hostable orchestrator; loops failed runs back with context | reconciliation loop, approvals, CI coordination | no fleet law/census, no mechanical invariants, no holdouts |
| gastownhall/beads | 28.7k | git-backed dependency-aware issue tracker as agent memory | competes for the ticket/queue layer directly | queue only: no gates, review separation, wake, checker |
| helixml/helix | 831 | fleet on your infra, sandboxed desktops, spec-driven kanban | fleet + shared board + own-infra | board is UI state, not auditable law; no ledger/checker |
| Runfusion/Fusion | 1.3k | kanban, plan-review-execute gates, per-task worktrees, hierarchical missions | gates + board + fleet | gates are workflow stages, not hash-pinned; no holdouts/ledger |
| jonwiggins/optio | 1.1k | K8s-style reconciliation control plane, tickets to merged PRs, long-lived agents | control-plane framing, long-lived agents | reconciles tickets, not state invariants; no wake/holdout/ledger |
| owainlewis/machinist (+ mitkox/esf fork, 228) | 535 | worker-fleet infra, ticket queue into isolated workspaces; ESF adds Temporal + microVMs + verification gates | worker fleet, queue, verification gates | no law/board/ledger layer; gates are pipeline stages |
| doordash-oss/agentic-orchestrator | 129 | deterministic gated phases, concurrent workflows, one desktop workspace | gated phases, supervision | phase gates only; no persistent fleet state in repo |
| the-open-engine/zeroshot | 2.2k | planner/implementer loop, independent validators, runs until verified | independent verification, reproducible failure reports | no standing fleet, no state tree, no wake |
| bastani-inc/atomic | 883 | process as explicit graph of stages, checks, approval gates | explicit gates over trust | graph engine; no fleet state, ledger, or holdouts |
| pullboard-dev/pullboard | 823 | agents build against approved spec; separate agent verifies the exact commit before merge | review/approval separation, commit-pinned verification | per-PR scope; no census/law/watchdog |
| mosonlab/anneal | 196 | agent chains, two independent reviewers before merge | review separation | local chains, no fleet state layer |
| RenseiAI/donmai-libraries | 66 | "multi-agent fleet management for coding agents" | the exact phrase | early traction; no evidence of invariant checking |

## Feature-level competitors (each threatens one Codicil mechanism)

- **Holdout scenarios** - DUBSOpenHub/dark-factory (26): "sealed-envelope" testing so agents
  cannot see the tests they must pass. Same idea as our scenarios/ directory; small project,
  but the concept is no longer ours alone.
- **Tamper-evident ledger** - sipyourdrink-ltd/bernstein (1.2k): signed, tamper-evident audit
  chain for a zero-LLM scheduler; chainloop-dev/chainloop: signed policy-checked evidence in
  git; yylo-dev/yylo: kanban board kept in a git-native ledger. Our hash-chained ledger is
  now a contested feature, not a novelty.
- **Law + mechanical checker** - nicolasmelo1/software-factory (44): every rule written twice,
  once as prose, once as an enforced check with a mutation test proving it fires. The closest
  idea to our law lines + I1-I12 checker; no evidence it checks the whole state tree
  (census, board, roster, gates) rather than per-rule pairs.
- **Budget enforcement** - avelikiy/great_cto (115): spending caps refuse rather than warn;
  Keesan12/martin-loop: budget caps + signed run receipts.
- **Cross-model review gates** - marcusrig/turbo-flow rig-lite: reviewer must be a different
  model family and return a parseable verdict; Sno Station: every review goes to a different
  agent than the author.
- **Persistence/resume** - bifrost5/foundry (12): resumes across multi-day projects; herdr
  itself: sessions survive reboot.
- **Mechanical completion verification** - first-fluke/oh-my-agent: independent judges
  re-verify completion claims instead of trusting agent narration (our done-ticket evidence
  rule, hook-shaped).

## Adjacent layers that could move into ours

- **herdr (51.0k)** - our primary backend. Owns agent terminals, survives reboot, agents
  spawn panes and message over a socket API. If it grows a state/law layer it subsumes
  Codicil's runtime half. Complementary today; the most credible stack-creep threat.
- **tmux fleet managers** (NTM, ccmux, Claude Squad, ReevesAgents, ai-devkit) - overlap only
  with our tmux backend; none carries repo state, gates, or a checker.
- **Beads (28.7k)** - if Beads adds gates/holdouts it occupies our ticket layer with a huge
  head start. gas-city (1.5k) repackages Gas Town parts as an SDK, pushing the same model.
- **Design-time spec tools** (Spec Kit, OpenSpec, Superpowers, EGM) - covered in
  comparison.md; they feed Codicil, they do not compete with it.

## Whitespace: no entry in the list has

1. A durable wake mechanism: report-back plus armed watchdog timers that wake a named agent
   with the target's live state. Closest: paperclip (agents wake on heartbeats), Sortie (stall
   detection). Neither is a cancellable, census-visible timer bound to fleet state.
2. A mechanical invariant checker over the entire state tree (law shape, ledger chain,
   census, board, roster, gates, evidence, budgets) - as opposed to per-rule or per-PR checks.
3. Law lines as owned, dated, counterexample-bearing clauses that tickets and dispatches must
   cite.
4. The combination: holdouts + hash-chained ledger + wake/watchdog + whole-tree checker in one
   git-native, human-readable state layer with no database.

## Adoptable features (ranked by fit: mechanical, git-native, stdlib)

1. Cross-family review verdict (rig-lite, Sno Station) - invariant: reviewer/approver model
   family differs from the implementer's for the ticket; verdicts parseable
   `verdict: approve|revise`. Per-role models already exist in codic.toml. ~20 lines in check.py.
2. File-overlap invariant (Wit, foremerge, Concord MCP) - two tickets in doing/review with
   intersecting `files:` fail check; board flags the collision. Data already in frontmatter;
   resource windows only cover exclusive resources like gpu. ~15 lines.
3. Commit-pinned evidence (Pullboard, MartinLoop) - done tickets cite commit SHAs; check
   verifies existence via `git cat-file -e`. Closes the gap where I7 accepts verdict prose.
4. Red fixture per invariant (nicolasmelo1/software-factory) - every Ixxx gets a failing
   smoke fixture proving the checker fires. Partially exists; formalize and fill gaps.
5. Merge queue (claude-code-merge-queue, yylo) - FIFO serialization of landings from parallel
   worktrees; matters because implementer count defaults to 3.
6. Liveness classification + permission-pending wake (ness, Sortie, Omnara, frankenterm) -
   extend the watchdog from pure timer to pane-state-aware: wake the orchestrator when an
   agent blocks on a permission prompt. herdr socket API exposes pane state; tmux via
   capture-pane heuristics. Deepens our moat rather than copying a dashboard.
7. Optional signed ledger entries (bernstein, chainloop) - `--sign` via ssh-keygen/gpg when
   configured; check verifies. Hash chain already deters casual tampering; this is the
   adversarial-grade upgrade.

Rejected as anti-Codicil: reconciliation daemons (optio, superplane) - board is
regenerated-on-command by design; run replay/recording (OrcaReplay, Tracekit-box) - the
ledger records decisions, not transcripts; quota rotation (Claudexor) - provider plumbing,
not state law; web dashboards (most session managers) - the board is rendered for agents in
a terminal; heartbeat claim protocols (paperclip) - pull-claiming bypasses orchestrator
dispatch, which is law.

## Verdict

Codicil's real competition is Gas Town (fleet + roles + memory, 18.8k) for the mindshare of
"standing agent fleet with named roles", and Symphony (28.1k, OpenAI) for "tracker-driven
autonomous runs". Neither has our enforcement half: the checker, the ledger chain, holdouts,
and the watchdog. The traction threat is not a factory at all but herdr (51.0k) and Beads
(28.7k) occupying our adjacent layers; both could grow toward the middle. Feature-level,
bernstein (ledger), dark-factory (holdouts), and nicolasmelo1/software-factory (law+check)
each prove one of our mechanisms has demand, and none of them has the rest.
