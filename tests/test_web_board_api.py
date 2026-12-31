#!/usr/bin/env python3
"""Codicil Board web API (web/server.py): board grouping, backlog
arrangement, ticket editing, and hold/resume over real HTTP against a
disposable project. Static serving is covered with a stub dist dir;
the Blood-built site itself is verified by building it (web/README.md).

Run: python3 -B tests/test_web_board_api.py
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402
import codic_fleet  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
FAILURES: list[str] = []

CAP = """
[pool]
global = 4
[providers.p]
available = true
quota = "available"
[models.free]
family = "f"
provider = "p"
cost = "free"
agent_model = "local/pinned"
[roles.implementer]
models = ["free"]
[roles.reviewer]
models = ["free"]
[roles.approver]
models = ["free"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-web-"))
    try:
        fn(tmp)
        print(f"  ok  {name}")
    except AssertionError as e:
        FAILURES.append(f"{name}: {e}")
        print(f"  FAIL {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILURES.append(f"{name}: unexpected {type(e).__name__}: {e}")
        print(f"  FAIL {name}: unexpected {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def load_server_module():
    spec = importlib.util.spec_from_file_location(
        "codic_web_server", REPO / "web" / "server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def rig(tmp: Path):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    f.repo.mkdir(parents=True, exist_ok=True)
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    codic_fleet.install(c)
    for tid in ("T1", "T2", "T3", "T4"):
        labels = (["backend", " urgent "] if tid == "T1"
                  else ["frontend"] if tid == "T2" else None)
        c.add_ticket(f"add-{tid}", tid, title=f"ticket {tid}",
                     role="implementer", question=f"Q {tid}?", acceptance="true",
                     files=[f"{tid}.py"], deps=[], actor=MAINT, labels=labels)
    # dependency edges for the board payload: T3 depends on T1, and
    # T2 depends on T4 (added once T4 below is done)
    c.amend_ticket("am-T3", "T3", deps=["T1"], actor=MAINT)
    # one done ticket for the Done column
    cl = c.claim("cl-T4", "T4", worker="w-T4", actor=IMPL, session="s-T4")
    ep = cl.result["lease_epoch"]
    c.submit("su-T4", "T4", worker="w-T4", lease_epoch=ep, commit="c1",
             evidence="ev", actor=IMPL)
    c.verdict("vd-T4", "T4", reviewer="r-1", decision="accept", findings=[],
              review_of="c1", actor={"role": "reviewer", "id": "r-1"})
    c.approve("ap-T4", "T4", approver="a-1", decision="accept", findings=[],
              review_of="c1", actor={"role": "approver", "id": "a-1"})
    c.merge_start("ms-T4", "T4", actor=MAINT)
    c.merge_complete("mc-T4", "T4", merge_commit="c1", actor=MAINT)
    c.amend_ticket("am-T2", "T2", deps=["T4"], actor=MAINT)
    dist = tmp / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><body>board</body></html>\n")
    mod = load_server_module()
    handler = mod.make_handler(f.root, dist)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    return f, c, srv, base


def call(base, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read().decode()
            return r.status, (json.loads(raw) if data is not None or path.startswith("/api") else raw)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw


def t_board_grouping(tmp):
    f, c, srv, base = rig(tmp)
    try:
        code, board = call(base, "GET", "/api/board")
        assert code == 200, board
        assert [t["id"] for t in board["backlog"]] == ["T1", "T2", "T3"], board
        assert [t["id"] for t in board["done"]] == ["T4"], board
        assert board["active"] == [] and board["review"] == []
        code, one = call(base, "GET", "/api/tickets/T1")
        assert code == 200 and one["question"] == "Q T1?", one
        assert one["dependents"] == ["T3"], one
        assert one["deps"] == [], one
        assert one["labels"] == ["backend", "urgent"], one
        code, three = call(base, "GET", "/api/tickets/T3")
        assert three["deps"] == [{"id": "T1", "status": "proposed"}], three
        assert three["labels"] == [], three
        code, two = call(base, "GET", "/api/tickets/T2")
        assert two["labels"] == ["frontend"], two
        assert two["deps"] == [{"id": "T4", "status": "done"}], two
        code, err = call(base, "GET", "/api/tickets/NOPE")
        assert code == 404, (code, err)
    finally:
        srv.shutdown()


def t_move_reorders_backlog(tmp):
    f, c, srv, base = rig(tmp)
    try:
        code, board = call(base, "POST", "/api/board/move",
                           {"id": "T3", "dir": "up"})
        assert code == 200, board
        assert [t["id"] for t in board["backlog"]] == ["T1", "T3", "T2"], board
        # persisted in the journal-backed state, not just the response
        st = Controller(f).state()
        assert st.get("T3").priority > st.get("T2").priority
        code, board = call(base, "POST", "/api/board/move",
                           {"id": "T1", "dir": "up"})
        assert [t["id"] for t in board["backlog"]] == ["T1", "T3", "T2"], \
            "moving the head up is a no-op, not an error"
        # pointer-drag form: move to an insertion index (pre-removal list).
        # T2 is used because T3 depends on T1, so priority order keeps
        # T1 ahead of T3 whatever the numbers say.
        code, board = call(base, "POST", "/api/board/move",
                           {"id": "T2", "dir": "to:0"})
        assert code == 200, board
        assert [t["id"] for t in board["backlog"]] == ["T2", "T1", "T3"], board
        code, board = call(base, "POST", "/api/board/move",
                           {"id": "T2", "dir": "to:3"})
        assert [t["id"] for t in board["backlog"]] == ["T1", "T3", "T2"], board
        code, err = call(base, "POST", "/api/board/move",
                         {"id": "T2", "dir": "to:x"})
        assert code == 400, (code, err)
    finally:
        srv.shutdown()


def t_amend_and_hold(tmp):
    f, c, srv, base = rig(tmp)
    try:
        code, one = call(base, "POST", "/api/tickets/T1/amend",
                         {"question": "Q revised?", "acceptance": "new bar"})
        assert code == 200, one
        assert one["question"] == "Q revised?" and one["acceptance"] == "new bar"
        assert Controller(f).state().get("T1").contract["question"] == "Q revised?"
        digest_before = Controller(f).state().get("T1").contract_digest
        code, one = call(base, "POST", "/api/tickets/T1/amend",
                         {"labels": "api, backend, api"})
        assert code == 200 and one["labels"] == ["api", "backend"], one
        relabeled = Controller(f).state().get("T1")
        assert relabeled.contract_digest == digest_before, \
            "labels are metadata and must not change contract identity"
        assert relabeled.projection()["labels"] == ["api", "backend"]
        code, one = call(base, "POST", "/api/tickets/T1/amend",
                         {"labels": []})
        assert code == 200 and one["labels"] == [], one
        assert "labels" not in Controller(f).state().get("T1").contract
        code, err = call(base, "POST", "/api/tickets/T1/amend",
                         {"labels": 123})
        assert code == 400, (code, err)
        code, one = call(base, "POST", "/api/tickets/T2/hold",
                         {"reason": "waiting on advice"})
        assert code == 200 and one["held"] is True, one
        try:
            c.claim("cl-T2", "T2", worker="w-2", actor=IMPL, session="s-2")
            raise AssertionError("held ticket must refuse claim")
        except Rejection:
            pass
        code, one = call(base, "POST", "/api/tickets/T2/resume", {})
        assert code == 200 and one["held"] is False, one
        code, err = call(base, "POST", "/api/tickets/NOPE/amend",
                         {"question": "x"})
        assert code == 400, (code, err)
    finally:
        srv.shutdown()


def t_create_ticket(tmp):
    f, c, srv, base = rig(tmp)
    try:
        code, one = call(base, "POST", "/api/tickets",
                         {"id": "T5", "title": "ticket T5",
                          "question": "Q T5?", "acceptance": "true",
                          "files": ["T5.py"], "labels": "backend, api"})
        assert code == 200, one
        assert one["status"] == "proposed", one
        assert one["labels"] == ["backend", "api"], one
        code, board = call(base, "GET", "/api/board")
        assert "T5" in [t["id"] for t in board["backlog"]], board
        code, err = call(base, "POST", "/api/tickets",
                         {"id": "T5", "title": "dup", "question": "Q?",
                          "acceptance": "true"})
        assert code == 400, (code, err)
        code, err = call(base, "POST", "/api/tickets",
                         {"id": "T6", "question": "Q?", "acceptance": "true"})
        assert code == 400, (code, err)
        code, err = call(base, "POST", "/api/tickets",
                         {"id": "T6", "title": "t", "question": "Q?",
                          "acceptance": "true", "labels": 123})
        assert code == 400, (code, err)
    finally:
        srv.shutdown()


def t_static_index(tmp):
    f, c, srv, base = rig(tmp)
    try:
        import urllib.request as u
        with u.urlopen(base + "/", timeout=10) as r:
            body = r.read().decode()
        assert "board" in body
    finally:
        srv.shutdown()


if __name__ == "__main__":
    for fn in [
        t_board_grouping,
        t_move_reorders_backlog,
        t_amend_and_hold,
        t_create_ticket,
        t_static_index,
    ]:
        check(fn.__name__, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
