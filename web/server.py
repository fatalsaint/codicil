#!/usr/bin/env python3
"""Codicil Board web API + static server (stdlib only).

Serves the Blood-built kanban site (target/dist, see README.md) and a
small JSON API backed directly by a Controller on the target project:
all mutations go through normal transacts (single-writer lock, lease
fences and policy validation apply exactly as for the CLI).

    python3 web/server.py [--codic .codic] [--dist target/dist]
                          [--host 127.0.0.1] [--port 8765]

Binds localhost by default; there is no authentication. Do not expose
it beyond your own machine.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import sys
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from codic import eligibility  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.journal import JournalError  # noqa: E402
from codic.paths import Codic  # noqa: E402

MAINT = {"role": "maintainer", "id": "web"}
ROOT = Path(__file__).resolve().parent


def _op(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def ticket_payload(t, dependents=(), dep_status=None) -> dict:
    deps = []
    for d in getattr(t, "deps", []) or []:
        deps.append({"id": str(d),
                     "status": (dep_status or {}).get(str(d), "missing")})
    return {
        "id": t.id,
        "title": getattr(t, "title", "") or "",
        "status": t.status,
        "priority": int(getattr(t, "priority", 0) or 0),
        "question": str((t.contract or {}).get("question", "")),
        "acceptance": str((t.contract or {}).get("acceptance", "")),
        "files": list(t.contract.get("files", []) or []),
        "held": bool(getattr(t, "held", False)),
        "objective": str(getattr(t, "objective", "") or ""),
        "labels": [str(x) for x in ((t.contract or {}).get("labels") or [])],
        "deps": deps,
        "dependents": [str(d) for d in dependents],
    }


def labels_from_body(value) -> list[str]:
    """Accept labels as one comma-separated string or a list of strings."""
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        raise Rejection("labels must be a string or a list of strings")
    out: list[str] = []
    for item in values:
        if not isinstance(item, str):
            raise Rejection("labels must be a string or a list of strings")
        for part in item.split(","):
            label = part.strip()
            if label and label not in out:
                out.append(label)
    return out


def full_ticket_payload(c: Controller, tid: str):
    state = c.state()
    t = state.get(tid)
    if t is None:
        return None
    statuses = {x.id: x.status for x in state.tickets.values()}
    return ticket_payload(t, dependents_map(state).get(t.id, ()), statuses)


def dependents_map(state) -> dict:
    """Unfinished tickets that depend on each ticket ("blocks: ...")."""
    out: dict[str, list[str]] = {}
    for t in state.tickets.values():
        if t.status in ("done", "cancelled"):
            continue
        for dep in getattr(t, "deps", []) or []:
            out.setdefault(str(dep), []).append(t.id)
    return out


def board_payload(c: Controller) -> dict:
    state = c.state()
    backlog = [t for t in state.tickets.values() if t.status == "proposed"]
    active = [t for t in state.tickets.values()
              if t.status in ("implementing", "integration_conflict", "merging")]
    review = [t for t in state.tickets.values()
              if t.status in ("review_ready", "approval_ready", "merge_ready")]
    done = [t for t in state.tickets.values() if t.status == "done"]
    dependents = dependents_map(state)
    statuses = {t.id: t.status for t in state.tickets.values()}

    def payload(t):
        return ticket_payload(t, dependents.get(t.id, ()), statuses)

    ordered = lambda ts: [payload(t) for t in eligibility.priority_order(state, ts)]  # noqa: E731
    return {
        "backlog": ordered(backlog),
        "active": ordered(active),
        "review": ordered(review),
        "done": [payload(t) for t in
                 sorted(done, key=lambda t: t.updated_at, reverse=True)],
    }


def move_ticket(c: Controller, tid: str, direction: str) -> dict:
    state = c.state()
    backlog = eligibility.priority_order(
        state, [t for t in state.tickets.values() if t.status == "proposed"])
    ids = [t.id for t in backlog]
    if tid not in ids:
        raise Rejection(f"ticket {tid} is not in the backlog")
    i = ids.index(tid)
    if direction.startswith("to:"):
        # Pointer-drag drop: target is an insertion index in the
        # pre-removal list (before the card at that index, or len(ids)
        # for the end); removing the dragged ticket shifts later
        # insertion points down by one.
        try:
            target = int(direction[3:])
        except ValueError:
            raise Rejection("to:<index> needs an integer index") from None
        ids.pop(i)
        adj = target - 1 if target > i else target
        adj = max(0, min(adj, len(ids)))
        ids.insert(adj, tid)
    elif direction in ("up", "down"):
        j = i - 1 if direction == "up" else i + 1
        if j < 0 or j >= len(ids):
            return board_payload(c)
        ids[i], ids[j] = ids[j], ids[i]
    else:
        raise Rejection("dir must be 'up', 'down', or 'to:<index>'")
    n = len(ids)
    for pos, x in enumerate(ids):
        value = (n - pos) * 10
        t = c.state().get(x)
        if t is not None and int(t.priority) != value:
            c.set_priority(_op("prio"), x, priority=value, actor=MAINT)
    return board_payload(c)


def make_handler(codic_root: Path, dist: Path):
    controller = Controller(Codic(codic_root))
    dist_root = dist.resolve()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: A003 - keep quiet
            pass

        def _json(self, code: int, obj) -> None:
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            try:
                return json.loads(raw or b"{}")
            except ValueError:
                raise Rejection("invalid JSON body")

        def _serve_static(self, rel: str) -> None:
            target = (dist_root / rel).resolve()
            if dist_root not in target.parents and target != dist_root:
                self._json(403, {"error": "forbidden"})
                return
            if target.is_dir():
                target = target / "index.html"
            if not target.is_file():
                self._json(404, {"error": "not found"})
                return
            data = target.read_bytes()
            self.send_response(200)
            self.send_header(
                "Content-Type",
                mimetypes.guess_type(target.name)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802 - http.server API
            try:
                if self.path == "/api/board":
                    self._json(200, board_payload(controller))
                elif self.path.startswith("/api/tickets/"):
                    tid = self.path.split("/", 3)[3]
                    payload = full_ticket_payload(controller, tid)
                    if payload is None:
                        self._json(404, {"error": f"no ticket {tid}"})
                    else:
                        self._json(200, payload)
                elif self.path.startswith("/api/"):
                    self._json(404, {"error": "unknown endpoint"})
                else:
                    self._serve_static(self.path.lstrip("/") or "index.html")
            except JournalError as e:
                self._json(500, {"error": str(e)})
            except Exception as e:  # noqa: BLE001 - surface as JSON
                self._json(500, {"error": str(e)})

        def do_POST(self):  # noqa: N802 - http.server API
            try:
                body = self._body()
                parts = [p for p in self.path.split("/") if p]
                if parts == ["api", "tickets"]:
                    tid = str(body.get("id") or "").strip()
                    title = str(body.get("title") or "").strip()
                    question = str(body.get("question") or "")
                    acceptance = str(body.get("acceptance") or "")
                    if not tid or not title or not question.strip() \
                            or not acceptance.strip():
                        raise Rejection(
                            "id, title, question, and acceptance are required")
                    files = body.get("files") or []
                    deps = body.get("deps") or []
                    if not isinstance(files, (list, tuple)) or \
                            any(not isinstance(x, str) for x in files):
                        raise Rejection("files must be a list of strings")
                    if not isinstance(deps, (list, tuple)) or \
                            any(not isinstance(x, str) for x in deps):
                        raise Rejection("deps must be a list of strings")
                    labels = (labels_from_body(body["labels"])
                              if "labels" in body else None)
                    controller.add_ticket(
                        _op("add"), tid, title=title,
                        role=str(body.get("role") or "implementer"),
                        question=question, acceptance=acceptance,
                        files=[str(x) for x in files],
                        deps=[str(x) for x in deps],
                        objective=str(body.get("objective") or ""),
                        labels=labels, actor=MAINT)
                    self._json(200, full_ticket_payload(controller, tid))
                    return
                if parts == ["api", "board", "move"]:
                    direction = body.get("dir")
                    if direction is None and body.get("to") is not None:
                        # tolerate a numeric "to" field alongside "to:<index>"
                        direction = f"to:{body['to']}"
                    self._json(200, move_ticket(
                        controller, str(body.get("id", "")),
                        str(direction or "")))
                    return
                if len(parts) == 4 and parts[:2] == ["api", "tickets"]:
                    tid, action = parts[2], parts[3]
                    if action == "amend":
                        kw = {}
                        if "question" in body:
                            kw["question"] = str(body["question"])
                        if "acceptance" in body:
                            kw["acceptance"] = str(body["acceptance"])
                        if "files" in body:
                            kw["files"] = [str(x) for x in body["files"]]
                            kw["replace_files"] = True
                        if "labels" in body:
                            kw["labels"] = labels_from_body(body["labels"])
                        controller.amend_ticket(
                            _op("amend"), tid, actor=MAINT, **kw)
                        self._json(200, full_ticket_payload(controller, tid))
                        return
                    if action == "hold":
                        controller.hold(_op("hold"), tid,
                                        reason=str(body.get("reason") or "held from web board"),
                                        actor=MAINT)
                        self._json(200, full_ticket_payload(controller, tid))
                        return
                    if action == "resume":
                        controller.resume(_op("resume"), tid, actor=MAINT)
                        self._json(200, full_ticket_payload(controller, tid))
                        return
                self._json(404, {"error": "unknown endpoint"})
            except Rejection as e:
                self._json(400, {"error": str(e)})
            except JournalError as e:
                self._json(500, {"error": str(e)})
            except Exception as e:  # noqa: BLE001
                self._json(500, {"error": str(e)})

    return Handler


def main() -> int:
    ap = argparse.ArgumentParser(description="Codicil Board web server")
    ap.add_argument("--codic", default=".codic",
                    help="path to the project's .codic directory")
    ap.add_argument("--dist", default=str(ROOT.parent / "target" / "dist"),
                    help="built site directory (see README.md)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    handler = make_handler(Path(a.codic), Path(a.dist))
    srv = ThreadingHTTPServer((a.host, a.port), handler)
    print(f"codicil board on http://{a.host}:{a.port}  (codic={a.codic}, dist={a.dist})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
