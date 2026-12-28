#!/usr/bin/env python3
"""Authenticated handoff + authoritative read-only queries (issue #248).

Live failure (ninox fleet, T52 reviews 2026-12-13): the fleet pre-exec hook
defaults the lease epoch to `${CODIC_EPOCH:-0}` - the supervisor never
passed one - and the watchdog's admission mirror fails OPEN when the
mirror was never updated. The hook cannot tell an authentic current
handoff from a stale or forged one, and "could not check" looked like
"not quarantined".

Primitives under test:
- handoff.py: HMAC-signed handoff env built from journal state; verify
  checks the signature AND re-reads the authoritative state (stale epoch,
  quarantine/drain drift, fenced-since-issue all refused with reasons).
- supervisor env: launch/launch_window deliver the handoff inputs to the
  hook processes (worker pane env is untouched; the key never travels).
- codic handoff verify / codic query admission --admit: exit codes are
  the decision; the query FAILS CLOSED (exit 2 admission-unknown) when
  the journal cannot be read.
- codic serve --socket: read-only unix-socket surface (allowlist,
  SO_PEERCRED attribution, journal byte-identical while serving).

Run: python3 tests/test_supervisor_handoff_248.py
"""
from __future__ import annotations

import hashlib
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic_fleet import handoff as hf  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402
from codic_fleet.supervisor import Supervisor  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
BIN = str(REPO / "bin" / "codic")

FAILURES: list[str] = []

# the hook records exactly what the supervisor delivered to its process
CAP_TMPL = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[models.cheap]
family = "c"
provider = "p"
cost = "free"
agent_model = "local/cheap"
agent = "oc"
[roles.implementer]
models = ["cheap"]
[harness]
idle_grace_secs = 0
device_resource = "gpu0"
[coding_agents.oc]
launch = ["opencode", "run"]
cli_model = false
[integration]
branch = "main"
gates = []
timeout_secs = 30
[resources.gpu0]
exclusive = true
[resources.gpu0.hooks]
pre_exec = ["printf '%s' \\"$CODIC_HANDOFF\\" > {tmp}/handoff.b64; printf '%s' \\"$CODIC_HANDOFF_SIG\\" > {tmp}/handoff.sig; printf '%s' \\"$CODIC_EPOCH\\" > {tmp}/epoch; printf '%s' \\"$CODIC_TICKET\\" > {tmp}/ticket; printf '%s' \\"$CODIC_ISSUER\\" > {tmp}/issuer; touch {tmp}/pre_exec.done"]
restore = ["touch {tmp}/restore.done"]
health = ["touch {tmp}/health.done"]
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-248-"))
    try:
        fn(tmp)
        print(f"  ok  {name}")
    except AssertionError as e:
        FAILURES.append(f"{name}: {e}")
        print(f"  FAIL {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILURES.append(f"{name}: unexpected {type(e).__name__}: {e}")
        print(f"  ERR  {name}: unexpected {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


class Agents:
    def __init__(self):
        self.statuses: dict[str, str] = {}
        self.started: list[str] = []

    def start(self, name, kind, cwd, args=None, label=""):
        self.started.append(name)
        self.statuses[name] = "working"
        return "%1"

    def status(self, name):
        return self.statuses.get(name, "idle")

    def live(self, name):
        return self.statuses.get(name) not in (None, "gone")

    def prompt(self, name, text):
        pass

    def press_enter(self, name):
        pass

    def stop(self, name):
        self.statuses["gone"] = "gone"
        self.statuses[name] = "gone"

    def list(self):
        return {}


class HerdrBackend:
    name = "herdr"

    def __init__(self, agents):
        self.agents = agents

    def available(self):
        return True

    def list_sessions(self):
        return [n for n, s in self.agents.statuses.items() if s != "gone"]

    def live(self, name):
        return self.agents.live(name)

    def terminate(self, name):
        self.agents.stop(name)


def make_f(tmp: Path) -> Codic:
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP_TMPL.format(tmp=str(tmp)))
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "a.py").write_text("base\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit",
        "-qm", "base")
    return f


def rig(tmp: Path):
    f = make_f(tmp)
    c = Controller(f)
    ag = Agents()
    r = Runner(c, HerdrBackend(ag), cwd=str(f.repo), bin_path=BIN)
    return f, c, r, ag


def cli(f: Codic, *args, expect=None):
    p = subprocess.run([sys.executable, BIN, "--codic", str(f.root), *args],
                       capture_output=True, text=True, cwd=str(f.repo or f.root))
    if expect is not None:
        assert p.returncode == expect, \
            f"codic {' '.join(args)}: rc={p.returncode} want {expect}: " \
            f"{p.stdout}{p.stderr}"
    return p


def settle(r, *, until, ticks=80):
    for _ in range(ticks):
        time.sleep(0.03)
        r.tick()
        if until():
            return True
    return False


def read(tmp: Path, name) -> str:
    return (tmp / name).read_text()


# -- 1: genuine handoff at the current epoch, delivered by the runner ----------

def t_runner_delivers_signed_handoff(tmp):
    f, c, r, ag = rig(tmp)
    c.add_ticket("add-A", "A", title="tA", role="implementer",
                 question="Q?", acceptance="ok", files=["A.py"], deps=[],
                 actor=MAINT, resources=["gpu0"])
    assert settle(r, until=lambda: (tmp / "handoff.b64").exists()), \
        "pre-exec hook never ran with a handoff env"
    blob, sig = read(tmp, "handoff.b64"), read(tmp, "handoff.sig")
    t = c.state().get("A")
    assert read(tmp, "ticket") == "A", read(tmp, "ticket")
    assert read(tmp, "epoch") == str(t.lease_epoch), \
        f"hook epoch {read(tmp, 'epoch')} != live lease_epoch {t.lease_epoch}"
    assert read(tmp, "issuer") == "supervisor:runner"
    # the env blob is not the only input: verify accepts it end to end
    p = cli(f, "handoff", "verify", blob, "--sig", sig, expect=0)
    rep = json.loads(p.stdout)
    assert rep["ok"] and rep["reason"] == "ok", rep
    assert rep["handoff"]["ticket"] == "A"
    assert rep["admission"]["phase"] in ("acquiring", "ready", "draining")


# -- 2: stale handoff refused once the epoch turns over ------------------------

def t_stale_epoch_refused(tmp):
    f, c, r, ag = rig(tmp)
    c.add_ticket("add-A", "A", title="tA", role="implementer",
                 question="Q?", acceptance="ok", files=["A.py"], deps=[],
                 actor=MAINT, resources=["gpu0"])
    assert settle(r, until=lambda: (tmp / "handoff.b64").exists())
    blob, sig = read(tmp, "handoff.b64"), read(tmp, "handoff.sig")
    old_epoch = int(read(tmp, "epoch"))
    # the lease dies; the runner mints a new one (pre-exec may re-run and
    # overwrite the markers, so the captured blob is the old snapshot)
    c.requeue("rq-A", "A", reason="worker went away", actor=MAINT)
    assert settle(r, ticks=200, until=lambda: (
        c.state().get("A").lease_epoch > old_epoch
        and c.state().get("A").status == "implementing")), \
        "runner never re-claimed the lane"
    p = cli(f, "handoff", "verify", blob, "--sig", sig, expect=1)
    rep = json.loads(p.stdout)
    assert rep["reason"] == "stale-epoch", rep
    # a handoff built at the CURRENT epoch passes again (replay-safe)
    key = hf.ensure_key(f)
    env2 = hf.env_for(key, c.state(), ticket="A", resource="gpu0")
    p = cli(f, "handoff", "verify", env2["CODIC_HANDOFF"],
            "--sig", env2["CODIC_HANDOFF_SIG"], expect=0)
    assert json.loads(p.stdout)["reason"] == "ok"


# -- 3: forged payloads refused, with the reason recorded ----------------------

def t_forgery_refused(tmp):
    f, c, r, ag = rig(tmp)
    key = hf.ensure_key(f)
    c.add_ticket("add-A", "A", title="tA", role="implementer",
                 question="Q?", acceptance="ok", files=["A.py"], deps=[],
                 actor=MAINT, resources=["gpu0"])
    c.claim("cl-A", "A", worker="w-a", actor=IMPL, session="impl-a-a1")
    state = c.state()
    env = hf.env_for(key, state, ticket="A", resource="gpu0")
    payload = json.loads(__import__("base64").b64decode(env["CODIC_HANDOFF"]))
    # (i) flip the epoch inside the payload, keep the old signature
    forged = dict(payload, epoch=payload["epoch"] + 99)
    blob = __import__("base64").b64encode(json.dumps(
        forged, sort_keys=True, separators=(",", ":")).encode()).decode()
    p = cli(f, "handoff", "verify", blob,
            "--sig", env["CODIC_HANDOFF_SIG"], expect=1)
    assert json.loads(p.stdout)["reason"] == "signature", p.stdout
    # (ii) correctly SIGNED but a future epoch: refused, not trusted
    future = dict(payload, epoch=payload["epoch"] + 1)
    p = cli(f, "handoff", "verify",
            __import__("base64").b64encode(json.dumps(
                future, sort_keys=True, separators=(",", ":")).encode()).decode(),
            "--sig", hf.sign(key, future), expect=1)
    assert json.loads(p.stdout)["reason"] == "future-epoch", p.stdout
    # (iii) correctly signed, ticket that does not exist
    ghost = dict(payload, ticket="T-GHOST")
    p = cli(f, "handoff", "verify",
            __import__("base64").b64encode(json.dumps(
                ghost, sort_keys=True, separators=(",", ":")).encode()).decode(),
            "--sig", hf.sign(key, ghost), expect=1)
    assert json.loads(p.stdout)["reason"] == "unknown-ticket", p.stdout
    # (iv) garbage is malformed, never a crash
    p = cli(f, "handoff", "verify", "!!!not-base64!!!", "--sig", "x", expect=1)
    assert json.loads(p.stdout)["reason"] == "malformed", p.stdout


# -- 4: quarantine and drain drift between issue and verify --------------------

def t_quarantine_drain_drift(tmp):
    import copy
    f, c, r, ag = rig(tmp)
    key = hf.ensure_key(f)
    c.add_ticket("add-A", "A", title="tA", role="implementer",
                 question="Q?", acceptance="ok", files=["A.py"], deps=[],
                 actor=MAINT, resources=["gpu0"])
    c.claim("cl-A", "A", worker="w-a", actor=IMPL, session="impl-a-a1")
    base = c.state()
    env = hf.env_for(key, base, ticket="A", resource="gpu0")

    def drifted(**mut):
        st = copy.copy(base)
        st.resource_ledger = {k: dict(v)
                              for k, v in base.resource_ledger.items()}
        st.tickets = {k: copy.copy(v) for k, v in base.tickets.items()}
        if "ticket_quarantined" in mut:
            st.tickets["A"].quarantined = mut["ticket_quarantined"]
        if "phase" in mut:
            st.resource_ledger["gpu0"]["phase"] = mut["phase"]
        if "drained" in mut:
            st.resource_ledger["gpu0"]["drained"] = mut["drained"]
        return st

    # the ticket gets quarantined AFTER issue: the stale snapshot must not
    # authorize anything
    ok, reason, _ = hf.verify(f, env["CODIC_HANDOFF"],
                              env["CODIC_HANDOFF_SIG"],
                              state=drifted(ticket_quarantined=True))
    assert not ok and reason == "quarantine-drift", reason
    # fenced / drained since issue: same answer from the resource side
    ok2, reason2, _ = hf.verify(f, env["CODIC_HANDOFF"],
                                env["CODIC_HANDOFF_SIG"],
                                state=drifted(phase="quarantined"))
    assert not ok2 and reason2 == "fenced-since-issue", reason2
    ok3, reason3, _ = hf.verify(f, env["CODIC_HANDOFF"],
                                env["CODIC_HANDOFF_SIG"],
                                state=drifted(phase="draining"))
    assert not ok3 and reason3 == "fenced-since-issue", reason3
    ok4, reason4, _ = hf.verify(f, env["CODIC_HANDOFF"],
                                env["CODIC_HANDOFF_SIG"],
                                state=drifted(drained=True))
    assert not ok4 and reason4 == "drain-drift", reason4
    # a handoff built AT the quarantined state is honest and verifies -
    # integrity and admission are separate questions, and the admission
    # query says no on the same state
    st = drifted(ticket_quarantined=True, phase="quarantined")
    env2 = hf.env_for(key, st, ticket="A", resource="gpu0")
    ok5, reason5, _ = hf.verify(f, env2["CODIC_HANDOFF"],
                                env2["CODIC_HANDOFF_SIG"], state=st)
    assert ok5 and reason5 == "ok", reason5
    adm = hf.admission(st, "gpu0")
    assert adm["quarantined"] and not adm["admit"], adm
    # real journal path too: a maintainer quarantine reaches verify
    c.quarantine("q-A", "A", reason="host evidence", actor=MAINT)
    ok6, reason6, _ = hf.verify(f, env["CODIC_HANDOFF"],
                                env["CODIC_HANDOFF_SIG"])
    assert not ok6 and reason6 == "quarantine-drift", reason6


# -- 5: admission query fails closed -------------------------------------------

def t_admission_fails_closed(tmp):
    f = make_f(tmp)
    p = cli(f, "query", "admission", "gpu0", "--admit", expect=0)
    out = json.loads(p.stdout)
    assert out["admit"] and out["phase"] == "free", out
    c = Controller(f)
    c.resource_drain("rd-gpu0", "gpu0", actor=MAINT)
    p = cli(f, "query", "admission", "gpu0", "--admit", expect=1)
    out = json.loads(p.stdout)
    assert not out["admit"] and out["drained"], out
    c.resource_resume("rr-gpu0", "gpu0", actor=MAINT)
    c.resource_quarantine("rq-gpu0", "gpu0", reason="unsafe state",
                          actor=MAINT)
    p = cli(f, "query", "admission", "gpu0", "--admit", expect=1)
    out = json.loads(p.stdout)
    assert not out["admit"] and out["quarantined"], out
    # unknown resource: unknown, NOT admit (fail closed)
    p = cli(f, "query", "admission", "gpu9", "--admit", expect=2)
    assert "admission-unknown" in json.loads(p.stdout)["reason"]
    # journal unreadable (state dir gone): unknown, exit 2 - a watchdog
    # must NOT restore service on state it cannot read
    shutil.rmtree(f.events_dir)
    p = cli(f, "query", "admission", "gpu0", "--admit", expect=2)
    assert "admission-unknown" in json.loads(p.stdout)["reason"]


# -- 6: serve socket - read-only, attributed, journal untouched ----------------

def _serve_request(path: Path, req: dict) -> dict:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10)
    s.connect(str(path))
    with s.makefile("rwb") as rf:
        rf.write((json.dumps(req) + "\n").encode())
        rf.flush()
        line = rf.readline()
    s.close()
    return json.loads(line)


def t_serve_read_only(tmp):
    f, c, r, ag = rig(tmp)
    c.add_ticket("add-A", "A", title="tA", role="implementer",
                 question="Q?", acceptance="ok", files=["A.py"], deps=[],
                 actor=MAINT, resources=["gpu0"])
    c.claim("cl-A", "A", worker="w-a", actor=IMPL, session="impl-a-a1")
    jdir = f.events_dir
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
              for p in sorted(jdir.iterdir())}
    sock = tmp / "q.sock"
    p = subprocess.Popen([sys.executable, BIN, "--codic", str(f.root),
                          "serve", "--socket", str(sock)],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, cwd=str(f.repo))
    try:
        ready = p.stdout.readline()
        assert '"read_only": true' in ready, ready
        assert sock.exists(), "socket never bound"
        assert (sock.stat().st_mode & 0o777) == 0o600, "default socket mode"
        rep = _serve_request(sock, {"cmd": "ping"})
        assert rep["ok"] and rep["peer_uid"] == __import__("os").getuid(), rep
        rep = _serve_request(sock, {"cmd": "ticket", "id": "A"})
        assert rep["ok"] and rep["ticket"]["status"] == "implementing", rep
        rep = _serve_request(sock, {"cmd": "admission", "resource": "gpu0"})
        assert rep["ok"] and "phase" in rep["admission"], rep
        # mutating commands are unreachable: allowlist, not parameter checks
        for bad in ({"cmd": "claim", "id": "A"}, {"cmd": "drain"}, {}):
            rep = _serve_request(sock, bad)
            assert not rep["ok"] and "read-only" in rep["error"], rep
        # M2: a peer that connects and sends nothing must not starve the
        # surface - the loop times it out and keeps answering
        stall = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stall.settimeout(5)
        stall.connect(str(sock))
        t0 = time.time()
        rep = _serve_request(sock, {"cmd": "ping"})
        assert rep["ok"] and rep["pong"], rep
        assert time.time() - t0 < 9.0, \
            f"silent peer delayed the surface {time.time() - t0:.1f}s"
        stall.close()
        assert {q.name: hashlib.sha256(q.read_bytes()).hexdigest()
                for q in sorted(jdir.iterdir())} == before, \
            "journal changed while a query server was running"
    finally:
        p.terminate()
        p.wait(timeout=10)
    assert not sock.exists(), "stale socket left behind"
    # B1: a wrong or empty --codic root must NEVER answer admit. The socket
    # dispatch shares the CLI's fail-closed guards; a missing journal is an
    # error, not an all-free ledger.
    from codic_fleet.cli import serve_respond
    bogus = Codic(tmp / "nowhere" / ".codic")
    rep = serve_respond(bogus, {"cmd": "admission", "resource": "gpu0"}, None)
    assert not rep["ok"] and ("admission-unknown" in rep["error"]
                              or "no journal" in rep["error"]), rep
    rep = serve_respond(bogus, {"cmd": "resources"}, None)
    assert not rep["ok"] and "no journal" in rep["error"], rep
    rep = serve_respond(bogus, {"cmd": "ticket", "id": "A"}, None)
    assert not rep["ok"] and "no journal" in rep["error"], rep
    # ping still answers (liveness probe, reads no state)
    assert serve_respond(bogus, {"cmd": "ping"}, None)["ok"]


# -- 7: supervisor env reaches ordinary AND window hook processes ---------------

def t_acceptance_window_gets_handoff(tmp):
    # the acceptance-run window is the fleet's main device consumer: its
    # pre-exec hooks (and workload) must run with the signed handoff for
    # the acceptance ticket, at the ticket's current epoch - the same
    # ${CODIC_EPOCH:-0} failure the issue opens with hits THIS path first.
    f, c, r, ag = rig(tmp)
    c.add_ticket("add-A", "A", title="tA", role="implementer",
                 question="Q?", acceptance="ok", files=["A.py"], deps=[],
                 actor=MAINT, resources=["gpu0"])
    c.claim("cl-A", "A", worker="w-a", actor=IMPL, session="acc-A")
    epoch = c.state().get("A").lease_epoch
    intent = {"kind": "acceptance-run", "ticket": "A", "session": "acc-A",
              "env": {"script": "/bin/true", "plan": "p", "timeout": 30}}
    assert r._launch_acceptance_window(c.state().get("A"), intent, "acc-A"), \
        "window not launched"
    for _ in range(200):
        if (tmp / "pre_exec.done").exists():
            break
        time.sleep(0.05)
    assert (tmp / "handoff.b64").exists(), \
        "acceptance window hooks ran with no handoff env"
    assert read(tmp, "ticket") == "A" and read(tmp, "epoch") == str(epoch), \
        (read(tmp, "ticket"), read(tmp, "epoch"), epoch)
    p = cli(f, "handoff", "verify", read(tmp, "handoff.b64"),
            "--sig", read(tmp, "handoff.sig"), expect=0)
    rep = json.loads(p.stdout)
    assert rep["ok"] and rep["handoff"]["resource"] == "gpu0", rep


def t_supervisor_env_reaches_hooks(tmp):
    sup = Supervisor(tmp / "sup")
    sup.launch("s1", ["printf '%s|%s' \"$CODIC_TICKET\" \"$CODIC_EPOCH\" "
                      f"> {tmp}/plain.txt"],
               timeout=30, env={"CODIC_TICKET": "T7", "CODIC_EPOCH": "42"})
    for _ in range(200):
        if (tmp / "plain.txt").exists():
            break
        time.sleep(0.05)
    assert (tmp / "plain.txt").exists() and \
        read(tmp, "plain.txt") == "T7|42", "ordinary hooks missed the env"
    res = sup.results / "s1.json"
    assert json.loads(res.read_text())["ok"], res.read_text()
    sup.launch_window("w1", pre=["printf '%s' \"$CODIC_EPOCH\" "
                                 f"> {tmp}/wpre.txt"],
                      workload="", restore=[], health=[],
                      env={"CODIC_EPOCH": "7"}, timeout=30)
    for _ in range(200):
        if (tmp / "wpre.txt").exists():
            break
        time.sleep(0.05)
    assert read(tmp, "wpre.txt") == "7", "window hooks missed the env"
    wres = json.loads((sup.results / "w1.json").read_text())
    assert wres["ok"] and wres["restored"], wres


# -- 8: the key lives with the state, controller-identity only ------------------

def t_key_is_state_local_0600(tmp):
    f = make_f(tmp)
    assert not f.handoff_key_path.exists(), \
        "key must not exist before the first handoff"
    key = hf.ensure_key(f)
    assert len(key) == 32
    assert (f.handoff_key_path.stat().st_mode & 0o777) == 0o600, \
        "handoff key readable beyond the controller uid"
    assert hf.ensure_key(f) == key, "key must survive restarts"
    # the hook env carries signed INPUTS, never the key itself
    env = hf.env_for(key, Controller(f).state(), ticket="T", resource="gpu0")
    assert not any(key.hex() in v for v in env.values())


def main():
    tests = [
        ("#248 runner hands device pre-exec a signed current-epoch handoff",
         t_runner_delivers_signed_handoff),
        ("#248 stale-epoch handoff refused after re-claim; fresh passes",
         t_stale_epoch_refused),
        ("#248 forged, future-epoch, ghost-ticket, garbage all refused",
         t_forgery_refused),
        ("#248 quarantine and drain drift refused with recorded reasons",
         t_quarantine_drain_drift),
        ("#248 admission query admits/denies/unknown and fails CLOSED",
         t_admission_fails_closed),
        ("#248 serve socket is read-only, attributed, journal-untouched",
         t_serve_read_only),
        ("#248 acceptance window runs hooks with a signed handoff",
         t_acceptance_window_gets_handoff),
        ("#248 supervisor env reaches ordinary and window hook processes",
         t_supervisor_env_reaches_hooks),
        ("#248 handoff key is state-local, 0600, stable, never exported",
         t_key_is_state_local_0600),
    ]
    print("[supervisor-handoff-248]")
    for name, fn in tests:
        check(name, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
