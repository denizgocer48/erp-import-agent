"""Repairing invalid rows.

* `memory_fixes` replays corrections a human approved in an earlier import.
* `rule_fixes` handles the boring, certain cases (typo'd material codes with one clear match, g -> kg).
* `llm_fixes` runs a small tool-calling agent for the rest: it can search and inspect ERP materials and
  must submit fixes through a typed tool. Whatever it proposes goes back through validation.
"""

from __future__ import annotations

import json

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool

from .erp import MockERP
from .llm import record_usage
from .schema import ALLOWED_UNITS, BomLine, Fix, Issue
from .store import AgentStore

FIXABLE_FIELDS = {"parent_code", "component_code", "quantity", "unit"}
CONVERSIONS = {("G", "KG"): 0.001, ("KG", "G"): 1000.0}


def memory_fixes(lines: list[BomLine], issues: list[Issue], erp: MockERP, store: AgentStore) -> list[Fix]:
    """Fixes learned from earlier approved imports. A remembered target must still be valid today."""
    by_row = {ln.row: ln for ln in lines}
    fixes: list[Fix] = []
    for iss in issues:
        if iss.code not in ("UNKNOWN_MATERIAL", "UNKNOWN_UNIT"):
            continue
        wrong = getattr(by_row[iss.row], iss.field)
        hit = store.recall_correction(iss.field, wrong) if wrong else None
        if not hit:
            continue
        right = hit["right_value"]
        still_valid = right in ALLOWED_UNITS if iss.field == "unit" else erp.get_material(right) is not None
        if still_valid:
            fixes.append(Fix(row=iss.row, field=iss.field, new_value=right,
                             reason=f"learned: approved {hit['times_confirmed']}x before ({hit['source']})"))
    return fixes


def rule_fixes(lines: list[BomLine], issues: list[Issue], erp: MockERP) -> list[Fix]:
    by_row = {ln.row: ln for ln in lines}
    fixes: list[Fix] = []
    for iss in issues:
        ln = by_row[iss.row]
        if iss.code == "UNKNOWN_MATERIAL":
            value = getattr(ln, iss.field)
            hits = erp.search_materials(value, limit=2)
            # Only auto-fix when one candidate is clearly best (e.g. "MT1003" -> "MT-1003").
            if hits and hits[0]["score"] >= 0.85 and (len(hits) == 1 or hits[0]["score"] - hits[1]["score"] >= 0.1):
                fixes.append(Fix(row=ln.row, field=iss.field, new_value=hits[0]["code"],
                                 reason=f"closest ERP code to '{value}' ({hits[0]['name']})"))
        elif iss.code == "UNIT_MISMATCH" and ln.quantity is not None:
            base = erp.get_material(ln.component_code)["base_unit"]
            factor = CONVERSIONS.get((ln.unit, base))
            if factor:
                fixes.append(Fix(row=ln.row, field="quantity", new_value=str(ln.quantity * factor),
                                 reason=f"converted {ln.quantity} {ln.unit} to {base}"))
                fixes.append(Fix(row=ln.row, field="unit", new_value=base, reason="material base unit"))
    return fixes


SYSTEM = """You repair rows of a bill-of-materials import before it is written to the ERP.
Use search_materials / get_material to find the right ERP records. Only propose a fix when the evidence
is strong (matching code pattern or clearly matching description). Never invent material codes.
If a row cannot be fixed with confidence, leave it out; a human will review it.
When done, call submit_fixes exactly once."""


def llm_fixes(llm, lines: list[BomLine], issues: list[Issue], erp: MockERP, max_steps: int = 8,
              usage: dict | None = None) -> list[Fix]:
    @tool
    def search_materials(query: str) -> str:
        """Fuzzy-search ERP materials by code or name. Returns up to 5 candidates."""
        return json.dumps(erp.search_materials(query), ensure_ascii=False)

    @tool
    def get_material(code: str) -> str:
        """Get one ERP material by exact code, or null if it does not exist."""
        return json.dumps(erp.get_material(code), ensure_ascii=False)

    @tool
    def submit_fixes(fixes: list[Fix]) -> str:
        """Submit the final list of fixes. Call once, at the end."""
        return "ok"

    tools = {t.name: t for t in (search_materials, get_material, submit_fixes)}
    model = llm.bind_tools(list(tools.values()))

    rows = [ln.model_dump(exclude_none=True) for ln in lines if ln.row in {i.row for i in issues}]
    messages = [
        SystemMessage(SYSTEM),
        HumanMessage(json.dumps({"rows": rows, "issues": [i.model_dump() for i in issues]}, ensure_ascii=False)),
    ]

    for _ in range(max_steps):
        ai = model.invoke(messages)
        if usage is not None:
            record_usage(usage, llm, ai)
        messages.append(ai)
        if not ai.tool_calls:
            break
        for call in ai.tool_calls:
            if call["name"] == "submit_fixes":
                raw = call["args"].get("fixes", [])
                proposed = [f if isinstance(f, Fix) else Fix.model_validate(f) for f in raw]
                return [f for f in proposed if f.field in FIXABLE_FIELDS]
            if call["name"] not in tools:
                result = f"error: unknown tool {call['name']!r}"
            else:
                try:
                    result = tools[call["name"]].invoke(call["args"])
                except Exception as exc:  # bad arguments: tell the model instead of crashing the import
                    result = f"error: {exc}"
            messages.append(ToolMessage(content=str(result), tool_call_id=call["id"]))
    return []


def apply_fixes(lines: list[BomLine], fixes: list[Fix]) -> list[BomLine]:
    by_row = {ln.row: ln.model_copy() for ln in lines}
    for f in fixes:
        ln = by_row.get(f.row)
        if ln is None or f.field not in FIXABLE_FIELDS:
            continue
        value = float(f.new_value) if f.field == "quantity" else f.new_value.strip().upper()
        setattr(ln, f.field, value)
    return [by_row[ln.row] for ln in lines]
