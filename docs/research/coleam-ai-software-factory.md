# coleam00/ai-software-factory

Researched 2026-11-24 from `git clone --depth 1 https://github.com/coleam00/coleam00/ai-software-factory` → `/tmp/rs-aisf` (45 files, MIT). Companion repo to Archon (see archon.md): "All AI work runs through Archon's SDLC pack. This repo supplies the setup, scheduling, project context and ordinary app resources." Python, stdlib-ish, installer + template tree.

## 1. What it is

A per-repo factory installer: PRD → linked issues → parallel agents build, "two
reviewers that did not write it" decide the merge, merged work lands in staging,
customer-journey failures become new issues. Explicitly not a dark factory:
human owns planning and acceptance; "being able to trust a merge you did not
read is the hard half, and most of what is in here exists for that."

## 2. Mechanism inventory

| mechanism | file | what it does |
| --- | --- | --- |
| holdout fence | `template/.factory/hooks/holdout_fence.py` | Claude Code pre/post tool-use hook: only `holdout-writer`/`holdout-verifier` agent types may touch `.factory/holdout/`; refuses by exit 2 on naming, recursive-search-covering, or diff/log/show whose output would include a scenario file (asks git `--name-only` first); the fence itself + settings are uneditable by everyone; post-hook greps results for scenario text and appends leaks to `holdout-exposures.jsonl` in the git dir — unforeseen leaks counted, not invisible; **fails closed** because Claude Code passes calls through when a hook errors |
| mutation self-check | `template/harness/mutations/defects.json`, `bin/selfcheck-mutations.py`, `test-mutation-outcomes.py` | deliberate defects injected into real source on a throwaway copy; each MUST make the gate red; an escape "is a class of bug that can currently merge with nobody reading the diff"; broken anchors report NOT_INJECTED, never silently pass; defect file protected: "a builder that can edit its own defect set can pass it" |
| incidents doc | `docs/incidents.md` | every rule traced to a real failure ("most of what looks like paranoia here is a scar"); flagship: unattended merge left HEAD merged while index/worktree held the pre-merge commit → the next human `git add -A && git commit` silently reverted the merge and pushed; no error ever surfaced |
| protected irreversible actions | `template/FACTORY_RULES.md` | identity/auth/"who may act as whom" changes, data migrations/deletes are never agent-decided; such issues are held for a human |
| resource materialization | `template/factory/runtime_resource.py` | deliver a git revision into an owned resource root, forbidden entries: `.git`, `.factory`, `.claude`, `.env`, `holdout.md`, venvs — the artifact cannot carry secrets or the exam |
| machine ledger | `.factory/ledger.jsonl` | JSONL run events (settle/failed/completed) alongside prose docs |
| staging closure | `README.md`, `MISSION.md` | release judged by customer journeys in staging; "off" becomes a new issue the factory picks up — acceptance loop external to the build loop |
| audit / sync | `bin/audit.py`, `bin/sync-to.py` | whole-factory audit; propagate factory files to consumer repos |

## 3. Against Codicil

| mechanism | verdict |
| --- | --- |
| holdout scenarios + exposure check | have-it (I9 scenario-exposure check, `scenarios_path` outside the repo) — but Codicil checks state after the fact; their fence PREVENTS tool-level access and COUNTS leaks. Codicil cannot hook generic CLIs (herdr/tmux run any binary); Claude-family harnesses support exactly this hook |
| defect corpus proving the gates | gap — Codicil's `gate pin <script>` records content hash; nothing demonstrates the gate can fail. Codicil's own smoke has red fixtures for the CHECKER; user gates have no equivalent discipline |
| workers cannot edit their exam | gap (mechanical) — Codicil I13 checks declared scopes overlap, but a ticket may legitimately declare `gates/` or `state/scenarios/` and "fix" the gate that's red; no rule refuses working tickets scoped onto gates, scenarios, or their defect corpus |
| post-merge index/worktree desync | gap — Codicil's merge queue verifies HEAD descent and reconciles, but never checks the fleet repo's INDEX agrees with post-merge HEAD; the silent-revert incident class applies to `codic merge next` exactly |
| irreversible → human hold | partial — approver/human owns Law and done-moves, but no declared class of ticket that agents must refuse |
| incidents-as-scar-doc | have-it, stronger — the ledger's supersede chain + Law counterexample clauses are per-repo live versions of this doc |
| staging journey loop | different-shape — Codicil's scenarios are the acceptance predicates; a staging-holdout loop is a fleet using gates, not new machinery |
| JSONL machine ledger | skip — NOTES.md hash chain is tamper-evident; append-only prose+hash beats silent JSONL |

## 4. Takes

1. **Gates must be proven able to fail (take)** — evidence: `defects.json` header. Extend `codic gate pin <script> [--against <fixture-file>]`: when a defect fixture is supplied, pin runs the gate on a throwaway copy with the defect applied and REQUIRES red (escape → refuse the pin; NOT_INJECTED anchor break → refuse, never pass). Pin record stores the defect demonstration hash. A pinned gate without a demonstration stays trusted-as-today but BOARD marks it "unfalsified" — a cheap honesty label. Fits: stdlib subprocess, pinned-gate machinery, board L1. Solves: passing gates nobody has seen fail.
2. **Exam-protection rule in I13 (take)** — evidence: `defects.json` "a builder that can edit its own defect set can pass it". New check clause: working (`doing`/`gpu`) tickets whose `files:` scope intersects `gates/`, `state/scenarios/`, or a recorded defect-fixture path FAIL; those paths change only via maintainer PRs/Law (done tickets with maintainer-owned scope exempt). ~15 lines in check.py + red fixture. Solves: gate-fixing-the-test, the one mutation no reviewer reads.
3. **Post-merge index reconciliation (take)** — evidence: `docs/incidents.md` flagship incident, which is a `codic merge next` failure mode. After the merge commit, run `git -C repo status --porcelain` restricted to staged changes; staged deletions/modifications against the new HEAD → warn loudly and write a ledger line (`merge <t> landed; index desync — repair with git reset`), optionally auto-`git reset` when clean-tree rules allow. Cheap; catches the class that silently reverts landed work.
4. **Irreversible-action hold as Law seed (take, prompt+seed)** — evidence: `FACTORY_RULES.md` §irreversible. Add a seed Law line: tickets requiring identity/auth changes, data deletion or migration are `blocked` with a ledger entry naming the human decision; agents never execute them. Mechanical version (frontmatter `irreversible:` + check) deferred — recognition is judgment, so it's Law, not I-rule.
5. **Optional fence adapter for hook-capable harnesses (maybe)** — evidence: `holdout_fence.py` docstring (fails-closed design, leak counting). A `codic fence --emit claude-code` command writing a stdlib pre/post hook + settings snippet fencing `scenarios_path` from non-holdout agent types, leaks logged and surfaced by check. Keep it an adapter: core stays backend-agnostic; first harness-specific extension, gate on demand.

## 5. Non-takes

- **JSONL machine ledger** — loses tamper-evidence; Codicil's chain is the point.
- **Staging infrastructure, resource roots** — app hosting concerns outside a fleet harness.
- **Archon dependency, scheduling** — the point of Codicil is no daemon scheduler.
- **sync-to consumer propagation** — Codicil updates by git pull of `.codic/`.
