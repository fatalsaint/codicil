"""codic.legacy — read a V1 (main-branch) codic installation and map it to V2.

V1 keeps everything the maintainer authored in one clone: ``codic.toml``, the
curated ``## Law`` section of ``state/STATE.md``, and ticket files under
``state/queue/<state>/NNN-slug.md``. V2 splits those into
``capacity.toml``/``policy.toml``, ``laws/*.md`` and journal-backed tickets.

This module is READ-ONLY over the V1 root. It produces the exact V2 files and
ticket proposals; ``codic migrate --legacy`` decides whether to write them.
Nothing here launches an agent or touches a fleet.
"""
from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path

QUEUE_STATES = ("ready", "doing", "review", "reviewed", "held", "blocked", "done")
MODEL_ROLES = {                      # legacy role -> (v2 model key, v2 role table)
    "implementer": ("impl", "implementer"),
    "reviewer": ("rev", "reviewer"),
    "approver": ("appr", "approver"),
    "architect": ("plan", "planner"),
}
ROLE_COUNTS = {"implementer": 3, "reviewer": 1, "approver": 1, "architect": 1}

# Known launchers. Legacy only records launch/model_flag/herdr_kind; the V2
# extra flags (auto-approve, explicit Enter for omp) are added here.
PRESETS = {
    "omp": {"launch": "omp -p", "model_flag": "--model",
            "extra_args": ["--auto-approve", "--allow-home"],
            "herdr_kind": "omp", "cli_model": True, "submit_enter": True},
    "opencode": {"launch": "opencode run", "model_flag": "--model",
                 "extra_args": ["--auto"], "herdr_kind": "opencode"},
    "claude": {"launch": "claude", "model_flag": "--model",
               "herdr_kind": "claude", "cli_model": True},
    "codex": {"launch": "codex", "model_flag": "-m",
              "herdr_kind": "codex", "cli_model": True},
    "gemini": {"launch": "gemini", "model_flag": "-m",
               "herdr_kind": "gemini", "cli_model": True},
    "qwen": {"launch": "qwen", "model_flag": "-m",
             "herdr_kind": "qwen", "cli_model": True},
}

_FM_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.S)
_LAW_RE = re.compile(r"^- \[L(\d+)\]\s+(.*?)\s+\(([^,]+),\s*(\d{4}-\d{2}-\d{2})\)\s*$")
_CITE_RE = re.compile(r"^\[L(\d+)\]\s+(.*)$")


def find(path) -> Path | None:
    """Return the V1 ``.codic`` root for a repo, a ``.codic`` path, or a parent."""
    p = Path(path)
    for c in (p, p / ".codic"):
        if (c / "codic.toml").is_file():
            state_dir = _state_dir(c)
            if (c / state_dir / "queue").is_dir():
                return c
    return None


def _state_dir(root: Path) -> str:
    try:
        with open(Path(root) / "codic.toml", "rb") as fh:
            cfg = tomllib.load(fh)
        return str((cfg.get("codic") or {}).get("state_dir") or "state")
    except Exception:  # noqa: BLE001 - unreadable config: use the V1 default
        return "state"


def _q(value) -> str:
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _arr(values) -> str:
    return "[" + ", ".join(_q(v) for v in values) + "]"


def _block(lines: list[str], i: int, total: int) -> tuple[list[str], int]:
    out = []
    while i < total and (lines[i].startswith((" ", "\t")) or not lines[i].strip()):
        out.append(lines[i])
        i += 1
    return out, i


def parse_frontmatter(text: str) -> dict:
    """Permissive V1 frontmatter parser (the legacy schema, not V2's)."""
    m = _FM_RE.match(text)
    if not m:
        return {}
    lines = m.group(1).splitlines()
    fm: dict = {}
    i = 0
    while i < len(lines):
        raw = lines[i]
        if not raw.strip() or raw.lstrip().startswith("#") or raw[:1] in (" ", "\t"):
            i += 1
            continue
        if ":" not in raw:
            i += 1
            continue
        key, rest = raw.split(":", 1)
        key, rest = key.strip(), rest.strip()
        if rest in (">", "|", ">-", "|-"):
            block, i = _block(lines, i + 1, len(lines))
            fm[key] = " ".join(b.strip() for b in block if b.strip())
            continue
        if rest.startswith("[") and rest.endswith("]"):
            inner = rest[1:-1].strip()
            fm[key] = [x.strip().strip("\"'") for x in inner.split(",") if x.strip()]
            i += 1
            continue
        if not rest:
            block, i = _block(lines, i + 1, len(lines))
            items = []
            for b in block:
                s = b.strip()
                if s.startswith("- "):
                    items.append(s[2:].strip().strip("\"'"))
            fm[key] = items
            continue
        fm[key] = rest.strip("\"'")
        i += 1
    return fm


def parse_laws(text: str) -> list[dict]:
    m = re.search(r"^## Law\s*$(.*?)(?=^## |\Z)", text, re.M | re.S)
    laws = []
    for line in (m.group(1) if m else "").splitlines():
        line = line.strip()
        if not line.startswith("- "):
            continue
        body = line[2:].strip()
        lm = _LAW_RE.match(body)
        if lm:
            laws.append({"cite": f"L{lm.group(1)}", "text": lm.group(2),
                         "owner": lm.group(3).strip(), "date": lm.group(4)})
            continue
        cm = _CITE_RE.match(body)
        laws.append({"cite": f"L{cm.group(1)}" if cm else "",
                     "text": cm.group(2) if cm else body,
                     "owner": "", "date": ""})
    return laws


def read_tickets(root: Path, state_dir: str = "state") -> list[dict]:
    queue = Path(root) / state_dir / "queue"
    tickets = []
    for state in QUEUE_STATES:
        for path in sorted((queue / state).glob("*.md")):
            if path.name == "BOARD.md":
                continue
            fm = parse_frontmatter(path.read_text())
            if "id" not in fm:
                continue
            tickets.append({**fm, "state": state, "path": path})
    return tickets


def read(root) -> dict:
    root = Path(root)
    with open(root / "codic.toml", "rb") as fh:
        cfg = tomllib.load(fh)
    state_dir = str((cfg.get("codic") or {}).get("state_dir") or "state")
    state_md = root / state_dir / "STATE.md"
    notes = root / state_dir / "NOTES.md"
    text = state_md.read_text(errors="replace") if state_md.exists() else ""
    ledger = notes.read_text(errors="replace") if notes.exists() else ""
    return {"root": root, "repo": root.parent, "cfg": cfg,
            "laws": parse_laws(text),
            "objectives_text": _section(text, "Objectives"),
            "ledger_entries": len(re.findall(r"^## \[L\d+\]", ledger, re.M)),
            "tickets": read_tickets(root, state_dir)}


def _section(text: str, name: str) -> str:
    m = re.search(rf"^## {name}\s*$(.*?)(?=^## |\Z)", text, re.M | re.S)
    return m.group(1).strip() if m else ""


def _family(model: str) -> str:
    m = model.lower()
    for needle, family in (("deepseek", "deepseek"), ("claude", "anthropic"),
                           ("opus", "anthropic"), ("sonnet", "anthropic"),
                           ("haiku", "anthropic"), ("gpt", "openai"),
                           ("gemini", "google"), ("qwen", "qwen"),
                           ("llama", "local"), ("local", "local")):
        if needle in m:
            return family
    return model.split("/", 1)[0] if "/" in model else "unknown"


def _branch(repo: Path) -> str:
    r = subprocess.run(["git", "-C", str(repo), "symbolic-ref", "--short", "HEAD"],
                       capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else "main"


def map_capacity(project: dict) -> tuple[str, dict]:
    cfg = project["cfg"]
    harness = cfg.get("harness", {}) or {}
    agents_cfg = cfg.get("agents", {}) or {}
    coding = cfg.get("coding_agents", {}) or {}
    default_agent = str((cfg.get("coding_agent") or {}).get("default", "") or "omp")
    llm_model = str((cfg.get("llm") or {}).get("model", "") or "")
    report = {"mapped_roles": [], "skipped_roles": [], "missing_models": [],
              "providers_synthesized": [], "agents_used": [],
              "cost_assumed_free": [], "unsupported_roles": [],
              "backend": str(harness.get("backend", "herdr")),
              "branch": _branch(Path(project["repo"]))}
    models: dict[str, dict] = {}
    roles: list[tuple[str, str]] = []       # (v2 role, model key)
    counts = 0
    for role, (key, v2role) in MODEL_ROLES.items():
        rc = dict(ROLE_DEFAULTS_FALLBACK(role))
        rc.update(agents_cfg.get(role, {}) or {})
        model = str(rc.get("model") or llm_model or "").strip()
        agent = str(rc.get("agent") or default_agent or "").strip()
        if not model or not agent:
            report["missing_models"].append({"role": role, "model": model,
                                             "agent": agent})
            continue
        models[key] = {"role": role, "agent": agent, "model": model,
                       "count": int(rc.get("count", ROLE_COUNTS[role]) or 1)}
        roles.append((v2role, key))
        counts += int(models[key]["count"])
        if agent not in report["agents_used"]:
            report["agents_used"].append(agent)
    for role in ("orchestrator", "supervisor"):
        if role in agents_cfg:
            report["unsupported_roles"].append(role)

    lines = ["# Migrated from legacy codic.toml by `codic migrate --legacy`.",
             "# Review the model/provider strings and cost classes before running.", "",
             "[pool]", f"global = {max(1, counts)}", ""]
    for key, mc in models.items():
        agent, model = mc["agent"], mc["model"]
        if agent not in report["providers_synthesized"]:
            report["providers_synthesized"].append(agent)
            lines += [f"[providers.{_q(agent)}]", "available = true",
                      'quota = "available"', ""]
        cost = "local" if _family(model) == "local" else "free"
        if cost == "free":
            report["cost_assumed_free"].append({"role": mc["role"], "model": model})
        lines += [f"[models.{_q(key)}]", f"family = {_q(_family(model))}",
                  f"provider = {_q(agent)}", f"cost = {_q(cost)}",
                  f"agent_model = {_q(model)}", f"agent = {_q(agent)}", ""]
        report["mapped_roles"].append({"legacy": mc["role"], "model": key,
                                       "agent": agent, "agent_model": model})
    for v2role, key in roles:
        lines += [f"[roles.{_q(v2role)}]", f"models = {_arr([key])}"]
        if v2role == "reviewer":
            lines.append('independent_of = ["implementer"]')
        elif v2role == "approver":
            lines.append('independent_of = ["implementer", "reviewer"]')
        lines.append("")
    backend = report["backend"]
    if backend == "tmux":
        report["backend"] = backend = "none"
        report["backend_note"] = "tmux is not a V2 harness; use herdr or none"
    lines += ["[integration]", f"branch = {_q(report['branch'])}", "",
              "[harness]", f"backend = {_q(backend)}",
              f"herdr_session = {_q(harness.get('herdr_session', '') or '')}",
              f"workspace = {_q(harness.get('workspace', '') or 'codic')}", "",
              "[coding_agent]", f"default = {_q(default_agent)}", ""]
    for agent in report["agents_used"]:
        if agent in PRESETS:
            # V2 launcher semantics differ from V1: use the known V2 preset
            # (headless launch + native flags) and ignore the legacy TUI form.
            spec = dict(PRESETS[agent])
        else:
            spec = {"launch": agent}
            spec.update({k: v for k, v in (coding.get(agent) or {}).items()
                         if k in ("launch", "model_flag", "herdr_kind")})
            if not spec.get("launch"):
                spec["launch"] = agent
            if spec.get("model_flag"):
                spec["cli_model"] = True
        lines += [f"[coding_agents.{_q(agent)}]", f"launch = {_q(spec['launch'])}"]
        if spec.get("model_flag"):
            lines.append(f"model_flag = {_q(spec['model_flag'])}")
        if spec.get("extra_args"):
            lines.append(f"extra_args = {_arr(spec['extra_args'])}")
        if spec.get("herdr_kind"):
            lines.append(f"herdr_kind = {_q(spec['herdr_kind'])}")
        if spec.get("cli_model"):
            lines.append("cli_model = true")
        if spec.get("submit_enter"):
            lines.append("submit_enter = true")
        lines.append("")
    strict = bool((cfg.get("review") or {}).get("cross_family", False))
    lines += ["[policy]", f"strict_family_separation = {str(strict).lower()}", ""]
    return "\n".join(lines), report


def ROLE_DEFAULTS_FALLBACK(role: str) -> dict:
    return {"count": ROLE_COUNTS.get(role, 1), "agent": "", "model": "", "args": []}


def map_policy(project: dict) -> str:
    return ("# Migrated from legacy codic; legacy had no V2 policy table.\n"
            "# Defaults are fail-closed: no metered spend, no auto-amendment.\n"
            "[authority]\nspend_classes = []\n"
            "[amendment]\nauto = \"none\"\nscope_files = []\n"
            "[budget]\nmetered = \"deny\"\ncap_claims = 0\n")


def law_files(project: dict) -> list[tuple[str, str]]:
    out = []
    for i, law in enumerate(project["laws"], 1):
        ident = f"LEGACY-{i:03d}"
        cite = f"[{law['cite']}] " if law.get("cite") else ""
        meta = f" ({law['owner']}, {law['date']})" if law.get("owner") else ""
        out.append((f"{ident}.md",
                    f"---\nid: {ident}\nrevision: 1\nkind: judgment\n---\n"
                    f"{cite}{law['text']}{meta}\n"))
    return out


def ticket_adds(project: dict, state) -> tuple[list[dict], dict]:
    tickets = project["tickets"]
    report = {"total": len(tickets), "importable": 0, "skipped_done": [],
              "skipped_existing": [], "role_remapped": [],
              "dangling_deps_dropped": [], "deps_satisfied": [],
              "write_conflicts": [], "missing_acceptance": []}
    importable_ids = {str(t["id"]) for t in tickets
                      if t.get("state") != "done" and str(t["id"]) not in state.tickets}
    adds = []
    seen_files: dict[str, str] = {}
    for t in tickets:
        tid = str(t["id"])
        if t.get("state") == "done":
            report["skipped_done"].append(tid)
            continue
        if tid in state.tickets:
            report["skipped_existing"].append(tid)
            continue
        role = str(t.get("role", "implementer"))
        if role not in ("implementer", "reviewer", "approver"):
            report["role_remapped"].append({"ticket": tid, "from": role,
                                            "to": "implementer"})
            role = "implementer"
        acceptance = t.get("acceptance") or []
        if isinstance(acceptance, list):
            acceptance = " && ".join(acceptance)
        acceptance = str(acceptance)
        if not acceptance:
            report["missing_acceptance"].append(tid)
        deps = t.get("blocked-by") or t.get("deps") or []
        if isinstance(deps, str):
            deps = [deps]
        kept = []
        for dep in (str(d) for d in deps):
            if dep in importable_ids or state.get(dep) is not None:
                kept.append(dep)
            elif dep in {str(x["id"]) for x in tickets}:
                report["deps_satisfied"].append({"ticket": tid, "dep": dep})
            else:
                report["dangling_deps_dropped"].append({"ticket": tid, "dep": dep})
        files = t.get("files") or []
        if isinstance(files, str):
            files = [files]
        files = [str(f) for f in files]
        for f in files:
            if f in seen_files:
                report["write_conflicts"].append({"ticket": tid, "file": f,
                                                  "with": seen_files[f]})
            else:
                seen_files[f] = tid
        question = str(t.get("question") or "").strip() or str(t.get("title") or tid)
        try:
            priority = int(str(t.get("priority", 0) or 0))
        except ValueError:
            priority = 0
        adds.append({"id": tid, "title": str(t.get("title") or tid),
                     "role": role, "question": question,
                     "acceptance": acceptance, "files": files, "deps": kept,
                     "priority": priority,
                     "objective": str(t.get("objective") or "legacy")})
    report["importable"] = len(adds)
    return adds, report


def objectives_text(adds: list[dict]) -> str:
    if not adds:
        return ""
    return ("# Migrated tickets are grouped under one objective so the board\n"
            "# shows their remaining work.\n"
            "[[objective]]\nid = \"legacy\"\ntitle = \"Migrated legacy work\"\n"
            "tickets = []\n")


def plan(project: dict, state) -> dict:
    capacity, capacity_report = map_capacity(project)
    adds, ticket_report = ticket_adds(project, state)
    return {"capacity": capacity, "capacity_report": capacity_report,
            "policy": map_policy(project),
            "laws": law_files(project),
            "objectives": objectives_text(adds),
            "adds": adds, "tickets_report": ticket_report,
            "ledger_entries": project["ledger_entries"],
            "objectives_text": project["objectives_text"]}
