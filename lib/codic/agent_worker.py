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
from pathlib import Path

from .capacity import Capacity
from . import worktree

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
    """Role skill text, reused from Codicil's role prompts when present."""
    path = Path(__file__).resolve().parents[2] / "codicil-v2" / "skills" / f"{name}.md"
    try:
        return path.read_text()
    except OSError:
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
    kind = cap.agent_kind(model)
    launcher = cap.coding_agent(kind)
    launch = shlex.split(str(launcher.get("launch", "")))
    if not launch:
        raise SystemExit(f"agent_worker: model {model!r} has no [coding_agents.<kind>] "
                         f"launcher (kind={kind!r}); refusing to fall back to mock")
    real = cap.agent_model(model)
    if not real:
        raise SystemExit(f"agent_worker: model {model!r} has no agent_model; refusing "
                         f"to fall back to mock")
    argv = launch[:]
    flag = str(launcher.get("model_flag", "") or "")
    if flag:
        argv += [flag, real]
    argv += [str(a) for a in launcher.get("extra_args", []) or []]
    argv.append(prompt)
    return argv


def native_agent_args(cap: Capacity, model: str) -> list[str]:
    """Arguments for an interactive Herdr agent when the agent takes its model
    on the command line (e.g. omp). Empty for agents that only read a project
    config file (e.g. the opencode TUI)."""
    kind = cap.agent_kind(model)
    spec = cap.coding_agent(kind)
    real = cap.agent_model(model)
    if not real or not spec.get("cli_model"):
        return []
    args: list[str] = []
    flag = str(spec.get("model_flag", "") or "")
    if flag:
        args += [flag, real]
    args += [str(a) for a in spec.get("extra_args", []) or []]
    return args


def _run_agent(cap: Capacity, model: str, prompt: str, cwd: Path) -> tuple[int, str, str]:
    argv = _agent_argv(cap, model, prompt)
    # opencode resolves the project directory from the inherited PWD, not the
    # subprocess cwd; without this it edits the operator's checkout instead of
    # the isolated clone (observed). Bind PWD to the worktree.
    env = {**os.environ, "PWD": str(cwd)}
    try:
        cp = subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True,
                            text=True, timeout=_timeout())
    except FileNotFoundError as e:
        return 127, "", f"agent executable not found: {e}"
    except subprocess.TimeoutExpired:
        return 124, "", f"agent timed out after {_timeout()}s"
    return cp.returncode, cp.stdout, cp.stderr


def _build_impl_prompt(tid: str, t: dict, laws: str) -> str:
    files = ", ".join(t.get("files", [])) or "(none declared)"
    return (
        f"{_skill('implementer')}\n\n"
        f"# Ticket {tid}: {t.get('title', tid)}\n"
        f"Repository: {_repo()}\n"
        f"Question: {t.get('question', '')}\n"
        f"Acceptance: {t.get('acceptance', '')}\n"
        f"Write scope (modify ONLY these paths): {files}\n\n"
        f"# Laws\n{laws}\n\n"
        "Implement the ticket now. Do not run git commands; the harness commits "
        "and records evidence. Stop when the acceptance criteria are met."
    )


def _build_review_prompt(tid: str, t: dict, commit: str, diff: str, laws: str,
                         evidence: str = "") -> str:
    ev = f"\n# Evidence\n{evidence[:8000]}\n" if evidence else ""
    return (
        f"{_skill('reviewer')}\n\n"
        f"# Review ticket {tid}: {t.get('title', tid)}\n"
        f"Question: {t.get('question', '')}\n"
        f"Acceptance: {t.get('acceptance', '')}\n"
        f"Commit under review: {commit}\n\n"
        f"# Diff\n{diff[:20000]}\n{ev}\n"
        f"# Laws\n{laws}\n\n"
        "Judge against the contract and the diff. End with exactly one line: "
        "'DECISION: accept' or 'DECISION: reject', then concrete findings."
    )


def _build_approve_prompt(tid: str, t: dict, commit: str, diff: str, laws: str,
                          evidence: str = "") -> str:
    ev = f"\n# Evidence\n{evidence[:8000]}\n" if evidence else ""
    return (
        f"{_skill('approver')}\n\n"
        f"# Approve ticket {tid}: {t.get('title', tid)}\n"
        f"Acceptance: {t.get('acceptance', '')}\n"
        f"Reviewed commit: {commit}\n"
        f"Review verdict: {json.dumps(t.get('review') or {})}\n\n"
        f"# Diff\n{diff[:20000]}\n{ev}\n"
        f"# Laws\n{laws}\n\n"
        "Confirm the gate to done is met. End with exactly one line: "
        "'DECISION: accept' or 'DECISION: reject', then findings."
    )


def acceptance_prompt(tid: str, t: dict, spec: str, evidence: str,
                      commands_ok: bool, laws: str, clone: str = "") -> str:
    acc = (f"`{Path(clone) / '.codic' / 'acceptance.json'}`" if clone
           else "`.codic/acceptance.json`")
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
        "fulfil the specification, reject and propose small corrective tickets "
        "through the normal proposal mechanism. Corrective tickets must be "
        "independently implementable, have machine-checkable acceptance, use a "
        "configured role, and carry this objective id.\n\n"
        f"Write exactly one JSON object to {acc} (create the directory if "
        "needed; write it at exactly that path, not relative to any other "
        "repository root), then stop:\n"
        '{"decision":"accept"|"reject","reason":"specific evidence",'
        '"corrective":{"add":[{"id":"...","title":"...","role":"implementer",'
        '"question":"...","acceptance":"...","files":["..."],"deps":[],'
        '"objective":"<objective>"}],"amend":[]}}\n'
        "An accept requires no corrective work."
    )


def finalize_acceptance(root, binp, tid: str, epoch: int, worker: str,
                        env: dict, clone: str) -> int:
    """Read the temporary integrator's structured decision, apply corrective
    proposals through the CLI, then close the gate. A malformed decision is a
    rejection, never an implicit pass."""
    base = Path(clone) if clone else Path(".")
    path = base / ".codic" / "acceptance.json"
    data: dict = {}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        data = {"decision": "reject", "reason": f"no structured decision: {e}"}
    decision = str(data.get("decision", "reject")).lower()
    if decision not in ("accept", "reject"):
        decision = "reject"
    reason = str(data.get("reason", "")) or "no reason supplied"
    ev_path = str(env.get("evidence", ""))
    try:
        evidence = Path(ev_path).read_text(errors="replace")
    except OSError:
        evidence = ""
    combined = (evidence + "\n\n# Integration review\n" + reason + "\n")
    out_path = Path(env.get("evidence", "") or (base / ".codic" / "acceptance.md"))
    try:
        out_path.write_text(combined)
    except OSError:
        pass
    corrective = data.get("corrective") or {}
    if not isinstance(corrective, dict):
        corrective = {}
    adds, amends = corrective.get("add") or [], corrective.get("amend") or []
    args = ["accept", tid, "--worker", worker, "--epoch", str(epoch),
            "--decision", decision, "--commit", str(env.get("commit", "")),
            "--reason", reason, "--evidence-file", str(out_path),
            "--role", "integrator"]
    if decision == "reject" and (adds or amends):
        cpath = Path(str(env.get("evidence", "")) + ".corrective.json")
        try:
            cpath.write_text(json.dumps({"add": adds, "amend": amends}))
            args += ["--corrective-file", str(cpath)]
        except OSError:
            pass
    return _cli_at(root, binp, *args, op=f"accept-{tid}-{epoch}").returncode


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
        f"Every ticket MUST use one of these configured roles: {role_list}. "
        "Use 'implementer' for code work; do not invent roles such as tester. "
        "Create ONLY implementation tickets. Do NOT create review, approval or "
        "acceptance-gate tickets: those are created by the controller.\n\n"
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

    prompt = _build_impl_prompt(tid, t, _laws_text())
    rc, out, err = _run_agent(cap, model, prompt, wt)
    if rc != 0:
        return _attempt_fail(tid, worker, epoch,
                             f"agent exit {rc}: {(err or out).strip()[-400:]}")
    worktree.commit_all(wt, f"ticket {tid}: {t.get('title', tid)}")
    sha = worktree.head(wt)
    if not sha or sha == base:
        return _attempt_fail(tid, worker, epoch, "agent produced no changes")

    # bring the commit into the main repo so scope verification and the merge
    # backend can see it, then verify the changed paths in the clone.
    worktree.fetch_into(_repo(), wt, tid, int(epoch))
    viol = worktree.verify_scope(wt, sha, list(t.get("files", [])))
    if viol:
        return _attempt_fail(tid, worker, epoch,
                             f"write-scope violation (outside ticket files): {viol}")

    evidence = (f"model={cap.agent_model(model)} commit={sha}\n"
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
            if cap.agent_model(m):
                return m
    for m in cap.models:
        if cap.agent_model(m):
            return m
    raise SystemExit("agent_worker: no model has an agent_model for the planner")


def extract_json(text: str) -> dict:
    block = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text or "", re.S)
    raw = block.group(1) if block else None
    if raw is None and text:
        i = text.find("{")
        if i >= 0:
            try:
                obj, _ = json.JSONDecoder().raw_decode(text[i:])
                return obj if isinstance(obj, dict) else {}
            except ValueError:
                return {}
    if raw is None:
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        return {}


def plan_from_spec(spec_paths: list[Path], cwd: Path, context: str = "") -> dict:
    """Run the temporary planning agent over SPEC.md (+ optional PLAN.md) and
    return structured proposals for the controller to validate and apply."""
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
    if rc != 0:
        raise SystemExit(f"planner agent failed (rc={rc}): {(err or out).strip()[-800:]}")
    data = extract_json(out)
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


def implement_prompt(tid: str, t: dict, laws: str, clone: str = "") -> str:
    done = f"`{Path(clone) / '.codic' / 'DONE'}`" if clone else "`.codic/DONE`"
    return (_build_impl_prompt(tid, t, laws) +
            f"\n\nWhen you have finished, create the file {done} (create the "
            "directory if needed) and stop. Write it at exactly that path; do "
            "not resolve it against any other repository root.")


def review_prompt(tid: str, t: dict, commit: str, diff: str, laws: str,
                  evidence: str = "", clone: str = "") -> str:
    dec = f"`{Path(clone) / '.codic' / 'decision'}`" if clone else "`.codic/decision`"
    return (_build_review_prompt(tid, t, commit, diff, laws, evidence) +
            f"\n\nWrite your decision to the file {dec}. The file must start "
            "with exactly 'DECISION: accept' or 'DECISION: reject', followed by "
            "findings, then stop. Write it at exactly that path; do not resolve "
            "it against any other repository root.")


def approve_prompt(tid: str, t: dict, commit: str, diff: str, laws: str,
                   evidence: str = "", clone: str = "") -> str:
    dec = f"`{Path(clone) / '.codic' / 'decision'}`" if clone else "`.codic/decision`"
    return (_build_approve_prompt(tid, t, commit, diff, laws, evidence) +
            f"\n\nWrite your decision to the file {dec}. The file must start "
            "with exactly 'DECISION: accept' or 'DECISION: reject', followed by "
            "findings, then stop. Write it at exactly that path; do not resolve "
            "it against any other repository root.")


def finalize_implement(root, repo, binp, tid, epoch, worker, model, clone) -> int:
    """After the native implementer agent reports done, commit its clone,
    enforce write scope, bring the commit into the repo, and submit."""
    clone = Path(clone)
    (clone / "opencode.json").unlink(missing_ok=True)
    _g(clone, "add", "-A")
    if _g(clone, "diff", "--cached", "--quiet").returncode != 0:
        _g(clone, "commit", "-q", "-m", f"ticket {tid}")
    sha = _g(clone, "rev-parse", "HEAD").stdout.strip()
    tip = _g(repo, "rev-parse", "main").stdout.strip()
    if not sha or sha == tip:
        # Work-product failure: the attempt produced nothing usable. This is
        # the substantive class eligible for bounded profile escalation.
        return _cli_at(root, binp, "attempt-fail", tid, "--worker", worker, "--epoch",
                       str(epoch), "--reason", "agent produced no changes",
                       "--substantive", op=f"af-{tid}-{epoch}").returncode
    worktree.fetch_into(Path(repo), clone, tid, int(epoch))
    t = _ticket_at(root, binp, tid)
    viol = worktree.verify_scope(clone, sha, list(t.get("files", [])))
    if viol:
        # Work-product failure: the attempt violated its write scope.
        return _cli_at(root, binp, "attempt-fail", tid, "--worker", worker, "--epoch",
                       str(epoch), "--reason", f"write-scope violation: {viol}",
                       "--substantive", op=f"af-{tid}-{epoch}").returncode
    ev = f"model={model} commit={sha}"
    return _cli_at(root, binp, "submit", tid, "--worker", worker, "--epoch", str(epoch),
                   "--commit", sha, "--evidence", ev,
                   op=f"submit-{tid}-{epoch}").returncode


def _decision(text: str) -> tuple[str, list[str]]:
    m = DECISION_RE.search(text or "")
    if not m:
        return "reject", [f"agent produced no decision: {(text or '').strip()[-400:]}"]
    return m.group(1).lower(), [(text or "").strip()[-1000:]]


def finalize_review(root, binp, tid, commit, reviewer, model, text) -> int:
    decision, findings = _decision(text)
    args = ["verdict", tid, decision, "--reviewer", reviewer, "--commit", commit,
            "--model", model]
    for f in findings:
        args += ["--finding", f]
    return _cli_at(root, binp, *args, op=f"verdict-{tid}-{commit[:8]}").returncode


def finalize_approve(root, binp, tid, commit, approver, model, text) -> int:
    decision, findings = _decision(text)
    args = ["approve", tid, decision, "--approver", approver, "--commit", commit,
            "--model", model]
    for f in findings:
        args += ["--finding", f]
    return _cli_at(root, binp, *args, op=f"approve-{tid}-{commit[:8]}").returncode
