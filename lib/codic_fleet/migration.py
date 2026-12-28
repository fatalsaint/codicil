"""codic.migration — explicit, reversible V1 -> V2 migration (SPEC 10).

Migration is a separate, deliberate maintainer operation. It NEVER imports live
V1 state automatically and NEVER writes the V2 journal on its own: it reads a
V1 EXPORT (a snapshot the maintainer produced) and turns it into V2 ticket
proposals plus a dry-run report. Applying is an ordinary maintainer proposal
(codic migrate --apply), journaled and idempotent by op_id, so it can be
retried safely and reversed by cancelling the imported tickets. The V1 source
is read-only throughout; the maintainer keeps their own V1 backup.

Only open work is imported. A V1 ticket that was already done or cancelled is
reported and skipped — V2 requires accepted+integrated evidence for `done`,
which a V1 status flag cannot supply, so finished work is not silently
re-created as finished. In-flight V1 work is imported as `proposed` (a fresh
V2 lease), never as a live lease.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

_FM_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.S)


def _parse_md(text: str) -> dict:
    m = _FM_RE.match(text)
    fm: dict[str, object] = {}
    body = text
    if m:
        body = text[m.end():]
        for line in m.group(1).splitlines():
            line = line.split("#", 1)[0].rstrip()
            if not line or ":" not in line:
                continue
            k, v = line.split(":", 1)
            fm[k.strip()] = v.strip()
    return fm, body.strip()


def load_export(path: Path) -> dict:
    """Read a V1 export: a JSON file {tickets:[...], laws:[...]} or a directory
    of ticket markdown files with front matter. Returns a normalized dict."""
    path = Path(path)
    if path.is_dir():
        tickets = []
        for p in sorted(path.glob("*.md")):
            fm, body = _parse_md(p.read_text())
            if "id" not in fm:
                continue
            tickets.append({
                "id": str(fm["id"]), "title": str(fm.get("title", fm["id"])),
                "role": str(fm.get("role", "implementer")),
                "status": str(fm.get("status", "proposed")),
                "deps": _as_list(fm.get("deps")), "priority": int(fm.get("priority", 0)),
                "objective": str(fm.get("objective", "")),
                "files": _as_list(fm.get("files")), "question": body,
                "acceptance": str(fm.get("acceptance", ""))})
        return {"tickets": tickets, "laws": []}
    data = json.loads(path.read_text())
    return {"tickets": data.get("tickets", []), "laws": data.get("laws", [])}


def _as_list(v):
    if v is None:
        return []
    if isinstance(v, list):
        return [str(x) for x in v]
    s = str(v).strip()
    if s.startswith("[") and s.endswith("]"):
        return [x.strip().strip('"\'') for x in s[1:-1].split(",") if x.strip()]
    return [s] if s else []


def plan(state, export: dict) -> tuple[list[dict], dict]:
    """Build V2 add-proposals from a V1 export and a dry-run report. Pure: it
    reads state only to detect id collisions and dangling deps; it writes
    nothing."""
    tickets = export.get("tickets")
    ids = {str(t["id"]) for t in tickets}

    def _importable(t):
        st = str(t.get("status", "proposed"))
        return st not in ("done", "cancelled") and str(t["id"]) not in state.tickets

    imported_ids = {str(t["id"]) for t in tickets if _importable(t)}
    adds: list[dict] = []
    report = {"total": len(tickets), "importable": 0, "skipped_done": 0,
              "skipped_cancelled": 0, "skipped_existing": 0,
              "deps_satisfied_by_done": [], "dangling_deps_dropped": [],
              "conflicts": [], "laws": len(export.get("laws", []))}
    seen_files: dict[str, str] = {}
    for t in tickets:
        tid = str(t["id"])
        status = str(t.get("status", "proposed"))
        if status == "done":
            report["skipped_done"] += 1
            continue
        if status == "cancelled":
            report["skipped_cancelled"] += 1
            continue
        if tid in state.tickets:
            report["skipped_existing"] += 1
            continue
        deps = [str(d) for d in t.get("deps", [])]
        kept = []
        for d in deps:
            if d in imported_ids or state.get(d) is not None:
                kept.append(d)
            elif d in ids:
                # the dependency was already done/cancelled in V1: it is
                # satisfied, so the edge is dropped rather than left dangling
                report["deps_satisfied_by_done"].append({"ticket": tid, "dep": d})
            else:
                report["dangling_deps_dropped"].append({"ticket": tid, "dep": d})
        files = [str(f) for f in t.get("files", [])]
        for f in files:
            if f in seen_files:
                report["conflicts"].append({"ticket": tid, "file": f, "with": seen_files[f]})
            else:
                seen_files[f] = tid
        adds.append({"id": tid, "title": t.get("title", tid),
                     "role": t.get("role", "implementer"),
                     "question": t.get("question", ""), "acceptance": t.get("acceptance", ""),
                     "files": files, "deps": kept,
                     "priority": int(t.get("priority", 0)),
                     "objective": str(t.get("objective", ""))})
    report["importable"] = len(adds)
    return adds, report
