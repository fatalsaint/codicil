"""codic.evidence — immutable, content-addressed evidence (SPEC 6/9).

A submission records evidence (test output, a manifest, a log) as content
addressed by sha256. The digest is what a verdict and an approval bind to, so
evidence cannot be swapped after review. The body is stored once, immutably,
under evidence/<digest>; a transition that references a digest verifies the
body is present. Evidence is referenced by digest, never by a mutable path.
"""
from __future__ import annotations

from pathlib import Path

from .fs import sha256_bytes


def digest(content: str | bytes) -> str:
    if isinstance(content, str):
        content = content.encode()
    return sha256_bytes(content)


def store(evidence_dir: Path, content: str | bytes) -> str:
    if isinstance(content, str):
        content = content.encode()
    d = sha256_bytes(content)
    path = Path(evidence_dir) / d
    if not path.exists():
        path.write_bytes(content)
    return d


def exists(evidence_dir: Path, d: str) -> bool:
    return bool(d) and (Path(evidence_dir) / d).exists()
