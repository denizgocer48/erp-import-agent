"""A small SQLite stand-in for the ERP. It exposes the operations the agent needs: look up
materials, search them, read existing BOM structure and write new BOM lines in one transaction."""

from __future__ import annotations

import difflib
import sqlite3
from pathlib import Path

SEED_MATERIALS = [
    ("KL-2000", "Split klima iç ünite 12000 BTU", "AD"),
    ("KL-2100", "Split klima dış ünite 12000 BTU", "AD"),
    ("SG-5000", "Soğutma grubu 50 kW", "AD"),
    ("MT-1001", "Kompresör rotary 1.5 HP", "AD"),
    ("MT-1002", "Fan motoru 220V", "AD"),
    ("MT-1003", "Bakır boru 3/8\"", "M"),
    ("MT-1004", "Bakır boru 1/4\"", "M"),
    ("MT-1005", "R32 soğutucu gaz", "KG"),
    ("MT-1006", "Evaporatör serpantini", "AD"),
    ("MT-1007", "Kondenser serpantini", "AD"),
    ("MT-1008", "Kontrol kartı", "AD"),
    ("MT-1009", "Kumanda", "AD"),
    ("MT-1010", "Izolasyon köpüğü", "M"),
    ("MT-1011", "Galvaniz sac gövde", "AD"),
    ("MT-1012", "Vida M4x10", "AD"),
]


class MockERP:
    def __init__(self, path: str | Path = ":memory:") -> None:
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init()

    def _init(self) -> None:
        c = self.conn
        c.execute("CREATE TABLE IF NOT EXISTS materials (code TEXT PRIMARY KEY, name TEXT, base_unit TEXT)")
        c.execute(
            "CREATE TABLE IF NOT EXISTS bom (parent_code TEXT, component_code TEXT, quantity REAL, unit TEXT,"
            " position TEXT, PRIMARY KEY (parent_code, component_code))"
        )
        if c.execute("SELECT COUNT(*) FROM materials").fetchone()[0] == 0:
            c.executemany("INSERT INTO materials VALUES (?, ?, ?)", SEED_MATERIALS)
        c.commit()

    # --- reads -----------------------------------------------------------
    def get_material(self, code: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM materials WHERE code = ?", (code,)).fetchone()
        return dict(row) if row else None

    def material_codes(self) -> list[str]:
        return [r[0] for r in self.conn.execute("SELECT code FROM materials")]

    def search_materials(self, query: str, limit: int = 5) -> list[dict]:
        """Fuzzy search on code and name; what a user would do in the ERP search screen."""
        q = query.strip().upper()
        rows = [dict(r) for r in self.conn.execute("SELECT * FROM materials")]

        def score(m: dict) -> float:
            code_s = difflib.SequenceMatcher(None, q.replace(" ", ""), m["code"]).ratio()
            name_s = difflib.SequenceMatcher(None, q.lower(), m["name"].lower()).ratio()
            contains = 0.3 if q.lower() in m["name"].lower() or q in m["code"] else 0
            return max(code_s, name_s) + contains

        ranked = sorted(rows, key=score, reverse=True)
        return [m | {"score": round(score(m), 2)} for m in ranked[:limit]]

    def bom_edges(self) -> list[tuple[str, str]]:
        return [(r[0], r[1]) for r in self.conn.execute("SELECT parent_code, component_code FROM bom")]

    def bom_lines(self, parent_code: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM bom", ()
        if parent_code:
            sql, args = sql + " WHERE parent_code = ?", (parent_code,)
        return [dict(r) for r in self.conn.execute(sql, args)]

    def explode(self, code: str, max_depth: int = 20) -> list[dict]:
        """Multi-level BOM explosion with cumulative quantities (what one unit of `code` consumes)."""
        out: list[dict] = []

        def walk(parent: str, factor: float, level: int, path: tuple[str, ...]) -> None:
            if level > max_depth:
                return
            for ln in self.bom_lines(parent):
                child = ln["component_code"]
                if child in path:  # defensive: never loop on bad data
                    continue
                qty = factor * ln["quantity"]
                out.append({"level": level, "parent_code": parent, "component_code": child,
                            "quantity": ln["quantity"], "unit": ln["unit"], "total_quantity": round(qty, 6)})
                walk(child, qty, level + 1, path + (child,))

        walk(code, 1.0, 1, (code,))
        return out

    def where_used(self, code: str) -> list[str]:
        """Every item that contains `code` directly or indirectly."""
        parents_of: dict[str, set[str]] = {}
        for p, c in self.bom_edges():
            parents_of.setdefault(c, set()).add(p)
        seen: set[str] = set()
        todo = [code]
        while todo:
            for p in parents_of.get(todo.pop(), ()):
                if p not in seen:
                    seen.add(p)
                    todo.append(p)
        return sorted(seen)

    def preview_changes(self, lines: list[dict]) -> dict:
        """What writing `lines` would do: new lines, updated lines (old -> new), unchanged lines,
        and which existing products are affected higher up the tree."""
        new, updated, unchanged = [], [], 0
        for ln in lines:
            row = self.conn.execute("SELECT quantity, unit FROM bom WHERE parent_code = ? AND component_code = ?",
                                    (ln["parent_code"], ln["component_code"])).fetchone()
            key = {"row": ln.get("row"), "parent_code": ln["parent_code"], "component_code": ln["component_code"]}
            if row is None:
                new.append(key | {"quantity": ln["quantity"], "unit": ln["unit"]})
            elif (row["quantity"], row["unit"]) != (ln["quantity"], ln["unit"]):
                updated.append(key | {"old": {"quantity": row["quantity"], "unit": row["unit"]},
                                      "new": {"quantity": ln["quantity"], "unit": ln["unit"]}})
            else:
                unchanged += 1
        changed_parents = {c["parent_code"] for c in new + updated}
        impacted = sorted({p for code in changed_parents for p in self.where_used(code)} - changed_parents)
        return {"new": new, "updated": updated, "unchanged": unchanged,
                "changed_parents": sorted(changed_parents), "impacted_parents": impacted}

    # --- writes ----------------------------------------------------------
    def upsert_bom_lines(self, lines: list[dict]) -> int:
        """All-or-nothing write: either every line lands or none does."""
        with self.conn:
            self.conn.executemany(
                "INSERT INTO bom VALUES (:parent_code, :component_code, :quantity, :unit, :position)"
                " ON CONFLICT(parent_code, component_code) DO UPDATE SET quantity = excluded.quantity,"
                " unit = excluded.unit, position = excluded.position",
                [{"position": None} | ln for ln in lines],
            )
        return len(lines)

    def snapshot(self, lines: list[dict]) -> list[dict]:
        """How each (parent, component) that `lines` will write looks right now: None if it does not exist."""
        out = []
        for ln in lines:
            row = self.conn.execute("SELECT quantity, unit, position FROM bom WHERE parent_code = ? AND component_code = ?",
                                    (ln["parent_code"], ln["component_code"])).fetchone()
            out.append({"parent_code": ln["parent_code"], "component_code": ln["component_code"],
                        "before": dict(row) if row else None,
                        "written": {k: ln.get(k) for k in ("quantity", "unit", "position")}})
        return out

    def restore(self, snapshot: list[dict]) -> dict:
        """Undo a write recorded by `snapshot`, all or nothing.

        A line is only restored if it still holds exactly what the import wrote. If anyone changed it
        since, nothing is touched and the conflicting lines are returned, so newer data is never overwritten.
        """
        conflicts = []
        for s in snapshot:
            row = self.conn.execute("SELECT quantity, unit, position FROM bom WHERE parent_code = ? AND component_code = ?",
                                    (s["parent_code"], s["component_code"])).fetchone()
            if row is None or dict(row) != s["written"]:
                conflicts.append({"parent_code": s["parent_code"], "component_code": s["component_code"],
                                  "expected": s["written"], "found": dict(row) if row else None})
        if conflicts:
            return {"restored": 0, "conflicts": conflicts}
        with self.conn:
            for s in snapshot:
                key = (s["parent_code"], s["component_code"])
                if s["before"] is None:
                    self.conn.execute("DELETE FROM bom WHERE parent_code = ? AND component_code = ?", key)
                else:
                    b = s["before"]
                    self.conn.execute("UPDATE bom SET quantity = ?, unit = ?, position = ?"
                                      " WHERE parent_code = ? AND component_code = ?",
                                      (b["quantity"], b["unit"], b["position"], *key))
        return {"restored": len(snapshot), "conflicts": []}
