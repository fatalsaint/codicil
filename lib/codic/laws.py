"""codic.laws — mechanical law enforcement (SPEC 4).

A law file is front matter (id, revision, kind, scope, enforcement) plus
prose. Only `kind: mechanical` laws are enforced by code here; judgment laws
ride in the review contract and authority laws gate privileged actions
elsewhere. Enforcement uses an allowlisted rule set: a law naming an
unsupported enforcement rule is rejected at load, and a mechanical law that
cannot be resolved fails closed. Prose never enforces anything, and no
mechanically enforceable law is ever delegated to an LLM.

`max_attempts` bounds UNSUCCESSFUL repair cycles (a failed attempt, a rejected
review or approval, or a failed merge), not total lifetime dispatches: a
maintainer requeue or a legitimate fresh attempt does not consume the repair
budget. This is the "bounded unsuccessful repair cycle" of SPEC 8, kept
separate from concurrency, provider quota and monetary budget.
"""
from __future__ import annotations

import re
from pathlib import Path

RULES = ("max_attempts",)  # supported mechanical enforcement rules
KINDS = ("mechanical", "judgment", "authority")

_FM_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.S)


class LawError(Exception):
    pass


def _parse_frontmatter(text: str, src: str) -> dict:
    m = _FM_RE.match(text)
    if not m:
        raise LawError(f"{src}: law must begin with a --- front matter block")
    fm: dict[str, object] = {}
    for line in m.group(1).splitlines():
        line = line.split("#", 1)[0].rstrip()
        if not line or ":" not in line:
            continue
        k, v = line.split(":", 1)
        fm[k.strip()] = v.strip()
    return fm


def load(laws_dir: Path) -> list[dict]:
    """Load and validate every law file. Fail closed on a bad schema or an
    unsupported mechanical enforcement rule."""
    out: list[dict] = []
    if not laws_dir.exists():
        return out
    for path in sorted(laws_dir.glob("*.md")):
        fm = _parse_frontmatter(path.read_text(), path.name)
        for req in ("id", "revision", "kind"):
            if req not in fm:
                raise LawError(f"{path.name}: missing required field {req!r}")
        if str(fm["kind"]) not in KINDS:
            raise LawError(f"{path.name}: kind must be one of {KINDS}")
        law = {"id": str(fm["id"]), "revision": int(str(fm["revision"])),
               "kind": str(fm["kind"]), "rule": None, "params": {}}
        if law["kind"] == "mechanical":
            rule = str(fm.get("enforcement", "")).strip()
            if not rule:
                raise LawError(f"{path.name}: mechanical law needs enforcement.rule")
            name, _, arg = rule.partition(" ")
            if name not in RULES:
                raise LawError(f"{path.name}: unsupported enforcement rule {name!r} "
                               f"(supported: {', '.join(RULES)}); failing closed")
            law["rule"] = name
            if arg:
                try:
                    law["params"] = {"max": int(arg)}
                except ValueError:
                    raise LawError(f"{path.name}: rule argument must be an integer")
        out.append(law)
    return out


def max_attempts(laws: list[dict]) -> int | None:
    for law in laws:
        if law["rule"] == "max_attempts":
            return law["params"].get("max")
    return None


def summary(laws: list[dict]) -> list[dict]:
    """An immutable, order-stable description of the law set, recorded on
    apply so the audit history shows exactly which law revisions took effect."""
    return sorted(
        ({"id": l["id"], "revision": l["revision"], "kind": l["kind"],
          "rule": l["rule"]} for l in laws),
        key=lambda x: (x["id"], x["revision"]))
