"""codic.agent_worker — real coding-agent driver (worker/reviewer/approver/planner).

This is the real counterpart of :mod:`codic.mock_worker`. It invokes a
configured headless coding agent (V1's ``[coding_agents.*]`` vocabulary:
``launch``, ``model_flag``, ``extra_args``) inside the ticket's isolated Git
worktree, commits the result, enforces changed-path write scope, and drives the
same V2 CLI the mock worker drives (heartbeat / submit / verdict / approve).
No decision logic lives here: the model is the agent; this process supplies the
role prompt (reusing Codicil's role skills) and records the outcome.

Execution is fail-closed: a missing launcher or ``agent_model`` raises, so a
production run never silently degrades to mock workers.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from codic.capacity import Capacity
from . import worktree
from . import fleet_capacity as fc


def _prompt_policy():
    """#275 audit: prompt guidance must state the fence the project's
    policy actually enforces. Falls back to the default (enforcing) policy
    when no root is set, which keeps the strict wording."""
    from codic.paths import Codic
    from codic.policy import Policy
    root = os.environ.get("CODIC_ROOT", "")
    if not root:
        return Policy()
    return Policy.load(Codic(Path(root)).policy_path)


def scope_violations(root: Path, wt: Path, sha: str,
                     allowed: list[str], base: str = "") -> list[str]:
    """#272: submission must apply the SAME scope policy as integration
    (Runner._scope_violation): the declared file list fences only when the
    project enforces scope; protected globs are boundaries in every mode.
    verify_scope treats an empty allowed list as deny-all, so calling it
    unconditionally turned `files = []` (coordination metadata in declared
    mode) into a substantive violation of every change, even with
    [scope] enforce = false."""
    from codic.paths import Codic
    from codic.policy import Policy
    pol = Policy.load(Codic(Path(root)).policy_path)
    viol: list[str] = []
    if pol.scope_enforced:
        viol = list(worktree.verify_scope(wt, sha, allowed, base=base))
    if pol.scope_protected:
        import fnmatch
        changed = worktree.changed_paths(wt, sha, base=base)
        viol += [p for p in changed
                 if any(fnmatch.fnmatch(p, g) for g in pol.scope_protected)]
    return sorted(set(viol))

DECISION_RE = re.compile(r"(?im)^\s*DECISION:\s*(accept|reject)\b")


# -- environment / config --------------------------------------------------
def _root() -> str:
    return os.environ["CODIC_ROOT"]


def _repo() -> Path:
    return Path(_root()).parent


def _cap() -> Capacity:
    return Capacity.load(Path(_root()) / "capacity.toml")


def _timeout() -> int:
    return int(os.environ.get("CODIC_AGENT_TIMEOUT", "1800"))


def _cli(*args: str, op: str | None = None) -> subprocess.CompletedProcess:
    argv = [sys.executable, os.environ["CODIC_BIN"], "--codic", _root(), *args]
    if op:
        argv += ["--op-id", op]
    return subprocess.run(argv, capture_output=True, text=True)


def _ticket(tid: str) -> dict:
    r = _cli("ticket", "show", tid)
    try:
        return json.loads(r.stdout)
    except (json.JSONDecodeError, ValueError):
        return {}


def _skill(name: str) -> str:
    """Base role discipline: the generic policy-pack skills shipped with the
    release (policies/skills/, ADR 0001 §2). Project overrides ride
    separately via the runner's _role_skill_text, so a launch reads:
    generic pack, then project discipline, then context, then identity.
    The V2 archive is a fallback only for a role the generic pack does not
    cover: its text prescribes V2 methodology (file fences, smallest-change
    mandates) that V3 policy forbids the platform from imposing."""
    here = Path(__file__).resolve().parents[2]
    for pack in ("policies", "codicil-v2"):
        path = here / pack / "skills" / f"{name}.md"
        try:
            return path.read_text()
        except OSError:
            continue
    return ""


def _laws_text() -> str:
    """Judgment and authority laws are supplied to the agent; mechanical laws
    are enforced by the controller, but their prose is harmless context here."""
    laws_dir = Path(_root()) / "laws"
    if not laws_dir.exists():
        return ""
    parts = []
    for p in sorted(laws_dir.glob("*.md")):
        try:
            parts.append(p.read_text())
        except OSError:
            pass
    return "\n\n".join(parts)


# -- agent invocation ------------------------------------------------------
def _agent_argv(cap: Capacity, model: str, prompt: str) -> list[str]:
    kind = fc.agent_kind(cap, model)
    launcher = fc.coding_agent(cap, kind)
    launch = shlex.split(str(launcher.get("launch", "")))
    if not launch:
        raise SystemExit(f"agent_worker: model {model!r} has no [coding_agents.<kind>] "
                         f"launcher (kind={kind!r}); refusing to fall back to mock")
    real = fc.agent_model(cap, model)
    if not real:
        raise SystemExit(f"agent_worker: model {model!r} has no agent_model; refusing "
                         f"to fall back to mock")
    argv = launch[:]
    flag = str(launcher.get("model_flag", "") or "")
    if flag:
        argv += [flag, real]
    # #169: pin the declared agent after the model. The model flag alone can
    # still be overridden by a global default_agent whose frontmatter names
    # another (often unprovisioned) model; --agent forces the build agent
    # this config carries.
    dflt = str(launcher.get("default_agent", "") or "")
    if dflt:
        argv += ["--agent", dflt]
    argv += [str(a) for a in launcher.get("extra_args", []) or []]
    argv.append(prompt)
    return argv


def native_agent_args(cap: Capacity, model: str) -> list[str]:
    """Arguments for an interactive Herdr agent. The model goes on the
    command line only when the launcher takes it there (cli_model, e.g.
    omp); agents that read a project config file (the opencode TUI) get no
    model argument. `extra_args` applies to every launcher either way -
    dropping them for config-file agents lost flags like --auto (#169)."""
    kind = fc.agent_kind(cap, model)
    spec = fc.coding_agent(cap, kind)
    real = fc.agent_model(cap, model)
    args: list[str] = []
    if real and spec.get("cli_model"):
        flag = str(spec.get("model_flag", "") or "")
        if flag:
            args += [flag, real]
    args += [str(a) for a in spec.get("extra_args", []) or []]
    return args


def write_agent_model(cap: Capacity, cwd, model: str) -> None:
    """Give an interactive agent its role model via a per-project config
    (#169, #192, #194). Config-file launchers (cli_model false) take the
    model nowhere else: without this file the TUI resolves the operator's
    GLOBAL config - a possibly metered model the fleet never provisioned.
    Fails closed: no bound agent_model means no pin, and an unpinned
    interactive launch is the silent fallback this exists to prevent."""
    real = str(fc.agent_model(cap, model) or "")
    if not real:
        raise RuntimeError(
            f"model {model!r} has no agent_model configured; refusing to "
            "launch without a project pin (would fall back to the "
            "operator's global model)")
    kind = fc.agent_kind(cap, model)
    agent = str(fc.coding_agent(cap, kind).get("default_agent") or "build")
    name, _, variant = real.partition("#")
    entry: dict = {"model": name}
    if variant:
        # The interactive OpenCode TUI ignores the `#variant` suffix on the
        # top-level model string for some models and silently records the
        # model default (Sol#high ran medium). The agent-scoped entry is
        # what the TUI honors; keep the plain model at top level so
        # headless paths are unaffected.
        entry["variant"] = variant
    cfg: dict = {"model": name, "agent": {agent: entry},
                 "default_agent": agent}
    (Path(cwd) / "opencode.json").write_text(json.dumps(cfg))


# #229: a single argv string caps at 128 KiB (Linux MAX_ARG_STRLEN); an exec
# over it dies with E2BIG before the interpreter starts. Review/approve
# prompts embed the whole `git show` diff and planner prompts the whole SPEC,
# so past this limit the prompt rides a file the agent reads instead.
_PROMPT_ARGV_LIMIT = 96 * 1024


def _run_agent(cap: Capacity, model: str, prompt: str, cwd: Path) -> tuple[int, str, str]:
    prompt_file = ""
    if len(prompt.encode("utf-8", "replace")) > _PROMPT_ARGV_LIMIT:
        with tempfile.NamedTemporaryFile(
                "w", suffix=".md", prefix="codic-prompt-", delete=False,
                encoding="utf-8", errors="replace") as fh:
            fh.write(prompt)
            prompt_file = fh.name
        prompt = (f"Read the file {prompt_file} in full and follow the "
                  "instructions it contains exactly. Do not edit or delete "
                  "that file.")
    argv = _agent_argv(cap, model, prompt)
    # opencode resolves the project directory from the inherited PWD, not the
    # subprocess cwd; without this it edits the operator's checkout instead of
    # the isolated clone (observed). Bind PWD to the worktree.
    env = {**os.environ, "PWD": str(cwd)}
    try:
        try:
            cp = subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True,
                                text=True, timeout=_timeout())
        except FileNotFoundError as e:
            return 127, "", f"agent executable not found: {e}"
        except subprocess.TimeoutExpired:
            return 124, "", f"agent timed out after {_timeout()}s"
        return cp.returncode, cp.stdout, cp.stderr
    finally:
        if prompt_file:
            Path(prompt_file).unlink(missing_ok=True)


def _build_impl_prompt(tid: str, t: dict, laws: str) -> str:
    files = ", ".join(t.get("files", [])) or "(none declared)"
    # #275 audit: with [scope] enforce = false the declared list is
    # coordination metadata (same reading as scope_violations and the
    # controller's claim exemption); "modify ONLY these paths" would
    # re-enforce the retired fence through guidance.
    if _prompt_policy().scope_enforced:
        fence = f"Write scope (modify ONLY these paths): {files}\n"
    else:
        fence = (f"Declared files (coordination metadata, not a write "
                 f"fence; integration resolves real collisions): {files}\n")
    repairs = int(t.get("repairs", 0) or 0)
    rework = ""
    # The rework section asserts a reviewed implementation is checked out
    # and its findings must be fixed - true only after an ENGINEERING
    # rejection. Infrastructure notes (quarantine, window failures) and
    # plain attempt losses never belong here (#169: with repairs counted
    # per loss, every prompt became this lie).
    _eng_keys = ("rejected_commit", "acceptance_rejected",
                 "integration_defect", "integration_failure", "merge_failure")
    findings = [x for x in (t.get("findings") or [])
                if (isinstance(x, dict)
                    and any(k in x for k in _eng_keys))
                or (isinstance(x, str) and x)]
    if findings:
        rejected = ""
        lines = []
        for x in findings:
            if isinstance(x, str):
                lines.append(f"- {x}")
                continue
            if x.get("rejected_commit"):
                rejected = str(x["rejected_commit"])
            lines.extend(f"- {k}: {v}" for k, v in x.items()
                         if k != "rejected_commit")
        rej = f" The previous attempt at commit {rejected} was rejected." if rejected else ""
        rework = ("\n# Repair (attempt {n}){rej}\n"
                  "The reviewed implementation is checked out in this clone; "
                  "continue from it and fix the findings. Do not re-implement "
                  "from scratch.\nFindings from the rejection:\n"
                  "{lines}\n").format(n=repairs + 1, rej=rej,
                                      lines="\n".join(lines) or "- (none recorded)")
    return (
        f"{_skill('implementer')}\n\n"
        f"# Ticket {tid}: {t.get('title', tid)}\n"
        f"Repository: {_repo()}\n"
        f"Question: {t.get('question', '')}\n"
        f"Acceptance: {t.get('acceptance', '')}\n"
        f"{fence}"
        f"{rework}"
        "\nWhile working, record every gate, suite or check you run in "
        "`.codic-evidence.md` in the clone root: the exact command, each "
        "result line, the exit status, the commit you tested and the "
        "container identity where applicable. Results must describe the "
        "FINAL state of the tree: if you edit after a check, re-run it "
        "before finishing - stale results are a failed submission, not "
        "evidence. The harness appends this file "
        "to your submission evidence under `# run.md` and removes it before "
        "committing; it never reaches the tree. If nothing ran, say so in "
        "the file.\n"
        f"\n# Laws\n{laws}\n\n"
        "Implement the ticket now. Do not run git commands; the harness commits "
        "and records evidence. Stop when the acceptance criteria are met."
    )


def _build_review_prompt(tid: str, t: dict, commit: str, diff: str, laws: str,
                         evidence: str = "") -> str:
    ev = f"\n# Evidence\n{evidence[:8000]}\n" if evidence else ""
    judge = ""
    if str(t.get("kind", "")) == "validation":
        judge = (
            "# Supervised device window\n"
            "This ticket is a validation window: it ran EXACTLY ONCE on the "
            "device under an independent supervisor, and the Evidence below is "
            "the complete mechanical result - exit codes, captured "
            "stdout/stderr, and whether service restoration was verified. "
            "There is no diff because there is no code change to review; the "
            "RESULT is the submission. You are the judge: the script's exit "
            "code is data, not a verdict. Accept when the observed outcome "
            "answers the acceptance question - including when the run 'failed' "
            "but the acceptance expected that behavior. Reject with concrete "
            "findings when the environment, the scripts, or the contract must "
            "change first: your findings are what the next attempt reads, and "
            "the window will run again only after that repair, exactly once. "
            "Never accept on an assumed outcome you cannot see in the "
            "evidence.\n\n")
    scope_rule = ""
    if str(t.get("kind", "")) != "validation":
        # Maintainer decision: file-list membership alone is never
        # grounds for rejection. The implementer is expected to touch
        # what the correct implementation needs (recording expansions
        # as reservations); mechanics judge protected paths and, under
        # enforcement, effective scope at finalize/merge. Completeness
        # against acceptance is the reviewer's judgment.
        scope_rule = (
            "# Scope rule\n"
            "Judge correctness and completeness against the acceptance "
            "criteria, not against the declared file list alone. Do not "
            "reject solely because changed files fall outside the "
            "declared write scope. Changes outside the list get the "
            "same scrutiny as any other change: reject them on their "
            "merits when they are unnecessary, incorrect, or unrelated "
            "to what the ticket is trying to accomplish. Reject when "
            "the change is incorrect, incomplete against acceptance "
            "(including missing wiring or callers the accepted "
            "behavior needs), or violates protected paths.\n\n")
    return (
        f"{_skill('reviewer')}\n\n"
        f"# Review ticket {tid}: {t.get('title', tid)}\n"
        f"Question: {t.get('question', '')}\n"
        f"Acceptance: {t.get('acceptance', '')}\n"
        f"Commit under review: {commit}\n\n"
        f"{judge}"
        f"{scope_rule}"
        f"# Diff\n{diff[:20000]}\n{ev}\n"
        f"# Laws\n{laws}\n\n"
        "Judge against the contract and the diff. End with exactly one line: "
        "'DECISION: accept' or 'DECISION: reject', then concrete findings."
    )


def _build_approve_prompt(tid: str, t: dict, commit: str, diff: str, laws: str,
                          evidence: str = "") -> str:
    ev = f"\n# Evidence\n{evidence[:8000]}\n" if evidence else ""
    judge = ""
    if str(t.get("kind", "")) == "validation":
        judge = (
            "# Supervised device window\n"
            "This ticket is a validation window that ran exactly once; the "
            "Evidence is the complete mechanical result and there is no code "
            "diff. Confirm the reviewer judged the same evidence you are "
            "reading, and that the outcome answers the acceptance question. "
            "The exit code is data: judge the outcome, not the rc.\n\n")
    carry = ""
    integ = t.get("integration") or {}
    rev = t.get("review") or {}
    if (integ.get("resolved") and integ.get("substantive") is False
            and rev.get("commit") == integ.get("impl_commit")):
        # #243: mechanical carry-forward: tell the approver WHY the command
        # binds a different revision than the tree they are looking at.
        carry = ("# Carried review (#243)\nThis resolution delta was proven "
                 "whitespace-equivalent to the reviewed implementation "
                 f"{str(integ.get('impl_commit', ''))[:12]}, so the accepted "
                 "review carries forward. The authoritative command binds "
                 f"the carried review revision {str(rev.get('commit', ''))[:12]}. "
                 "Confirm this tree is whitespace-equivalent to that reviewed "
                 "work and preserves the integration target's content; any "
                 "content-level semantic change means reject.\n\n")
    return (
        f"{_skill('approver')}\n\n"
        f"# Approve ticket {tid}: {t.get('title', tid)}\n"
        f"Acceptance: {t.get('acceptance', '')}\n"
        f"Reviewed commit: {commit}\n"
        f"Review verdict: {json.dumps(t.get('review') or {})}\n\n"
        f"{judge}{carry}"
        f"# Diff\n{diff[:20000]}\n{ev}\n"
        f"# Laws\n{laws}\n\n"
        "Confirm the gate to done is met. End with exactly one line: "
        "'DECISION: accept' or 'DECISION: reject', then findings."
    )


def acceptance_prompt(tid: str, t: dict, spec: str, evidence: str,
                      commands_ok: bool, laws: str, submit_cmd: str = "") -> str:
    tail = ("Record your decision by running exactly this command in your shell, "
            "replacing only the decision word (accept or reject) and the reason "
            "text with specific evidence. The command is the authoritative "
            "submission; a chat message or a file is not a decision:\n"
            + submit_cmd + "\n"
            "If you reject with corrective tickets, write the JSON object "
            '{"add":[{"id":"...","title":"...","role":"implementer",'
            '"question":"...","acceptance":"...","files":["..."],"deps":[],'
            '"objective":"<objective>"}],"amend":[]} to a file inside your '
            "current directory and append --corrective-file <that path> to the "
            "command. Corrective tickets must be independently implementable, "
            "have machine-checkable acceptance, use a configured role, and "
            "carry this objective id. An accept requires no corrective work. "
            "You may append your findings to the evidence file named in the "
            "command before submitting.")
    return (
        f"{_skill('integrator')}\n\n"
        f"# Acceptance gate {tid}\n"
        f"Objective: {t.get('objective', '')}\n"
        f"Question: {t.get('question', '')}\n"
        f"Repository: {_repo()}\n\n"
        f"# Project specification\n{spec[:60000] or '(no specification found)'}\n\n"
        f"# Deterministic acceptance evidence\n"
        f"commands_ok: {bool(commands_ok)}\n{evidence[:40000]}\n\n"
        f"# Laws\n{laws}\n\n"
        "Act as a temporary, independent integration reviewer. Ticket counts are "
        "NOT acceptance. Inspect the integrated repository and verify the product "
        "is cohesive and usable: executable entry points, operator workflows, "
        "tests, and whether the SPEC's required behaviours actually exist. "
        "Assess the declared objective only; do not invent extra release-level "
        "requirements for an intermediate milestone. Prefer the smallest "
        "sufficient verification workload and do not repeat the deterministic "
        "commands already in the evidence. Do not modify code or merge.\n\n"
        "If the deterministic commands failed, or the integrated product does not "
        "fulfil the specification, reject and propose small corrective tickets.\n\n"
        + tail
    )


def _build_planner_prompt(spec: str, roles: list[str], context: str = "",
                          priority_classes: dict | None = None,
                          default_priority: str = "normal",
                          profiles: dict | None = None,
                          default_profile: str = "standard") -> str:
    role_list = ", ".join(roles) or "implementer"
    classes = priority_classes or {"low": -100, "normal": 0, "high": 100,
                                   "urgent": 1000}
    priority_text = ", ".join(
        f"{name}={value}" for name, value in sorted(
            classes.items(), key=lambda kv: (kv[1], kv[0])))
    profiles = profiles or {default_profile: {}}
    profile_lines = []
    for name in sorted(profiles):
        entry = profiles.get(name) or {}
        parts = []
        for stage in ("implementation", "review", "approval"):
            tier_models = entry.get(stage) or []
            shown = "|".join(tier_models) if tier_models else "role default"
            parts.append(f"{stage}={shown}")
        chain = entry.get("escalate_to") or ""
        profile_lines.append(
            f"  - {name}: {', '.join(parts)}"
            + (f", escalates to {chain}" if chain else ""))
    ctx = f"\n\n# Failure context to correct\n{context[:20000]}\n" if context else ""
    return (
        f"{_skill('architect')}\n\n"
        "# Project specification\n"
        f"{spec[:60000]}\n\n"
        "# Task\n"
        "Decompose this specification into milestones and implementation tickets. "
        "Output ONLY a fenced ```json block of the form:\n"
        '{"objectives": [{"id":"m1","title":"...","kind":"milestone",'
        '"tickets":["T1"],"acceptance":["<observable command>"]},'
        '{"id":"project","title":"...","kind":"project","deps":["m1"],'
        '"spec":"SPEC.md","acceptance":["<end-to-end command>"]}],'
        ' "add": [{"id":"T1","title":"...","role":"implementer",'
        '"question":"...","acceptance":"...","files":["src/x.py"],'
        f'"deps":[],"priority":"{default_priority}",'
        f'"profile":"{default_profile}","objective":"m1"}}], '
        '"amend": []}\n\n'
        "You operate strictly READ-ONLY in this checkout: do not create, edit "
        "or delete any file, do not run git write commands, and do not run any "
        "`codic` mutation. Proposals in your reply are the only channel; the "
        "controller validates and applies them.\n\n"
        f"Every ticket MUST use one of these configured roles: {role_list}. "
        "Use 'implementer' for code work; do not invent roles such as tester. "
        "Create ONLY implementation tickets. Do NOT create review, approval or "
        "acceptance-gate tickets: those are created by the controller.\n\n"
        "Every objective acceptance command runs verbatim and passes only on "
        "exit code 0. Write each command so it exits 0 when the product "
        "behaves correctly; to assert that a command must fail, wrap it, e.g. "
        "`python -m tool /missing/file; test $? -ne 0`. A bare command that "
        "fails by design dooms its own gate.\n\n"
        f"Priority classes (higher runs first): {priority_text}. Default: "
        f"{default_priority}. Assign each ticket a configured class based on its "
        "value to the project: higher values for work that directly unblocks the "
        f"current milestone or project acceptance, {default_priority} for ordinary "
        "work, lower values for optional polish. Priority only orders eligible "
        "work; it never bypasses dependencies, capacity, independence, policy or "
        "spending authority.\n\n"
        "Execution profiles (model capability tiers, independent of priority). "
        f"Default: {default_profile}. Configured:\n"
        + "\n".join(profile_lines) + "\n"
        "Assign each ticket a profile based on technical complexity, correctness "
        "risk and required expertise: the default profile for routine, "
        "well-scoped work; a higher tier for subtle concurrency, state-machine, "
        "migration or security-sensitive changes where an incorrect attempt is "
        "expensive. A profile restricts which models may implement, review and "
        "approve the ticket and the controller enforces it mechanically; it "
        "never bypasses dependencies, capacity, independence or spending "
        "authority. Do not over-assign high tiers: work whose profile's models "
        "are unavailable waits rather than downgrades, so an unjustified tier "
        "stalls delivery.\n\n"
        "Planning must account for component integration, executable entry "
        "points and actual operator workflows from the start. Do not produce a "
        "board of isolated components. Each milestone must declare observable "
        "acceptance commands that exercise the integrated product. Declare one "
        "kind=\"project\" objective whose deps are the milestones and whose "
        "acceptance runs end-to-end against the SPEC. Acceptance commands run in "
        "the integrated repository; they must be read-only and machine-checkable. "
        "Declare objective resources only when the acceptance commands require a "
        "managed external resource.\n\n"
        "Each ticket must be independently implementable, list a narrow write "
        "scope in files, and have machine-checkable acceptance. Use string ids; "
        "deps reference other ticket ids in this plan. Ticket objective ids must "
        f"match declared objectives.{ctx}"
    )


# -- outcomes --------------------------------------------------------------
def _submit(tid: str, worker: str, epoch: str, commit: str, evidence: str) -> int:
    return _cli("submit", tid, "--worker", worker, "--epoch", epoch,
                "--commit", commit, "--evidence", evidence,
                op=f"submit-{tid}-{epoch}").returncode


def _attempt_fail(tid: str, worker: str, epoch: str, reason: str,
                  substantive: bool = False) -> int:
    args = ["attempt-fail", tid, "--worker", worker, "--epoch", epoch,
            "--reason", reason]
    if substantive:
        args.append("--substantive")
    return _cli(*args, op=f"af-{tid}-{epoch}").returncode


def _lease_keeper(tid: str, worker: str, epoch: str, cap: Capacity):
    """#161: renew the lease while the agent session blocks. A live
    worker's lease must not expire underneath its own work; renewal is
    windowed (thirds of the TTL, floor 60s) so the journal records at most
    three heartbeats per TTL and dedup absorbs restarts."""
    import threading
    import time
    ttl = int(cap.harness.get("lease_ttl_secs") or 3600)
    interval = max(60, ttl // 3)
    stop = threading.Event()

    def loop() -> None:
        while not stop.wait(interval):
            _cli("heartbeat", tid, "--worker", worker, "--epoch", epoch,
                 op=f"hb-{tid}-{epoch}-{int(time.time()) // interval}")

    threading.Thread(target=loop, daemon=True).start()
    return stop


# -- entry points ----------------------------------------------------------
def run_worker() -> int:
    tid = os.environ["CODIC_TICKET"]
    epoch = os.environ["CODIC_EPOCH"]
    worker = os.environ["CODIC_WORKER"]
    model = os.environ.get("CODIC_MODEL", "")
    cap = _cap()
    _cli("heartbeat", tid, "--worker", worker, "--epoch", epoch, op=f"hb-{tid}-{epoch}")

    t = _ticket(tid)
    if not t:
        return _attempt_fail(tid, worker, epoch, "ticket contract unreadable")
    try:
        wt = worktree.ensure(_repo(), tid, int(epoch), cap.integration_branch)
    except Exception as e:  # noqa: BLE001
        return _attempt_fail(tid, worker, epoch, f"worktree: {e}")
    base = worktree.head(wt)

    prompt = _build_impl_prompt(tid, t, _laws_text()) \
        + gates_obligation(cap.integration_gates)
    keeper = _lease_keeper(tid, worker, epoch, cap)
    try:
        rc, out, err = _run_agent(cap, model, prompt, wt)
    finally:
        keeper.set()
    if rc != 0:
        return _attempt_fail(tid, worker, epoch,
                             f"agent exit {rc}: {(err or out).strip()[-400:]}")
    worktree.commit_all(wt, f"ticket {tid}: {t.get('title', tid)}")
    sha = worktree.head(wt)
    if not sha or sha == base:
        return _attempt_fail(tid, worker, epoch, "agent produced no changes")

    # bring the commit into the main repo so scope verification and the merge
    # backend can see it, then verify the changed paths in the clone.
    if not worktree.fetch_into(_repo(), wt, sha):
        # Infrastructure failure: submitting a commit the controller cannot
        # resolve strands the next attempt (#140). No submission, explicit
        # evidence; not work product, so no repair is consumed.
        return _attempt_fail(tid, worker, epoch,
                             f"infra: commit {sha} never reached the main "
                             "repository (clone fetch failed)")
    viol = scope_violations(Path(_root()), wt, sha,
                            list(t.get("write_scope") or t.get("files", [])))
    if viol:
        return _attempt_fail(tid, worker, epoch,
                             f"write-scope violation (outside ticket files): {viol}")

    evidence = (f"model={fc.agent_model(cap, model)} commit={sha}\n"
                f"agent-output:\n{out[-4000:]}")
    return _submit(tid, worker, epoch, sha, evidence)


def _review_cwd(tid: str) -> Path:
    """Run reviewers/approvers inside the implementer's isolated clone so they
    can read and run tests without touching the operator's checkout."""
    epoch = os.environ.get("CODIC_EPOCH", "")
    if epoch.isdigit():
        p = worktree.path_for(_repo(), tid, int(epoch))
        if (p / ".git").exists():
            return p
    return _repo()


def run_reviewer() -> int:
    tid = os.environ["CODIC_TICKET"]
    commit = os.environ["CODIC_COMMIT"]
    reviewer = os.environ["CODIC_REVIEWER"]
    model = os.environ.get("CODIC_MODEL", "")
    cap = _cap()
    t = _ticket(tid)
    diff = subprocess.run(["git", "-C", str(_repo()), "show", commit],
                          capture_output=True, text=True).stdout
    rc, out, err = _run_agent(cap, model, _build_review_prompt(tid, t, commit, diff,
                                                               _laws_text()),
                              _review_cwd(tid))
    m = DECISION_RE.search(out or "")
    if rc != 0 or not m:
        decision = "reject"
        findings = [f"reviewer produced no decision (rc={rc}): {(err or out).strip()[-500:]}"]
    else:
        decision = m.group(1).lower()
        findings = [out.strip()[-2000:]]
    return _cli("verdict", tid, decision, "--reviewer", reviewer, "--commit", commit,
                "--model", model, *sum((["--finding", f] for f in findings), []),
                op=f"verdict-{tid}-{commit[:8]}").returncode


def run_approver() -> int:
    tid = os.environ["CODIC_TICKET"]
    commit = os.environ["CODIC_COMMIT"]
    approver = os.environ["CODIC_APPROVER"]
    model = os.environ.get("CODIC_MODEL", "")
    cap = _cap()
    t = _ticket(tid)
    diff = subprocess.run(["git", "-C", str(_repo()), "show", commit],
                          capture_output=True, text=True).stdout
    rc, out, err = _run_agent(cap, model, _build_approve_prompt(tid, t, commit, diff,
                                                                _laws_text()),
                              _review_cwd(tid))
    m = DECISION_RE.search(out or "")
    if rc != 0 or not m:
        decision = "reject"
        findings = [f"approver produced no decision (rc={rc}): {(err or out).strip()[-500:]}"]
    else:
        decision = m.group(1).lower()
        findings = [out.strip()[-2000:]]
    return _cli("approve", tid, decision, "--approver", approver, "--commit", commit,
                "--model", model, *sum((["--finding", f] for f in findings), []),
                op=f"approve-{tid}-{commit[:8]}").returncode


def _planner_model(cap: Capacity) -> str:
    for role in ("planner", "architect", "implementer"):
        for m in cap.role_models(role):
            if fc.agent_model(cap, m):
                return m
    for m in cap.models:
        if fc.agent_model(cap, m):
            return m
    raise SystemExit("agent_worker: no model has an agent_model for the planner")


_ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]"            # CSI sequences
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"   # OSC sequences
    r"|\x1b[@-Z\\-_]"                        # two-char escapes
    r"|[\x00-\x08\x0b\x0c\x0e-\x1f]")       # stray C0 controls


def _strip_ansi(text: str) -> str:
    """Remove TUI transport artifacts (#262): escape sequences, stray C0
    controls, and carriage-return redraws. `opencode run` renders spinners
    and redraws into stdout, so the text the agent meant and the bytes
    captured are not the same text."""
    text = _ANSI_RE.sub("", text or "")
    return text.replace("\r\n", "\n").replace("\r", "")


def _json_object(candidate: str) -> dict | None:
    """Parse one candidate region into a dict: whole-region loads first,
    then raw_decode from the first '{' (tolerates trailing junk the agent
    left inside the fence)."""
    candidate = candidate.strip()
    if not candidate:
        return None
    try:
        obj = json.loads(candidate)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    i = candidate.find("{")
    if i >= 0:
        try:
            obj, _ = json.JSONDecoder().raw_decode(candidate[i:])
            return obj if isinstance(obj, dict) else None
        except ValueError:
            pass
    return None


def extract_json(text: str) -> dict:
    """Parse the agent's JSON object out of captured stdout.

    #262: stdout carries TUI transport artifacts and prompt echoes, so
    extraction cannot trust the first fence pair or a single parse attempt.
    Candidates are tried in order of trust: every fenced region (a broken
    region must not abort the scan or skip the fallback), then raw_decode
    from every '{' position (covers an unterminated final fence). Returns
    {} only when nothing parses to a dict."""
    text = _strip_ansi(text)
    if not text:
        return {}
    for m in re.finditer(r"```[^\n`]*\n?(.*?)```", text, re.S):
        obj = _json_object(m.group(1))
        if obj is not None:
            return obj
    i = text.find("{")
    while i >= 0:
        try:
            obj, _ = json.JSONDecoder().raw_decode(text[i:])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        i = text.find("{", i + 1)
    return {}


def _tracked_changes(repo: Path) -> set[str]:
    r = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"],
                       capture_output=True, text=True)
    return {ln[3:].split(" -> ")[-1] for ln in r.stdout.splitlines() if len(ln) > 3}


def plan_from_spec(spec_paths: list[Path], cwd: Path, context: str = "") -> dict:
    """Run the temporary planning agent over SPEC.md (+ optional PLAN.md) and
    return structured proposals for the controller to validate and apply.

    The agent has no authority over the checkout: its only output is the
    proposal JSON. Tracked files it dirties (in a run that started clean) are
    reverted before returning."""
    before = _tracked_changes(cwd)

    def _revert_dirt() -> None:
        for p in sorted(_tracked_changes(cwd) - before):
            subprocess.run(["git", "-C", str(cwd), "reset", "-q", "--", p],
                           capture_output=True, text=True)
            subprocess.run(["git", "-C", str(cwd), "checkout", "--", p],
                           capture_output=True, text=True)
            print(f"planner: reverted unauthorized edit of {p}", file=sys.stderr)

    cap = _cap()
    model = _planner_model(cap)
    spec = "\n\n".join(Path(p).read_text() for p in spec_paths if Path(p).exists())
    if not spec.strip():
        raise SystemExit(f"agent_worker: no spec content in {[str(p) for p in spec_paths]}")
    roles = sorted(cap.roles.keys())
    rc, out, err = _run_agent(
        cap, model,
        _build_planner_prompt(spec, roles, context, cap.priority_classes,
                              cap.priority_default, cap.profiles,
                              cap.profile_default), cwd)
    _revert_dirt()
    if rc != 0:
        raise SystemExit(f"planner agent failed (rc={rc}): {(err or out).strip()[-800:]}")
    data = extract_json(out)
    if not data and out.strip():
        # #262: one nudge retry before abandoning the pass. The agent
        # answered but nothing parsed (transport artifacts survived every
        # candidate, or prose replaced the block); a fresh session gets
        # the previous reply and the output contract and must re-emit
        # only the JSON. An empty first response has nothing to re-emit,
        # so it abandons immediately instead of burning a second session.
        nudge = (
            "Your previous response did not contain a parseable JSON "
            "object. Reply with ONLY a fenced ```json block of the form "
            '{"objectives": [...], "add": [...], "amend": []} carrying '
            "the same proposals, and nothing else: no prose, no analysis, "
            "no commands.\n\nYour previous response:\n"
            + _strip_ansi(out)[-60000:])
        rc2, out2, err2 = _run_agent(cap, model, nudge, cwd)
        _revert_dirt()
        if rc2 == 0:
            data = extract_json(out2)
    if not data:
        raise SystemExit(f"planner agent returned no JSON proposals: {out.strip()[-800:]}")
    return data


# -- native-agent finalization (controller side) ---------------------------
DONE = "CODIC_DONE"


def _g(repo, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def _cli_at(root, binp, *args: str, op: str | None = None) -> subprocess.CompletedProcess:
    argv = [sys.executable, binp, "--codic", str(root), *args]
    if op:
        argv += ["--op-id", op]
    return subprocess.run(argv, capture_output=True, text=True)


def _ticket_at(root, binp, tid: str) -> dict:
    r = _cli_at(root, binp, "ticket", "show", tid)
    try:
        return json.loads(r.stdout)
    except (json.JSONDecodeError, ValueError):
        return {}


def gates_obligation(gates) -> str:
    """Integration gates rendered as a pre-submit obligation (#156). The
    worker's acceptance text and a project's gate list drift apart; the
    first execution of clippy must not happen after review and approval
    have already been spent."""
    gates = [str(g) for g in (gates or []) if str(g).strip()]
    if not gates:
        return ""
    return ("\n\nRequired pre-submit commands: integration runs exactly these "
            "gates, and a gate failure costs a full independent review cycle "
            "plus a repair attempt. Run every one in this checkout and make "
            "it pass before you finish:\n"
            + "".join(f"  - {g}\n" for g in gates))


def _guidance_section(guidance: str) -> str:
    """The architect's qualification report embedded in an implementation
    prompt (#162, shared with the corrective turn per #249): the briefing
    an attempt was built against must survive corrective dispatch, or the
    rescue session re-runs blind into the wall the brief already named."""
    if not guidance.strip():
        return ""
    return ("\n\n# Architect qualification report (written by the project "
            "architect for this contract)\n" + guidance.strip()[:12000]
            + "\nThis report is guidance, not the contract: if it conflicts "
              "with the question, acceptance or write scope above, the "
              "contract wins.")


def _findings_section(t: dict) -> str:
    """The ticket's unresolved findings (review/approval verdict texts)
    rendered for a corrective turn (#249). Verdict findings are strings;
    reject markers are dicts and carry no finding text."""
    findings = [" ".join(str(x).split()) for x in (t.get("findings") or [])
                if isinstance(x, str) and str(x).strip()]
    if not findings:
        return ""
    return ("\n\nUnresolved findings from the last verdict on this ticket:\n"
            + "".join(f"- {f[:600]}\n" for f in findings[-3:]))


def corrective_prompt(tid: str, t: dict, laws: str,
                      attempt_fail_cmd: str = "", guidance: str = "",
                      failing_reason: str = "") -> str:
    """One bounded protocol-correction turn (#159): a session ended
    believing it was done and left the controller nothing - no changes,
    no commits, no attempt-fail. This turn inherits the same tree and
    lease and must end either with finished work in the tree or with
    exactly one controller command recorded. Silence is the only
    unacceptable outcome. #249: the session inherits the same contract,
    so the architect's guidance, the open findings and the shape that
    failed are embedded here too - a corrective dispatch without the
    ticket's briefing burned real attempts re-concluding "content
    complete" on a ticket the brief had already explained."""
    ctx = "\n\n".join(s.strip() for s in (_findings_section(t),
                                          _guidance_section(guidance))
                      if s.strip())
    if failing_reason.strip():
        ctx += "\n\nWhat went wrong last time: " + " ".join(
            failing_reason.split())[:600]
    return (
        f"{_skill('implementer')}\n\n"
        f"{laws}\n\n"
        f"# Protocol correction for ticket {tid}: {t.get('title', tid)}\n"
        "Question: " + str(t.get("question", "")) + "\n"
        "Acceptance: " + str(t.get("acceptance", "")) + "\n\n"
        "The previous session for this attempt ended without producing "
        "any work: the working tree still matches the contract base and "
        "no outcome was recorded." + ("\n\n" + ctx.strip() + "\n\n"
                                      if ctx.strip() else " ") +
        "The tree and its lease are yours now. "
        "Do exactly this:\n\n"
        "1. Read the ticket above, inspect the code, and check for notes "
        "the previous session left (`.codic-evidence.md`).\n"
        "2. Implement the ticket. When finished, write "
        "`.codic-evidence.md` describing what you ran and what passed, "
        "then stop with the changes in the working tree: the controller "
        "commits and submits this clone itself. Do not push, merge, or "
        "write outside this directory.\n"
        "3. Only if the ticket genuinely cannot be completed here, run "
        "exactly this command, replacing only the reason text, then "
        "stop:\n" + attempt_fail_cmd)


def architect_scope_prompt(tid: str, t: dict, laws: str, scope_cmd: str,
                           checkout: str = "") -> str:
    """One ticket, one architect QUALIFICATION run, then the session ends
    (#179, was #162). The session starts in a scratch directory carrying
    only its agent configuration; `checkout` names the absolute path to
    explore."""
    files = ", ".join(t.get("files", [])) or "(none declared)"
    deps = ", ".join(str(d) for d in (t.get("deps") or [])) or "(nothing)"
    # #275 audit: state the real cost of an incomplete list under THIS
    # project's policy; under enforce=false there are no write-scope
    # failures, the list coordinates integration conflict resolution.
    cost = ("Missing entries here cause write-scope failures later"
            if _prompt_policy().scope_enforced else
            "The list coordinates integration conflict resolution; keep it "
            "complete and honest")
    where = (f"\nThe project checkout to explore is `{checkout}` (your "
             "working directory holds only your agent configuration; use "
             "the absolute path everywhere).\n" if checkout else "")
    return (
        f"{_skill('architect')}\n\n"
        f"{laws}\n\n"
        f"# Ticket to qualify: {tid}: {t.get('title', tid)}\n"
        f"Question: {t.get('question', '')}\n"
        f"Acceptance: {t.get('acceptance', '')}\n"
        f"Declared write scope: {files}\n"
        f"Depends on: {deps}\n"
        f"{where}\n"
        "# Task\n"
        "You operate strictly READ-ONLY in the checkout: do not create, edit "
        "or delete any file, do not run git write commands, and do not run "
        "any `codic` mutation except the single qualification command below "
        "(plus `codic propose` / `codic ticket amend` ONLY as listed under "
        "Proposals). Investigate the actual repository - and any reference "
        "implementations the ticket names - proportionally to its complexity, "
        "then QUALIFY the ticket for implementation. Your report must cover, "
        "in order:\n"
        "1. Relevant source files, functions and interfaces (read them, cite "
        "paths).\n"
        "2. Existing mechanisms that can be reused instead of new code.\n"
        "3. Concrete technical implementation direction.\n"
        "4. The COMPLETE initial write scope: every file the implementation "
        f"will need to touch. {cost}; check what a similar past commit touched with "
        "`git show --name-only`.\n"
        "5. Write reservations that already conflict (run "
        "`codic scope show <other> --check <path>` style checks where useful; "
        "read-only). Only an ACTIVE reservation blocks: an unclaimed proposed "
        "ticket that merely declares the same paths is a claim race claim-time "
        "arbitration settles (#259), not a blocker.\n"
        "6. Required dependencies and prerequisites (other tickets that must "
        "finish first).\n"
        "7. Applicable integration gates.\n"
        "8. Whether each acceptance criterion is actually checkable, and how.\n"
        "9. Required execution resources and environments (device lane, "
        "services, environments) - and whether validation can happen BEFORE "
        "the ticket completes.\n"
        "10. Architectural invariants to respect and engineering risks.\n\n"
        "The ticket's question and acceptance are authoritative: you refine "
        "HOW, never silently weaken WHAT.\n\n"
        "# Outcome\n"
        "Pick exactly one outcome:\n"
        "- qualified: implementable as written; your report is the plan.\n"
        "- self_sufficient: the ticket text alone is enough; no plan needed "
        "beyond it (say so briefly - do not pad).\n"
        "- blocked_dependency: needs another ticket to exist or finish "
        "first - name it with `--blocked-by <TICKET>` (repeatable). A "
        "blocked_dependency WITHOUT a named dep cannot ever re-qualify "
        "mechanically: it parks until a maintainer acts, and the "
        "re-qualification check has no dep to watch.\n"
        "- blocked_reservation: files it needs are held by an ACTIVE ticket "
        "(implementing/review/approval/merge); name them and the holder. Do "
        "NOT park on a conflict with an unclaimed proposed ticket's declared "
        "scope - that race is decided at claim (#259).\n"
        "- research_required: unknowns must be researched first; say what.\n"
        "- contract_correction_required: the contract is defective "
        "(unsatisfiable, wrong scope, wrong split); say exactly what to amend.\n"
        "- maintainer_decision: a product/authority call is needed; say which.\n"
        "Any blocked outcome is NOT implementation-eligible and must carry a "
        "reason naming what would unblock it.\n\n"
        "# Proposals\n"
        "You may fix what you found through the existing commands, subject to "
        "standing authority (out-of-authority changes are refused - record "
        "the block instead): `codic propose` to add research/prerequisite "
        "tickets or amend deps/scope of existing tickets, `codic ticket amend "
        "<id> --file <path>` to widen scope (it unions; never drops). Only "
        "propose what the investigation proves necessary.\n\n"
        "# Submit\n"
        "Write your report to a file in your working directory, then record "
        "the qualification by running exactly this command, filling the "
        "outcome word, the guidance file path, and (for blocked outcomes) "
        f"the reason, then stop:\n{scope_cmd}\n")


def implement_prompt(tid: str, t: dict, laws: str, attempt_fail_cmd: str = "",
                     scope_cmd: str = "", gates=None, guidance: str = "",
                     attach_cmd: str = "") -> str:
    tail = _guidance_section(guidance)
    tail += gates_obligation(gates)
    if t.get("evidence_only"):
        tail += ("\n\nThis is a VERIFICATION-ONLY contract (#242): the work "
                 "product is the run-log evidence. If the tree already "
                 "satisfies the acceptance, submit unchanged - record every "
                 "verification command and its output in "
                 ".codic-evidence.md and leave the tree clean. Do not invent "
                 "unnecessary edits.")
    if attach_cmd:
        tail += ("\n\nA long-running or host-side suite the collect harness "
                 "cannot re-run must not live only in the run log: execute it "
                 "through `codic evidence attach` during your turn and its "
                 "result - command, exit code, output, and the tree bytes it "
                 "ran against - is inlined into the submission evidence, "
                 "marked bound or not-bound to the exact revision you submit "
                 "(#256). Run (replacing only the command text):\n"
                 + attach_cmd)
    tail += ("\n\nWhen you have finished, stop and leave the working tree as it "
             "is: the controller commits and submits this clone itself. Do not "
             "push, merge, or write outside this directory.")
    if scope_cmd:
        # Scope-discovery path (maintainer decision): implementation often
        # reveals files the ticket author could not know in advance.
        # Modifying them is allowed; recording the expansion as a
        # reservation keeps effective scope honest in both modes (under
        # enforcement it is also what finalize/merge judge against).
        tail += ("\nIf the correct implementation needs files outside the "
                 "declared write scope, modify them as needed and request "
                 "a write reservation to record the expansion in your "
                 "effective scope. It binds to your current lease, keeps "
                 "this session and worktree alive, and does NOT amend the "
                 "contract or cost a repair attempt; conflicts name the "
                 "owning ticket instead of preempting. Run (replacing "
                 "<path> and <n>):\n" + scope_cmd)
    if attempt_fail_cmd:
        tail += ("\nIf you cannot complete the ticket, run exactly this command, "
                 "replacing only the reason text, then stop:\n" + attempt_fail_cmd)
    return _build_impl_prompt(tid, t, laws) + tail


def review_prompt(tid: str, t: dict, commit: str, diff: str, laws: str,
                  evidence: str = "", submit_cmd: str = "") -> str:
    tail = ("\n\nRecord your verdict by running exactly this command in your "
            "shell, replacing only the decision word (accept or reject) and the "
            "finding text. The command is the authoritative submission; a chat "
            "message or a file is not a verdict:\n" + submit_cmd)
    return _build_review_prompt(tid, t, commit, diff, laws, evidence) + tail


def approve_prompt(tid: str, t: dict, commit: str, diff: str, laws: str,
                   evidence: str = "", submit_cmd: str = "") -> str:
    tail = ("\n\nRecord your verdict by running exactly this command in your "
            "shell, replacing only the decision word (accept or reject) and the "
            "finding text. The command is the authoritative submission; a chat "
            "message or a file is not a verdict:\n" + submit_cmd)
    return _build_approve_prompt(tid, t, commit, diff, laws, evidence) + tail


def resolution_review_prompt(tid: str, t: dict, commit: str, diff: str,
                             laws: str, evidence: str = "",
                             submit_cmd: str = "") -> str:
    """Focused independent review of an integration resolution (issue #142):
    the delta between two already-accepted sides, not a full implementation
    review. Reports how far the checks were walked."""
    integ = t.get("integration") or {}
    impl = str(integ.get("impl_commit") or "")
    base = str(integ.get("base") or "")
    paths = ", ".join(str(p) for p in (integ.get("conflict_paths") or [])) \
        or "(none recorded)"
    pairing = ""
    if integ.get("delta_model"):
        # #243: pairing follows the DELTA author - name them so the reviewer
        # knows whose work they are reviewing and why same-family verdicts
        # will be refused.
        pairing = ("\nPairing binding (#243): this delta was authored by "
                   f"{integ.get('delta_model')}"
                   + (f" (family {integ['delta_family']})"
                      if integ.get("delta_family") else "")
                   + ". A verdict or approval from that family is refused; "
                     "the delta - not the original implementation - is the "
                     "reviewed work.")
    head = (
        "You are performing a FOCUSED INTEGRATION REVIEW of a conflict "
        "resolution, not a full implementation review.\n\n"
        f"The ticket's accepted implementation {impl[:12]} conflicted with "
        f"the integration target ({base[:12]}) in: {paths}. A resolver "
        f"produced revision {commit[:12]} reconciling both sides. Review "
        "ONLY the integration delta:\n"
        f"  1. `git diff {impl[:12]} {commit[:12]}` - what the resolution "
        "changed against the accepted implementation.\n"
        f"  2. `git diff {base[:12]} {commit[:12]}` - what it carries "
        "against the target.\n"
        "Accept only if the resolution preserves the intended functionality "
        "of BOTH previously accepted changes, contains no changes outside "
        "the conflict scope, and leaves no conflict markers. Report "
        "explicitly how far you walked these checks. Reject with findings "
        "if the resolution alters behavior either side was accepted for.\n\n")
    tail = ("\n\nRecord your verdict by running exactly this command in your "
            "shell, replacing only the decision word (accept or reject) and the "
            "finding text. The command is the authoritative submission; a chat "
            "message or a file is not a verdict:\n" + submit_cmd)
    return head + pairing + _build_review_prompt(tid, t, commit, diff, laws,
                                                 evidence) + tail


def recover_prompt(tid: str, t: dict, laws: str, conflicts: list, base: str,
                   impl: str, gates: list, evidence: str, binp: str, root: str,
                   integrator: str) -> str:
    """The integration resolver (issue #142): reconcile the accepted
    implementation with the integration target in an isolated merge worktree
    where the conflicts are already staged. Mechanical reconciliation only;
    genuine engineering change escalates instead of silently expanding the
    resolution."""
    py = sys.executable
    g = "\n".join(f"  - {x}" for x in (gates or [])) or "  (none configured)"
    files = "\n".join(f"  - {p}" for p in (conflicts or [])) or "  (see git status)"
    submit = (f"{py} {binp} --codic {root} resolve submit {tid} "
              f"--integrator {integrator} --commit $(git rev-parse HEAD) "
              "--evidence \"<what you reconciled and how you verified it>\" "
              f"--op-id rs-{tid}-<short-sha>")
    escalate = (f"{py} {binp} --codic {root} resolve escalate {tid} "
                f"--integrator {integrator} --reason \"<the engineering "
                "reason this is not a mechanical conflict>\" "
                f"--op-id re-{tid}-<n>")
    body = (
        "You are the INTEGRATION RESOLVER for one ticket. The implementation "
        "below was already reviewed and approved; it conflicted with the "
        "integration target during merge. Your worktree is reset to the "
        "target with NO merge in progress - run `git merge` on the accepted "
        "implementation below first, then resolve it; do not re-implement."
        "\n\n"
        f"Accepted implementation: {impl}\n"
        f"Integration target:      {base}\n"
        f"Conflicted files:\n{files}\n\n"
        f"## Ticket contract\n- question: {t.get('question', '')}\n"
        f"- acceptance: {t.get('acceptance', '')}\n"
        f"- write scope: {', '.join(t.get('write_scope') or t.get('files') or [])}\n\n"
        "Rules:\n"
        "  1. Preserve the intended functionality of BOTH sides. The "
        "conflicted files above are your resolution scope; do not touch any "
        "other file.\n"
        "  2. Remove every conflict marker. Stage the result with git add; "
        "leave the tree otherwise identical to the merge.\n"
        "  3. Run the required integration gates and make them pass against "
        f"the resolved tree:\n{g}\n"
        "  4. If correct reconciliation requires material behavioral or "
        "architectural change, DO NOT do it: escalate with the precise "
        "engineering reason so the work returns to implementation review.\n"
        "  5. Commit the resolution (git commit, merge commit), then submit "
        "it. Submission is the authoritative transition:\n"
        f"  {submit}\n"
        "  Escalation command:\n"
        f"  {escalate}\n\n"
        f"## Implementation evidence\n{evidence}\n\n"
        f"## Laws\n{laws}\n")
    return body


def finalize_resolution(root, repo, binp, tid, integrator, workdir, impl,
                        base, conflict_paths, model=""):
    """Build the integration resolution submission after the resolver's turn
    settled: commit the reconciliation, bring the objects into the main
    repository, validate mechanically (both parents present, scope held, no
    conflict markers), and submit. Returns (ok, note, sha); a rejection is a
    protocol failure bounded by the recovery guard - never an
    implementation charge."""
    from . import worktree
    clone = Path(workdir)
    if not (clone / ".git").exists():
        return False, "recovery worktree is gone", ""
    # the launcher's project config belongs to neither side of the merge
    (clone / "opencode.json").unlink(missing_ok=True)
    if _g(clone, "ls-files", "-u").stdout.strip():
        return False, "conflicts were left unresolved", ""
    _g(clone, "add", "-A")
    if _g(clone, "diff", "--cached", "--quiet").returncode != 0:
        c = _g(clone, "-c", "user.name=Codicil", "-c", "user.email=codic@invalid",
               "commit", "-q", "-m", f"integration resolution {tid}")
        if c.returncode != 0:
            return False, f"resolution commit failed: {c.stderr.strip()[:200]}", ""
    sha = _g(clone, "rev-parse", "HEAD").stdout.strip()
    if not sha:
        return False, "no resolution commit", ""
    if base and sha == str(base):
        return False, "the worktree contains no reconciliation (still at target)", ""
    if not worktree.fetch_into(Path(repo), clone, sha):
        return False, "resolution commit never reached the main repository", ""
    problems = worktree.validate_resolution(Path(repo), None, sha, impl, base,
                                            list(conflict_paths or []))
    if problems:
        return False, "; ".join(problems), sha
    ev = (f"integration resolution by {integrator}\n"
          f"parents: target={str(base)[:40]} accepted={str(impl)[:40]}\n"
          f"conflicts: {', '.join(str(p) for p in (conflict_paths or [])) or '(clean auto-merge)'}")
    # #243: the resolution's model identity rides the submission; the
    # mechanical/substantive determination is computed from git by the CLI
    # (the owner of git), never asserted by the worker.
    rc = _cli_at(root, binp, "resolve", "submit", tid, "--integrator",
                 integrator, "--commit", sha, "--evidence", ev,
                 "--model", str(model or ""),
                 op=f"rs-{tid}-{sha[:12]}").returncode
    return rc == 0, f"resolve submit rc={rc}", sha


def _ancestor_of(repo: Path, sha: str, tip: str) -> bool:
    """#242: zero work must be read by ANCESTRY, not equality: when another
    ticket merged mid-attempt, the clone HEAD is an ancestor of the moved
    tip - the same zero-diff shape. An unfetched work commit is an unknown
    object to the main repo (rc != 0), so real work never reads as zero."""
    if not sha or not tip:
        return False
    return _g(repo, "merge-base", "--is-ancestor", sha, tip).returncode == 0


def finalize_implement(root, repo, binp, tid, epoch, worker, model, clone,
                       base="main", sub_gates=None,
                       gate_timeout: int = 300,
                       allow_zero_diff: bool = False) -> tuple:
    """Build the implementer submission from the clone after the agent's turn
    has settled (Herdr lifecycle, never a marker file): commit it, enforce
    write scope, bring the commit into the repo, and submit. The resulting
    transition is the submission; a failure to produce work is a substantive
    attempt failure, the only class eligible for escalation.

    Returns (rc, stderr). #208: the caller must not retire the attempt until
    a transition is journalled, so the refusal text travels with the code -
    a submit Rejection that only printed to a swallowed subprocess' stderr
    vanished together with the attempt (impl-t01-a3)."""
    clone = Path(clone)
    (clone / "opencode.json").unlink(missing_ok=True)
    # The worker's own run log: commands, results, exit statuses, tested
    # commit, container identity. It belongs to the immutable submission
    # evidence, not to the tree: collected here, removed before the commit.
    runfile = clone / ".codic-evidence.md"
    try:
        run_md = runfile.read_text(errors="replace").strip()
    except OSError:
        run_md = ""
    runfile.unlink(missing_ok=True)
    # #256: any further `.codic-evidence*.md` artifact (the runner's in-tree
    # draft notes) is likewise never ticket content - collected into the
    # evidence and removed before the commit, so it cannot kill a good
    # attempt at the write-scope check.
    drafts = []
    for leftover in sorted(clone.glob(".codic-evidence*.md")):
        try:
            text = leftover.read_text(errors="replace").strip()
        except OSError:
            text = ""
        leftover.unlink(missing_ok=True)
        if text:
            drafts.append((leftover.name, text))
    if drafts:
        if not run_md:
            run_md, drafts = drafts[0][1], drafts[1:]
        for name, text in drafts:
            run_md += f"\n\n# {name}\n{text}"
    _g(clone, "add", "-A")
    if _g(clone, "diff", "--cached", "--quiet").returncode != 0:
        _g(clone, "commit", "-q", "-m", f"ticket {tid}")
    sha = _g(clone, "rev-parse", "HEAD").stdout.strip()
    tip = _g(repo, "rev-parse", "main").stdout.strip()
    def out(cp):
        return cp.returncode, (cp.stderr or "").strip()[:2000]

    zero_work = bool(sha) and (sha == tip
                               or _ancestor_of(Path(repo), sha, tip))
    if zero_work and allow_zero_diff:
        # #242: verification-only contract - a base that already satisfies
        # the acceptance submits at the current tip with the run log as the
        # work product (fleet T51 burned 3 attempts on a contract that had
        # no satisfiable submission path).
        if not run_md:
            return out(_cli_at(root, binp, "attempt-fail", tid,
                               "--worker", worker, "--epoch", str(epoch),
                               "--reason",
                               "evidence-only contract with zero tree "
                               "changes and an empty run log: the evidence "
                               "is the work product (#242)",
                               "--substantive", op=f"af-{tid}-{epoch}"))
    elif not sha or zero_work:
        # Work-product failure: the attempt produced nothing usable. This is
        # the substantive class eligible for bounded profile escalation.
        return out(_cli_at(root, binp, "attempt-fail", tid, "--worker", worker,
                           "--epoch", str(epoch), "--reason",
                           "agent produced no changes",
                           "--substantive", op=f"af-{tid}-{epoch}"))
    if not worktree.fetch_into(Path(repo), clone, sha):
        # Infrastructure failure, not work product: a sha the main repo has
        # never seen passes scope verification (the clone has the objects)
        # and then poisons the next claim's worktree (#140). Fail the
        # attempt with explicit evidence; record no submission.
        return out(_cli_at(root, binp, "attempt-fail", tid, "--worker", worker,
                           "--epoch", str(epoch), "--reason",
                           f"infra: commit {sha} never reached the main repository "
                           "(clone fetch failed)",
                           op=f"af-fetch-{tid}-{epoch}"))
    t = _ticket_at(root, binp, tid)
    # Cumulative scope: for a repair the diff against the commit's own parent
    # hides paths the rejected implementation introduced.
    viol = scope_violations(root, clone, sha,
                            list(t.get("write_scope") or t.get("files", [])),
                            base=base)
    if viol:
        # Work-product failure: the attempt violated its write scope.
        return out(_cli_at(root, binp, "attempt-fail", tid, "--worker", worker,
                           "--epoch", str(epoch),
                           "--reason", f"write-scope violation: {viol}",
                           "--substantive", op=f"af-{tid}-{epoch}"))
    # Issue #148: run.md is written while the agent works; a result recorded
    # before the last edit silently describes a different tree. The fast,
    # deterministic gates a project names in [integration].submission_gates
    # are re-run here by the harness, IN THIS WORKTREE, against exactly the
    # commit being submitted, and the result is attested into the evidence
    # with the sha. A failure is a work-product failure: it stops the
    # submission before a reviewer, an approver and an integration cycle are
    # spent on a tree that cannot pass the project's own lint.
    ev = f"model={model} commit={sha}"
    if run_md:
        # A reviewer must be able to verify the tested tip and what actually
        # ran from the evidence alone; `model=... commit=...` is not enough
        # when the contract has gate requirements (T24).
        ev += f"\n\n# run.md\n{run_md}"
    # #256: gate output the worker ran during its turns (long host suites the
    # collect harness cannot re-run) rides in bound to these exact bytes.
    from . import attachments
    from codic.paths import Codic
    att_block, _ = attachments.ingest(Codic(Path(root)), tid, epoch,
                                      clone, sha)
    if att_block:
        ev += "\n\n" + att_block
    for block in _submission_gates(clone, sub_gates or [], sha,
                                   int(gate_timeout or 300)):
        if isinstance(block, str):
            ev += "\n\n" + block
        else:   # (reason, excerpt): a gate failed - record no submission
            return out(_cli_at(root, binp, "attempt-fail", tid, "--worker",
                               worker, "--epoch", str(epoch), "--substantive",
                               "--reason",
                               f"submission gate failed: {block[0]}\n{block[1]}"[:4000],
                               op=f"af-gate-{tid}-{epoch}"))
    # #229: the run log is unbounded - a long-context session's evidence
    # exceeds the 128 KiB single-argv cap and the submit exec dies E2BIG
    # (T26-e11). It rides a file; the journal stores it unchanged.
    with tempfile.NamedTemporaryFile(
            "w", suffix=".md", prefix=f"codic-ev-{tid}-", delete=False,
            encoding="utf-8", errors="replace") as fh:
        fh.write(ev)
        evpath = fh.name
    try:
        return out(_cli_at(root, binp, "submit", tid, "--worker", worker,
                           "--epoch", str(epoch),
                           "--commit", sha, "--evidence-file", evpath,
                           op=f"submit-{tid}-{epoch}"))
    finally:
        Path(evpath).unlink(missing_ok=True)


# #291: live gate progress for the runner heartbeat. Submission gates
# run synchronously inside the runner tick for minutes at a time; the
# runner's heartbeat thread copies this snapshot into the durable
# heartbeat record so `codic runner status` can distinguish a healthy
# long gate from a dead runner.
_GATE_PROGRESS: dict = {}
_GATE_LOCK = threading.Lock()


def gate_progress_begin(cmd: str, pid: int | None = None) -> None:
    with _GATE_LOCK:
        _GATE_PROGRESS.clear()
        _GATE_PROGRESS.update(
            {"cmd": str(cmd), "pid": int(pid) if pid else 0,
             "started_at": time.time()})


def gate_progress_end() -> None:
    with _GATE_LOCK:
        _GATE_PROGRESS.clear()


def gate_progress_snapshot() -> dict | None:
    with _GATE_LOCK:
        return dict(_GATE_PROGRESS) or None


def _submission_gates(clone: Path, gates: list[str], sha: str,
                      timeout: int):
    """Yield an evidence block per verified gate, or a (reason, excerpt)
    tuple on the first failure. The worktree equals the committed sha:
    run.md was collected before the commit and may be stale (#148)."""
    if not gates:
        return
    lines = [f"# submission gates (harness-verified at {sha})"]
    for cmd in gates:
        proc = None
        try:
            proc = subprocess.Popen(["bash", "-lc", cmd], cwd=str(clone),
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True)
            gate_progress_begin(cmd, proc.pid)
            try:
                out, err = proc.communicate(timeout=timeout)
                rc = proc.returncode
                err = err or ""
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                rc, out, err = 124, "", f"timed out after {timeout}s"
        except OSError as e:
            rc, out, err = 127, "", f"cannot run: {e}"
        finally:
            if proc is not None:
                gate_progress_end()
        lines.append(f"$ {cmd}")
        lines.append(f"exit: {rc}")
        if rc != 0:
            tail = ((out[-2500:] + "\n" if out else "")
                    + (err[-2500:] if err else ""))
            yield (f"{cmd} (exit {rc}) on the submitted tree", tail)
            return
        lines.append("")
    yield "\n".join(lines)
