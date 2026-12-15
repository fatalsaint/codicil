"""codic_fleet.costing — actual metered usage read from the agent harness.

OpenCode persists every session's cumulative cost and tokens in its SQLite
database, keyed by the directory the session ran in. Codic launches each
attempt in a fresh clone directory, so the directory is an exact attribution
key: no parsing of agent output, no trust in what the agent claims to have
spent. Other kinds have no reader yet; an absent or unreadable database is
"unknown cost", which spend caps treat as refused unless the cap explicitly
allows unknown-cost work (SPEC: unknown cost is never free).
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from . import fleet_capacity as fc


def db_path() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "opencode" / "opencode.db"


def cost_reportable(cap, model: str) -> bool:
    """Whether the launcher kind for this model can report actual cost."""
    try:
        kind = fc.agent_kind(cap, model)
    except Exception:  # noqa: BLE001 - capacity surface varies in tests
        return False
    return kind == "opencode" and db_path().exists()


def for_directory(directory) -> dict | None:
    """Cumulative (usd, tokens) of all OpenCode sessions run in `directory`.
    None: unknown (no database, locked, schema missing)."""
    db = db_path()
    if not db.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1.0)
        try:
            row = con.execute(
                "SELECT COALESCE(SUM(cost), 0),"
                " COALESCE(SUM(tokens_input + tokens_output"
                "        + tokens_reasoning + tokens_cache_read"
                "        + tokens_cache_write), 0)"
                " FROM session WHERE directory = ?", (str(directory),)).fetchone()
        finally:
            con.close()
        return {"usd": float(row[0] or 0.0), "tokens": int(row[1] or 0)}
    except sqlite3.Error:
        return None
