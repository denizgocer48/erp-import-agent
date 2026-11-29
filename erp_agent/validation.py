"""Deterministic rules. The LLM never decides whether data is valid; these checks do."""

from __future__ import annotations

import re
from collections import defaultdict

from .erp import MockERP
from .schema import ALLOWED_UNITS, REQUIRED_FIELDS, UNIT_SYNONYMS, BomLine, Issue


def normalize_unit(value: str | None) -> str | None:
    if value is None:
        return None
    key = str(value).strip().lower()
    return UNIT_SYNONYMS.get(key, str(value).strip().upper())


def to_number(value) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip().replace(",", "."))  # Turkish decimal comma
    except ValueError:
        return None


def _find_cycle(edges: list[tuple[str, str]]) -> list[str] | None:
    graph: dict[str, list[str]] = defaultdict(list)
    for p, c in edges:
        graph[p].append(c)
    WHITE, GREY, BLACK = 0, 1, 2
    color: dict[str, int] = defaultdict(int)
    stack: list[str] = []

    def dfs(node: str) -> list[str] | None:
        color[node] = GREY
        stack.append(node)
        for nxt in graph[node]:
            if color[nxt] == GREY:
                return stack[stack.index(nxt):] + [nxt]
            if color[nxt] == WHITE and (found := dfs(nxt)):
                return found
        stack.pop()
        color[node] = BLACK
        return None

    for n in list(graph):
        if color[n] == WHITE and (found := dfs(n)):
            return found
    return None


def validate(lines: list[BomLine], erp: MockERP) -> list[Issue]:
    issues: list[Issue] = []
    seen: dict[tuple[str, str], int] = {}

    for ln in lines:
        for f in REQUIRED_FIELDS:
            if getattr(ln, f) in (None, ""):
                issues.append(Issue(row=ln.row, field=f, code="MISSING", message=f"{f} is empty"))

        for f in ("parent_code", "component_code"):
            code = getattr(ln, f)
            if code and erp.get_material(code) is None:
                issues.append(Issue(row=ln.row, field=f, code="UNKNOWN_MATERIAL", message=f"'{code}' not found in ERP"))

        if ln.parent_code and ln.parent_code == ln.component_code:
            issues.append(Issue(row=ln.row, field="component_code", code="SELF_REFERENCE", message="item cannot contain itself"))

        if ln.quantity is not None and ln.quantity <= 0:
            issues.append(Issue(row=ln.row, field="quantity", code="NON_POSITIVE", message=f"quantity {ln.quantity} must be > 0"))

        if ln.unit and ln.unit not in ALLOWED_UNITS:
            issues.append(Issue(row=ln.row, field="unit", code="UNKNOWN_UNIT", message=f"unit '{ln.unit}' not in {ALLOWED_UNITS}"))

        if ln.component_code and ln.unit and (mat := erp.get_material(ln.component_code)):
            if mat["base_unit"] != ln.unit:
                issues.append(Issue(row=ln.row, field="unit", code="UNIT_MISMATCH",
                                    message=f"{ln.component_code} is kept in {mat['base_unit']}, file says {ln.unit}"))

        key = (ln.parent_code, ln.component_code)
        if all(key):
            if key in seen:
                issues.append(Issue(row=ln.row, field="component_code", code="DUPLICATE",
                                    message=f"same parent/component as row {seen[key]}"))
            else:
                seen[key] = ln.row

    new_edges = [k for k in seen]
    if cycle := _find_cycle(erp.bom_edges() + new_edges):
        rows = sorted({seen[e] for e in zip(cycle, cycle[1:], strict=False) if e in seen})
        for r in rows:
            issues.append(Issue(row=r, field="component_code", code="CYCLE", message=" -> ".join(cycle)))

    return issues


_TR = str.maketrans("ıİşŞğĞüÜöÖçÇ", "iissgguuoocc")


def _words(text: str | None) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower().translate(_TR)) if len(w) >= 3}


def description_warnings(lines: list[BomLine], changed_rows: set[int], erp: MockERP) -> list[dict]:
    """Second opinion on automatically changed material codes.

    A fix can point at a code that exists in the ERP and still be the wrong part (e.g. the compressor
    instead of the remote control), and validation cannot see that. When the spreadsheet's own description
    shares no word with the ERP name of the new code, the reviewer is warned. Warnings do not block.
    """
    out = []
    for ln in lines:
        if ln.row not in changed_rows or not ln.description or not ln.component_code:
            continue
        mat = erp.get_material(ln.component_code)
        if mat and not (_words(ln.description) & _words(mat["name"])):
            out.append({"row": ln.row, "field": "component_code", "code": "DESCRIPTION_MISMATCH",
                        "message": f"file says '{ln.description}', {ln.component_code} is '{mat['name']}'"})
    return out


def coerce_row(row_no: int, raw: dict, column_map: dict[str, str]) -> BomLine:
    """Apply the header mapping and basic type cleanup to one Excel row."""
    def get(field: str):
        header = column_map.get(field)
        val = raw.get(header) if header else None
        if isinstance(val, float) and val != val:  # NaN from pandas
            return None
        return val

    def text(v):
        return None if v is None else str(v).strip().upper() or None

    return BomLine(
        row=row_no,
        parent_code=text(get("parent_code")),
        component_code=text(get("component_code")),
        quantity=to_number(get("quantity")),
        unit=normalize_unit(get("unit")),
        position=None if get("position") is None else str(get("position")),
        description=None if get("description") is None else str(get("description")),
    )
