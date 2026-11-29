"""The agent's own persistent state, kept apart from the ERP:

* **learned memory** - corrections and header mappings that a human approved. Next time the same
  mistake shows up it is fixed without asking the LLM, and the fix still goes through validation.
* **audit log** - an append-only record of who started, reviewed, approved and committed what.
* **checkpoints** - LangGraph state, so an import waiting for review survives a restart.
* **commit snapshots** - what each import changed in the ERP and what it taught the memory, so a
  committed import can be rolled back.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

LEARNABLE_FIELDS = {"parent_code", "component_code", "unit"}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class AgentStore:
    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self.conn:
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS learned_corrections (field TEXT, wrong_value TEXT, right_value TEXT,"
                " source TEXT, times_confirmed INTEGER, last_confirmed TEXT, PRIMARY KEY (field, wrong_value))"
            )
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS learned_headers (header TEXT PRIMARY KEY, field TEXT,"
                " times_confirmed INTEGER, last_confirmed TEXT)"
            )
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT,"
                " import_id TEXT, event TEXT, actor TEXT, details TEXT)"
            )
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS commits (import_id TEXT PRIMARY KEY, ts TEXT, snapshot TEXT,"
                " learned TEXT, rolled_back_at TEXT, rolled_back_by TEXT)"
            )

    # --- checkpoints -----------------------------------------------------
    def checkpointer(self):
        """Durable LangGraph checkpoints in the same file; in-memory when the store is in-memory."""
        if self.path == ":memory:":
            from langgraph.checkpoint.memory import MemorySaver

            return MemorySaver()
        from langgraph.checkpoint.sqlite import SqliteSaver

        saver = SqliteSaver(sqlite3.connect(self.path, check_same_thread=False))
        saver.setup()
        return saver

    # --- learned corrections ---------------------------------------------
    def learn_correction(self, field: str, wrong: str, right: str, source: str) -> bool:
        """Remember an approved correction; returns whether anything was stored."""
        if field not in LEARNABLE_FIELDS or not wrong or not right or wrong == right:
            return False
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO learned_corrections VALUES (?, ?, ?, ?, 1, ?)"
                " ON CONFLICT(field, wrong_value) DO UPDATE SET"
                "  times_confirmed = CASE WHEN right_value = excluded.right_value THEN times_confirmed + 1 ELSE 1 END,"
                "  right_value = excluded.right_value, source = excluded.source,"
                "  last_confirmed = excluded.last_confirmed",
                (field, wrong, right, source, _now()),
            )
        return True

    def forget_correction(self, field: str, wrong: str, right: str) -> None:
        """Undo one confirmation of a correction (used by rollback). Confirmed by other imports too: count
        goes down. Only confirmed by this one: removed. Since changed to a different answer: left alone."""
        with self._lock, self.conn:
            self.conn.execute(
                "UPDATE learned_corrections SET times_confirmed = times_confirmed - 1"
                " WHERE field = ? AND wrong_value = ? AND right_value = ?", (field, wrong, right))
            self.conn.execute("DELETE FROM learned_corrections WHERE times_confirmed <= 0")

    def recall_correction(self, field: str, wrong: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM learned_corrections WHERE field = ? AND wrong_value = ?", (field, wrong)
        ).fetchone()
        return dict(row) if row else None

    def corrections(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM learned_corrections ORDER BY field, wrong_value")]

    # --- learned headers -------------------------------------------------
    def learn_header(self, header: str, field: str) -> None:
        from .mapping import _norm

        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO learned_headers VALUES (?, ?, 1, ?) ON CONFLICT(header) DO UPDATE SET"
                " times_confirmed = CASE WHEN field = excluded.field THEN times_confirmed + 1 ELSE 1 END,"
                " field = excluded.field, last_confirmed = excluded.last_confirmed",
                (_norm(header), field, _now()),
            )

    def learned_header_map(self, headers: list[str], already: dict[str, str]) -> dict[str, str]:
        """{field: header} for headers a reviewer has approved before, skipping fields already mapped."""
        from .mapping import _norm

        used = set(already.values())
        out: dict[str, str] = {}
        for h in headers:
            if h in used:
                continue
            row = self.conn.execute("SELECT field FROM learned_headers WHERE header = ?", (_norm(h),)).fetchone()
            if row and row[0] not in already and row[0] not in out:
                out[row[0]] = h
        return out

    # --- commit snapshots ------------------------------------------------
    def save_commit(self, import_id: str, snapshot: list[dict], learned: list[dict]) -> None:
        with self._lock, self.conn:
            self.conn.execute("INSERT OR REPLACE INTO commits VALUES (?, ?, ?, ?, NULL, NULL)",
                              (import_id, _now(), json.dumps(snapshot, ensure_ascii=False),
                               json.dumps(learned, ensure_ascii=False)))

    def get_commit(self, import_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM commits WHERE import_id = ?", (import_id,)).fetchone()
        if not row:
            return None
        return dict(row) | {"snapshot": json.loads(row["snapshot"]), "learned": json.loads(row["learned"])}

    def mark_rolled_back(self, import_id: str, by: str) -> None:
        with self._lock, self.conn:
            self.conn.execute("UPDATE commits SET rolled_back_at = ?, rolled_back_by = ? WHERE import_id = ?",
                              (_now(), by, import_id))

    # --- audit -----------------------------------------------------------
    def audit(self, import_id: str, event: str, actor: str = "agent", **details) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO audit_log (ts, import_id, event, actor, details) VALUES (?, ?, ?, ?, ?)",
                (_now(), import_id, event, actor, json.dumps(details, ensure_ascii=False, default=str)),
            )

    def audit_trail(self, import_id: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM audit_log", ()
        if import_id:
            sql, args = sql + " WHERE import_id = ?", (import_id,)
        rows = [dict(r) for r in self.conn.execute(sql + " ORDER BY id", args)]
        for r in rows:
            r["details"] = json.loads(r["details"])
        return rows

    def committed_file(self, sha256: str) -> dict | None:
        """Earlier committed import of byte-identical content, if any (guards against double imports)."""
        for row in self.conn.execute("SELECT * FROM audit_log WHERE event = 'committed' ORDER BY id DESC"):
            if json.loads(row["details"]).get("file_sha256") == sha256:
                return {"import_id": row["import_id"], "ts": row["ts"]}
        return None
