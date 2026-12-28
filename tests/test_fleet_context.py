#!/usr/bin/env python3
"""Phase 5: Fleet context integration and launch-issued identity.

Fleet refuses launches whose mandatory context does not fit (no silent
fallback), injects reconstructed context into every implement launch, and
issues a signed actor identity token bound to the ticket attempt. Doctor
shows the policy revision and every revocation act.

Run: python3 tests/test_fleet_context.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import identity  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
BIN = str(REPO / "bin" / "codic")

CAP = """
[pool]
global = 8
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
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


class FakeBackend:
    name = "herdr"

    def __init__(self):
        self.launched: list[str] = []

    def available(self):
        return True

    def list_sessions(self):
        return []

    def live(self, name):
        return False

    def terminate(self, name):
        pass

    def launch(self, session, cmd, cwd, env):
        self.launched.append(session)


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-fc-"))
    try:
        fn(tmp)
        print(f"  ok  {name}")
    except AssertionError as e:
        FAILURES.append(f"{name}: {e}")
        print(f"  FAIL {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILURES.append(f"{name}: unexpected {type(e).__name__}: {e}")
        print(f"  ERR  {name}: {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def rig(tmp: Path, extra_policy: str = ""):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    if extra_policy:
        base = f.policy_path.read_text() if f.policy_path.exists() else ""
        f.policy_path.write_text(base + extra_policy)
    f.repo.mkdir(parents=True, exist_ok=True)
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    be = FakeBackend()
    r = Runner(c, be, cwd=str(f.repo), bin_path=BIN)
    return f, c, r, be


def add_impl(c, tid="T1"):
    c.add_ticket(f"add-{tid}", tid, title=f"ticket {tid}", role="implementer",
                 question="Q?", acceptance="true", files=[f"src/{tid}.py"],
                 deps=[], priority=0, actor=MAINT)


def codic(f, *args):
    return subprocess.run([sys.executable, BIN, "--codic", str(f.root), *args],
                          capture_output=True, text=True)


def t_launch_blocked_on_incomplete_context(tmp):
    # mandatory context cannot fit the launch budget -> the ticket is never
    # claimed and never launched; the block is visible with its remedy
    f, c, r, be = rig(tmp, "[context]\nticket = 10\n")
    add_impl(c)
    r.tick()
    st = c.state()
    assert st.tickets["T1"].status == "proposed", \
        f"ticket must not launch on incomplete context: {st.tickets['T1'].status}"
    assert be.launched == [], "backend must not be launched"
    blocked = json.dumps(r.tick()["blocked"])
    assert "mandatory context" in blocked, blocked


def t_launch_proceeds_with_fitting_context(tmp):
    f, c, r, be = rig(tmp)
    add_impl(c)
    r.tick()
    assert c.state().tickets["T1"].status == "implementing", \
        "fitting context must not block the launch"
    assert be.launched, "backend launch expected"


def t_context_section_carries_constraints(tmp):
    f, c, r, be = rig(tmp)
    add_impl(c)
    c.knowledge_add("k1", {"id": "k1", "kind": "constraint",
                           "title": "no global interpreter lock hacks",
                           "body": "never monkeypatch the GIL",
                           "scope": "ticket:T1"}, actor=MAINT)
    t = c.state().tickets["T1"]
    section = r._context_section(t, "")
    assert "PROJECT CONTEXT" in section and "monkeypatch the GIL" in section, \
        "reconstructed constraints must ride every launch prompt"


def t_identity_token_bound_to_attempt(tmp):
    f, c, r, be = rig(tmp)
    add_impl(c)
    t = c.state().tickets["T1"]
    block = r._identity_block(t, "pane-1", "w-T1", 1)
    assert "token:" in block
    tok = block.split("token: `")[1].split("`")[0]
    bound = identity.verify(f, tok, ticket="T1")
    assert bound["role"] == "implementer" and bound["id"] == "w-T1"
    try:
        identity.verify(f, tok, ticket="T2")
        raise AssertionError("token honored on a foreign ticket")
    except identity.TokenError as e:
        assert "bound to ticket" in str(e)
    forged = tok[:-2] + ("ab" if not tok.endswith("ab") else "cd") + "." + \
        tok.rsplit(".", 1)[1]
    try:
        identity.verify(f, forged, ticket="T1")
        raise AssertionError("forged token verified")
    except identity.TokenError as e:
        assert "signature" in str(e)


def t_cli_token_overrides_self_asserted_identity(tmp):
    # a launch token replaces --by/--role: the implementer token cannot
    # record a review verdict no matter what --role it is paired with
    f, c, r, be = rig(tmp)
    add_impl(c)
    t = c.state().tickets["T1"]
    tok = identity.issue(f, actor_id="w-T1", role="implementer",
                         ticket="T1", epoch=1)
    p = codic(f, "fact", "verdict", "T1", "--kind", "review",
             "--decision", "accept", "--role", "reviewer", "--by", "sneaky",
             "--token", tok)
    out = p.stdout + p.stderr
    assert "no grant" in out, out
    # a token bound to another ticket is refused outright
    tok2 = identity.issue(f, actor_id="w-T2", role="implementer",
                          ticket="T9", epoch=1)
    p2 = codic(f, "fact", "verdict", "T1", "--kind", "review",
               "--decision", "accept", "--token", tok2)
    assert "launch token refused" in p2.stdout + p2.stderr


def t_cli_fact_and_policy_history(tmp):
    f, c, r, be = rig(tmp)
    add_impl(c)
    p = codic(f, "policy", "apply", "--reason", "activate rev 1",
              "--by", "maint")
    assert '"ok": true' in p.stdout, p.stdout + p.stderr
    h = codic(f, "policy", "history")
    assert "rev 1: apply" in h.stdout, h.stdout
    v = codic(f, "fact", "verdict", "T1", "--kind", "review",
              "--decision", "accept", "--by", "rev1", "--role", "reviewer")
    assert '"ok": true' in v.stdout, v.stdout + v.stderr
    facts = [x for x in c.state().facts.values() if x["type"] == "verdict"]
    assert facts and facts[0]["by"] == "rev1"


def t_doctor_shows_policy_state(tmp):
    f, c, r, be = rig(tmp)
    codic(f, "policy", "apply", "--reason", "rev 1", "--by", "maint")
    codic(f, "policy", "revoke", "--scope", "verdict:review",
          "--reason", "cohort compromised", "--by", "maint")
    p = codic(f, "doctor")
    doc = json.loads(p.stdout)
    pol = doc["policy"]
    assert pol["revision"] == 1 and pol["preconditions"] == "v2-compat"
    assert pol["revocations"] and \
        pol["revocations"][0]["scope"] == "verdict:review"
    assert pol["revocations"][0]["reason"] == "cohort compromised"


def t_role_skill_pack_selection(tmp):
    # Fleet-selected policy-pack content: a project file rides the launch;
    # no file, no text. The shipped generic pack must stay complete.
    f, c, r, be = rig(tmp)
    assert r._role_skill_text("implementer") == ""
    (f.repo / "policies" / "skills").mkdir(parents=True)
    (f.repo / "policies" / "skills" / "implementer.md").write_text(
        "# Implementer\n\nproject-specific discipline\n")
    txt = r._role_skill_text("implementer")
    assert "project-specific discipline" in txt
    for role in ("implementer", "architect", "reviewer", "approver",
                 "integrator", "planner"):
        p = REPO / "policies" / "skills" / f"{role}.md"
        assert p.exists(), f"generic pack missing {role}"
        assert "Derived from" in p.read_text(), f"{role} missing provenance"


def t_base_role_skill_is_generic_pack(tmp):
    # The launch base must be the generic pack, not the V2 archive: the V2
    # role text prescribes file fences and a smallest-change mandate that
    # V3 policy forbids the platform from imposing on every project.
    from codic_fleet import agent_worker
    for role in ("implementer", "architect", "reviewer", "approver",
                 "integrator"):
        txt = agent_worker._skill(role)
        assert txt.strip(), f"base skill empty for {role}"
        assert "Derived from" in txt, f"{role} base is not the generic pack"
        low = txt.lower()
        assert "smallest change" not in low, f"{role} base carries V2 text"
        assert "write scope" not in low, f"{role} base carries V2 file fence"


def t_full_prompt_budget_not_just_bundle(tmp):
    # mandatory context fits an empty prompt but NOT a large one: the budget
    # is validated against the whole assembled prompt, so the launch fails
    # closed rather than shipping a truncated bundle
    f, c, r, be = rig(tmp, "[context]\nticket = 2000\n")
    add_impl(c)
    t = c.state().tickets["T1"]
    small = r._context_section(t, "")          # fits on its own
    assert "PROJECT CONTEXT" in small
    huge = "x" * 6000                          # ~1500 tokens of prompt
    try:
        r._context_section(t, huge)
        raise AssertionError("oversized prompt must not silently truncate")
    except Exception as e:
        assert type(e).__name__ == "ContextIncomplete", repr(e)


def t_all_agent_launch_paths_carry_context(tmp):
    # static guarantee: every agent_worker prompt site in the runner appends
    # the reconstructed context section (no launch path ships without it)
    src = (REPO / "lib" / "codic_fleet" / "runner.py").read_text()
    sites = src.count("agent_worker.")
    ctx = src.count("_context_section(")
    skill = src.count("_role_skill_text(")
    assert ctx >= 7, f"expected >=7 context-section sites, found {ctx}"
    assert skill >= 7, f"expected >=7 role-skill sites, found {skill}"
    assert sites >= ctx, "context sites must not exceed prompt sites"


def main():
    tests = [
        ("incomplete mandatory context blocks the launch",
         t_launch_blocked_on_incomplete_context),
        ("fitting context launches normally", t_launch_proceeds_with_fitting_context),
        ("reconstructed constraints ride the launch prompt",
         t_context_section_carries_constraints),
        ("launch token is bound and unforgeable", t_identity_token_bound_to_attempt),
        ("token overrides self-asserted identity at the CLI",
         t_cli_token_overrides_self_asserted_identity),
        ("fact and policy history CLI surface", t_cli_fact_and_policy_history),
        ("doctor shows policy revision and revocations", t_doctor_shows_policy_state),
        ("role skill pack is project-selected and complete", t_role_skill_pack_selection),
        ("base role skill is the generic pack, not the V2 archive",
         t_base_role_skill_is_generic_pack),
        ("full prompt budget validated, not just the bundle", t_full_prompt_budget_not_just_bundle),
        ("every agent launch path carries context", t_all_agent_launch_paths_carry_context),
    ]
    for name, fn in tests:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print("  - " + f)
        return 1
    print("ALL PASSED (fleet context + identity)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
