"""Budget spend caps: admission reserves, actual-cost tracking, exhaustion.

Acceptance (issue #134): a metered claim with no matching cap is refused;
an estimate above the remaining budget is refused; a running assignment
that reaches the cap is stopped and recorded; completion records actual
cost and releases the reservation; a ticket the cap does not name stays
refused; non-metered claims are unaffected.

Run: python3 tests/test_budget_caps.py
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "lib"))

from codic_fleet.backend import MockBackend  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic.policy import Policy, PolicyError  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402
from codic_fleet import spend as fleet_spend  # noqa: E402
from codic_fleet import worktree  # noqa: E402
from codic_fleet import install as fleet_install  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
CONT = {"role": "controller", "id": "test"}

FAILURES: list[str] = []

CAP = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
spend_authorized = true
[models.free]
family = "f"
provider = "p"
cost = "free"
[models.oc]
family = "o"
provider = "p"
cost = "metered"
est_usd = 2.0
agent = "opencode"
[models.omp]
family = "m"
provider = "p"
cost = "metered"
est_usd = 2.0
agent = "omp"
[roles.implementer]
models = ["free"]
[roles.deep]
models = ["oc", "omp"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-budget-"))
    old_xdg = __import__("os").environ.get("XDG_DATA_HOME")
    __import__("os").environ["XDG_DATA_HOME"] = str(tmp / "xdg")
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
        if old_xdg is None:
            __import__("os").environ.pop("XDG_DATA_HOME", None)
        else:
            __import__("os").environ["XDG_DATA_HOME"] = old_xdg
        shutil.rmtree(tmp, ignore_errors=True)


def ctl(tmp, *, policy, cap=CAP):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(cap)
    f.policy_path.write_text(policy)
    c = Controller(f)
    fleet_install(c)   # monetary + execution admission live in Fleet
    return f, c


def add(c, tid, *, role="deep", profile=None):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role=role, question="Q?",
                 acceptance="true", files=[f"src/{tid}.py"], deps=[],
                 actor=MAINT, profile=profile)


def locks(c, tid):
    return c.state().get(tid).cap_locks


def policy_text(body):
    return "[authority]\nspend_classes = [\"metered\"]\n[budget]\nmetered = \"allow\"\n" + body


def fake_opencode_db(xdg_dir: Path, rows: dict[str, tuple[float, int]]):
    """rows: directory -> (usd, tokens). Schema mirrors opencode.db."""
    d = xdg_dir / "opencode"
    d.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(d / "opencode.db")
    con.execute("""CREATE TABLE IF NOT EXISTS session (
        id text PRIMARY KEY, directory text NOT NULL, cost real DEFAULT 0,
        tokens_input integer DEFAULT 0, tokens_output integer DEFAULT 0,
        tokens_reasoning integer DEFAULT 0, tokens_cache_read integer DEFAULT 0,
        tokens_cache_write integer DEFAULT 0)""")
    for i, (directory, (usd, tokens)) in enumerate(rows.items()):
        con.execute("INSERT INTO session (id, directory, cost, tokens_input)"
                    " VALUES (?, ?, ?, ?)",
                    (f"ses_{i}", directory, usd, tokens))
    con.commit()
    con.close()


def reject(fn, needle):
    try:
        fn()
        raise AssertionError(f"expected Rejection containing {needle!r}")
    except Rejection as e:
        assert needle in str(e), f"expected {needle!r} in {e!r}"


# -- admission -------------------------------------------------------------

def t_require_cap_refuses_without_cap(tmp):
    f, c = ctl(tmp, policy=policy_text("require_cap = true\n"))
    add(c, "1")
    reject(lambda: c.claim("c-1", "1", worker="w-1", actor=IMPL),
           "needs an open spend cap")


def t_ticket_scoped_cap_refuses_other_ticket(tmp):
    f, c = ctl(tmp, policy=policy_text("""require_cap = true
[budget.caps.only1]
ticket = "1"
models = ["oc"]
limit_usd = 5.0
allow_unknown = true
"""))
    add(c, "1")
    add(c, "2")
    c.claim("c-1", "1", worker="w-1", actor=IMPL)   # named: allowed
    reject(lambda: c.claim("c-2", "2", worker="w-2", actor=IMPL),
           "needs an open spend cap")
    # cap matching never authorizes: same model, other ticket, still refused


def t_free_claims_unaffected(tmp):
    f, c = ctl(tmp, policy=policy_text("require_cap = true\n"))
    add(c, "1", role="implementer")
    c.claim("c-1", "1", worker="w-1", actor=IMPL)   # metered default-deny, free fine


def t_estimate_above_remaining_refuses(tmp):
    # day window 3 USD, estimate 2: the second same-day claim cannot fit
    f, c = ctl(tmp, policy=policy_text("""[budget.caps.daycap]
window = "day"
models = ["oc"]
limit_usd = 3.0
allow_unknown = true
"""))
    add(c, "1")
    add(c, "2")
    c.claim("c-1", "1", worker="w-1", actor=IMPL)
    reject(lambda: c.claim("c-2", "2", worker="w-2", actor=IMPL),
           "exceeds the remaining")


def t_exhausted_cap_refuses(tmp):
    f, c = ctl(tmp, policy=policy_text("""[budget.caps.tcap]
ticket = "1"
window = "ticket"
models = ["oc"]
limit_usd = 5.0
allow_unknown = true
"""))
    add(c, "1")
    c.claim("c-1", "1", worker="w-1", actor=IMPL)
    key = locks(c, "1")["tcap"]["key"]
    c.budget_spend("sp1", key, usd=5.0, actor=MAINT)
    assert c.state().budgets[key]["exhausted"], "spend must mark the window exhausted"
    c.attempt_fail("af-1", "1", worker="w-1",
                   lease_epoch=c.state().get("1").lease_epoch,
                   reason="stalled", actor=CONT)
    reject(lambda: c.claim("c-2", "1", worker="w-1", actor=IMPL),
           "exhausted")


def t_unknown_cost_fails_closed(tmp):
    pol = """[authority]
spend_classes = ["metered"]
[budget]
metered = "allow"
[budget.caps.nok]
models = ["oc"]
limit_usd = 5.0
"""
    f, c = ctl(tmp, policy=pol)
    add(c, "1")
    # kind "opencode" has a cost reader, but the database is not there yet
    reject(lambda: c.claim("c-1", "1", worker="w-1", actor=IMPL),
           "requires readable cost")
    # an opencode db appears -> the cost is readable -> admitted
    fake_opencode_db(tmp / "xdg", {})
    c2 = Controller(f)
    fleet_install(c2)
    c2.claim("c-2", "1", worker="w-1", actor=IMPL)


# -- reservation lifecycle ---------------------------------------------------

def t_reservation_released_on_completion(tmp):
    f, c = ctl(tmp, policy=policy_text("""[budget.caps.acap]
models = ["oc"]
limit_usd = 5.0
allow_unknown = true
"""))
    add(c, "1")
    c.claim("c-1", "1", worker="w-1", actor=IMPL)
    key = locks(c, "1")["acap"]["key"]
    e = c.state().budgets[key]
    assert e["reserved_usd"] == 2.0, e          # est_usd reserved
    c.submit("su-1", "1", worker="w-1", lease_epoch=c.state().get("1").lease_epoch,
             commit="c1", evidence="e1", actor=IMPL)
    e = c.state().budgets[key]
    assert e["reserved_usd"] == 0.0 and e["closed"], \
        f"assignment instance must close with the claim: {e}"


def t_spend_op_idempotent(tmp):
    f, c = ctl(tmp, policy=policy_text("""[budget.caps.acap]
models = ["oc"]
limit_usd = 5.0
allow_unknown = true
"""))
    add(c, "1")
    c.claim("c-1", "1", worker="w-1", actor=IMPL)
    key = locks(c, "1")["acap"]["key"]
    c.budget_spend("sp-x", key, usd=1.5, tokens=100, actor=MAINT)
    again = c.budget_spend("sp-x", key, usd=1.5, tokens=100, actor=MAINT)
    assert again.deduped, "same op id must dedupe"
    assert c.state().budgets[key]["spent_usd"] == 1.5, c.state().budgets[key]


def t_profile_scoped_matching(tmp):
    pol = Policy(spend_classes=["metered"], metered="allow", caps={
        "glm": {"ticket": "", "profile": "glm", "models": ["oc"],
                "limit_usd": 5.0, "limit_tokens": 0, "window": "assignment",
                "on_exhaustion": "stop", "allow_unknown": False},
    })
    assert "glm" in pol.caps_for(ticket="7", profile="glm", model="oc")
    assert pol.caps_for(ticket="7", profile="standard", model="oc") == {}
    assert pol.caps_for(ticket="7", profile="glm", model="other") == {}
    scoped = Policy(spend_classes=["metered"], metered="allow", caps={
        "only1": {"ticket": "1", "profile": "", "models": ["oc"],
                  "limit_usd": 5.0, "limit_tokens": 0, "window": "assignment",
                  "on_exhaustion": "stop", "allow_unknown": False},
    })
    assert "only1" in scoped.caps_for(ticket="1", profile="glm", model="oc")
    assert scoped.caps_for(ticket="2", profile="glm", model="oc") == {}


# -- enforcement -------------------------------------------------------------

def t_runner_records_cost_and_fences_on_cap(tmp):
    # a real opencode.db row (fake db, real schema) attributes the session
    # cost to the attempt's clone directory; crossing the cap stops and fences
    f, c = ctl(tmp, policy=policy_text("""[budget.caps.run1]
ticket = "1"
models = ["oc"]
limit_usd = 5.0
on_exhaustion = "stop"
"""))
    add(c, "1")
    clone = worktree.path_for(f.repo, "1", 1)      # claim sets lease_epoch 1
    fake_opencode_db(tmp / "xdg", {str(clone): (1.2, 900)})
    c.claim("c-1", "1", worker="w-1", actor=IMPL, session="impl-1-a1")
    key = locks(c, "1")["run1"]["key"]
    r = Runner(c, MockBackend(f.sessions_dir), cwd=str(f.repo), bin_path="")
    acts = r._budgets()
    assert acts == ["spend:run1"], acts
    e = c.state().budgets[key]
    assert e["spent_usd"] == 1.2 and e["spent_tokens"] == 900, e
    assert r._budgets() == [], "same observation must not double-count"
    # the session bills past the limit: the next pass fences the attempt
    db = tmp / "xdg" / "opencode" / "opencode.db"
    con = sqlite3.connect(db)
    con.execute("UPDATE session SET cost = 6.0 WHERE directory = ?", (str(clone),))
    con.commit()
    con.close()
    acts = r._budgets()
    assert "spend:run1" in acts and "cap-stop:run1" in acts, acts
    t = c.state().get("1")
    assert t.status == "proposed" and t.repairs == 1, t.projection()
    assert t.leased_to is None, t.projection()
    assert c.state().budgets[key]["exhausted"]


def t_quarantine_on_exhaustion(tmp):
    f, c = ctl(tmp, policy=policy_text("""[budget.caps.qcap]
ticket = "1"
models = ["oc"]
limit_usd = 2.0
on_exhaustion = "quarantine"
allow_unknown = true
"""))
    add(c, "1")
    c.claim("c-1", "1", worker="w-1", actor=IMPL)
    key = locks(c, "1")["qcap"]["key"]
    r = Runner(c, MockBackend(f.sessions_dir), cwd=str(f.repo), bin_path="")
    c.budget_spend("sp-q", key, usd=2.0, actor=MAINT)
    acts = r._budgets()
    assert "cap-quarantine:qcap" in acts, acts
    t = c.state().get("1")
    assert t.quarantined and t.held, t.projection()
    assert t.status == "proposed", t.status


def t_refuse_does_not_stop(tmp):
    f, c = ctl(tmp, policy=policy_text("""[budget.caps.rcap]
ticket = "1"
models = ["oc"]
limit_usd = 2.0
on_exhaustion = "refuse"
allow_unknown = true
"""))
    add(c, "1")
    c.claim("c-1", "1", worker="w-1", actor=IMPL)
    key = locks(c, "1")["rcap"]["key"]
    r = Runner(c, MockBackend(f.sessions_dir), cwd=str(f.repo), bin_path="")
    c.budget_spend("sp-r", key, usd=2.0, actor=MAINT)
    assert r._budgets() == [], "refuse never stops the running agent"
    assert c.state().get("1").status == "implementing"


# -- validation and projections ----------------------------------------------

def t_policy_validation_fails_closed(tmp):
    d = tmp / "p.toml"

    def load(body):
        d.write_text(policy_text(body))
        return Policy.load(d)

    for bad, needle in [
        ("[budget.caps.a]\nwindow = \"week\"\nlimit_usd = 1", "window"),
        ("[budget.caps.a]\non_exhaustion = \"melt\"\nlimit_usd = 1", "on_exhaustion"),
        ("[budget.caps.a]\n", "limit_usd"),
        ("[budget.caps.a]\nlimit_usd = 0", "limit_usd"),
        ("[budget.caps.a]\nlimit_usd = -2", "limit_usd"),
        ("currency = \"EUR\"\n[budget.caps.a]\nlimit_usd = 1", "currency"),
    ]:
        try:
            load(bad)
            raise AssertionError(f"expected PolicyError for {bad!r}")
        except PolicyError as e:
            assert needle in str(e), (needle, str(e))
    ok = load("[budget.caps.a]\nlimit_tokens = 100\n")
    assert ok.caps["a"]["limit_tokens"] == 100 and ok.caps["a"]["limit_usd"] == 0.0


def t_board_shows_cap_instances(tmp):
    f, c = ctl(tmp, policy=policy_text("""[budget.caps.bcap]
models = ["oc"]
limit_usd = 5.0
allow_unknown = true
"""))
    add(c, "1")
    c.claim("c-1", "1", worker="w-1", actor=IMPL)
    key = locks(c, "1")["bcap"]["key"]
    c.budget_spend("sp-b", key, usd=0.5, actor=MAINT)
    from codic import projections
    projections.render(f, c.state(), c.capacity)
    board = f.board_path.read_text()
    assert "## spend caps" in board and "bcap|" in board, board
    assert "0.5 / 5.0 USD" in board, board


if __name__ == "__main__":
    for name, fn in [
        ("require_cap refuses without cap", t_require_cap_refuses_without_cap),
        ("ticket-scoped cap refuses other ticket", t_ticket_scoped_cap_refuses_other_ticket),
        ("free claims unaffected", t_free_claims_unaffected),
        ("estimate above remaining refuses", t_estimate_above_remaining_refuses),
        ("exhausted cap refuses", t_exhausted_cap_refuses),
        ("unknown cost fails closed", t_unknown_cost_fails_closed),
        ("reservation released on completion", t_reservation_released_on_completion),
        ("spend op idempotent", t_spend_op_idempotent),
        ("profile-scoped matching", t_profile_scoped_matching),
        ("runner records cost and fences on cap", t_runner_records_cost_and_fences_on_cap),
        ("quarantine on exhaustion", t_quarantine_on_exhaustion),
        ("refuse does not stop", t_refuse_does_not_stop),
        ("policy validation fails closed", t_policy_validation_fails_closed),
        ("board shows cap instances", t_board_shows_cap_instances),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
