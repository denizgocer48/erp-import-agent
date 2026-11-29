r"""The import agent as a LangGraph state machine.

    load -> map_columns -> validate --(issues, rounds left)--> fix --> validate
                 |            \--(clean or out of rounds)--> summarize -> review (human)
                 |                                                         |-> commit  (approved)
                 |                                                         |-> reject  (declined / not authorised)
                 |                                                         \-> human_fix -> validate  (corrections)
                 \--(required column missing)--> fail

Fixes are tried cheapest first: learned memory -> deterministic rules -> LLM tool agent. Whatever the
source, every fix goes back through validation, and nothing is written before a human approves.
"""

from __future__ import annotations

import csv
import hashlib
import json
import operator
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from .erp import MockERP
from .fixer import FIXABLE_FIELDS, apply_fixes, llm_fixes, memory_fixes, rule_fixes
from .mapping import llm_map, missing_required, rule_based_map
from .reader import read_table
from .schema import ALLOWED_UNITS, BomLine, Fix, Issue
from .store import LEARNABLE_FIELDS, AgentStore
from .validation import coerce_row, description_warnings, validate

WRITE_FIELDS = ("parent_code", "component_code", "quantity", "unit", "position")
LEARN_FROM = {"llm", "human", "memory"}


class ImportState(TypedDict, total=False):
    file_path: str
    file_sha256: str
    auto_approve: bool
    max_fix_rounds: int
    headers: list[str]
    raw_rows: list[dict]
    column_map: dict[str, str]
    column_map_sources: dict[str, str]
    lines: list[dict]
    issues: list[dict]
    fix_round: int
    applied_fixes: Annotated[list[dict], operator.add]
    rejected_fixes: Annotated[list[dict], operator.add]
    llm_usage: Annotated[list[dict], operator.add]
    review_summary: dict
    decision: dict
    result: dict
    log: Annotated[list[str], operator.add]


def _import_id(config: RunnableConfig) -> str:
    return (config or {}).get("configurable", {}).get("thread_id", "?")


def _ready_lines(state: ImportState, exclude: set[int] = frozenset()) -> list[dict]:
    bad = {i["row"] for i in state["issues"]} | set(exclude)
    return [ln for ln in state["lines"] if ln["row"] not in bad]


def build_graph(erp: MockERP, llm=None, output_dir: str | Path = "output", checkpointer=None, *,
                mapping_llm=None, store: AgentStore | None = None, approvers: set[str] | None = None):
    """
    llm          model for the repair agent (None = rules only)
    mapping_llm  model for column mapping; defaults to `llm` (route a cheaper model here)
    store        learned memory + audit log + durable checkpoints
    approvers    if given, only these reviewers may approve or correct an import
    """
    output_dir = Path(output_dir)
    store = store or AgentStore(":memory:")
    mapping_llm = mapping_llm if mapping_llm is not None else llm

    def is_authorized(by: str | None) -> bool:
        return approvers is None or by in approvers

    # --- nodes -------------------------------------------------------------
    def load(state: ImportState, config: RunnableConfig) -> ImportState:
        path = state["file_path"]
        sha = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        headers, rows = read_table(path)
        store.audit(_import_id(config), "started", file=Path(path).name, file_sha256=sha, rows=len(rows))
        return {"headers": headers, "raw_rows": rows, "fix_round": 0, "file_sha256": sha,
                "log": [f"loaded {len(rows)} rows, columns: {headers}"]}

    def map_columns(state: ImportState) -> ImportState:
        headers = state["headers"]
        mapping = rule_based_map(headers)
        sources = {f: "rules" for f in mapping}
        log = [f"rule-based mapping: {mapping}"]

        learned = store.learned_header_map(headers, mapping)
        if learned:
            mapping |= learned
            sources |= {f: "memory" for f in learned}
            log.append(f"learned mapping: {learned}")

        usage: list[dict] = []
        if missing_required(mapping) and mapping_llm is not None:
            u = {"task": "mapping"}
            extra = llm_map(mapping_llm, headers, state["raw_rows"], mapping, usage=u)
            mapping |= extra
            sources |= {f: "llm" for f in extra}
            usage.append(u)
            log.append(f"LLM mapped: {extra}")

        lines = [coerce_row(i + 2, r, mapping).model_dump() for i, r in enumerate(state["raw_rows"])]  # +2: header
        return {"column_map": mapping, "column_map_sources": sources, "lines": lines, "llm_usage": usage, "log": log}

    def route_after_map(state: ImportState) -> Literal["validate", "fail"]:
        return "fail" if missing_required(state["column_map"]) else "validate"

    def fail(state: ImportState, config: RunnableConfig) -> ImportState:
        missing = missing_required(state["column_map"])
        store.audit(_import_id(config), "failed", reason="missing columns", missing=missing)
        return {"result": {"status": "failed", "reason": f"could not find columns for {missing}"},
                "log": [f"stopped: missing columns {missing}"]}

    def validate_node(state: ImportState) -> ImportState:
        issues = validate([BomLine(**ln) for ln in state["lines"]], erp)
        return {"issues": [i.model_dump() for i in issues], "log": [f"validation: {len(issues)} issue(s)"]}

    def route_after_validate(state: ImportState) -> Literal["fix", "summarize"]:
        if state["issues"] and state["fix_round"] < state.get("max_fix_rounds", 2):
            return "fix"
        return "summarize"

    def fix(state: ImportState) -> ImportState:
        lines = [BomLine(**ln) for ln in state["lines"]]
        by_row = {ln.row: ln for ln in lines}
        issues = [Issue(**i) for i in state["issues"]]
        tagged: list[tuple[Fix, str]] = []
        rejected: list[dict] = []
        usage: list[dict] = []

        def remaining() -> list[Issue]:
            done = {(f.row, f.field) for f, _ in tagged}
            return [i for i in issues if (i.row, i.field) not in done]

        # Cheapest first: what we learned, then certain rules, then the model.
        tagged += [(f, "memory") for f in memory_fixes(lines, issues, erp, store)]
        tagged += [(f, "rules") for f in rule_fixes(lines, remaining(), erp)]
        if (open_issues := remaining()) and llm is not None:
            u = {"task": "repair"}
            proposed = llm_fixes(llm, lines, open_issues, erp, usage=u)
            usage.append(u)
            # Guardrail: the model may only touch rows that actually have an open issue.
            allowed_rows = {i.row for i in open_issues}
            for f in proposed:
                if f.row in allowed_rows:
                    tagged.append((f, "llm"))
                else:
                    rejected.append(f.model_dump() | {"source": "llm", "why": "row had no open issue"})

        new_round = state["fix_round"] + 1
        if not tagged:  # nothing more we can do automatically
            new_round = state.get("max_fix_rounds", 2)
        fixes = [f for f, _ in tagged]
        records = [f.model_dump() | {"old_value": getattr(by_row[f.row], f.field, None) if f.row in by_row else None,
                                     "round": new_round, "source": src} for f, src in tagged]
        counts = {s: sum(1 for _, x in tagged if x == s) for s in ("memory", "rules", "llm")}
        return {
            "lines": [ln.model_dump() for ln in apply_fixes(lines, fixes)],
            "applied_fixes": records,
            "rejected_fixes": rejected,
            "llm_usage": usage,
            "fix_round": new_round,
            "log": [f"fix round {new_round}: {counts}" + (f", {len(rejected)} rejected" if rejected else "")],
        }

    def summarize(state: ImportState, config: RunnableConfig) -> ImportState:
        bad_rows = sorted({i["row"] for i in state["issues"]})
        ready = _ready_lines(state)
        auto_changed = {f["row"] for f in state.get("applied_fixes", [])
                        if f["field"] == "component_code" and f["source"] != "human"}
        warnings = description_warnings([BomLine(**ln) for ln in ready], auto_changed, erp)
        summary = {
            "import_id": _import_id(config),
            "file": state["file_path"],
            "rows_total": len(state["lines"]),
            "rows_ready": len(ready),
            "rows_blocked": bad_rows,
            "open_issues": state["issues"],
            "warnings": warnings,
            "applied_fixes": state.get("applied_fixes", []),
            "rejected_fixes": state.get("rejected_fixes", []),
            "column_map": state["column_map"],
            "column_map_sources": state.get("column_map_sources", {}),
            "changes": erp.preview_changes(ready),
            "previously_committed": store.committed_file(state["file_sha256"]),
            "llm_usage": state.get("llm_usage", []),
        }
        store.audit(summary["import_id"], "review_requested", rows_ready=len(ready), rows_blocked=bad_rows,
                    warnings=[w["row"] for w in warnings])
        return {"review_summary": summary, "log": ["review summary prepared"]}

    def review(state: ImportState) -> ImportState:
        if state.get("auto_approve"):
            raw = {"approved": True, "by": "auto"}
        else:
            # Pauses the graph; resumed with Command(resume={"approved": bool, "by": "...",
            #   "exclude_rows": [..], "corrections": [{"row", "field", "new_value", "reason"}]}).
            raw = interrupt(state["review_summary"])
        decision = {"approved": bool(raw.get("approved")), "by": raw.get("by") or "unknown",
                    "exclude_rows": [int(r) for r in raw.get("exclude_rows", [])],
                    "corrections": list(raw.get("corrections", [])), "comment": raw.get("comment")}
        decision["authorized"] = is_authorized(decision["by"])
        return {"decision": decision, "log": [f"review decision: {decision}"]}

    def route_after_review(state: ImportState) -> Literal["human_fix", "commit", "reject"]:
        d = state["decision"]
        if not d["authorized"]:
            return "reject"
        if d["corrections"]:
            return "human_fix"
        return "commit" if d["approved"] else "reject"

    def human_fix(state: ImportState, config: RunnableConfig) -> ImportState:
        d = state["decision"]
        lines = [BomLine(**ln) for ln in state["lines"]]
        by_row = {ln.row: ln for ln in lines}
        fixes = [Fix.model_validate({"reason": f"corrected by {d['by']}"} | c) for c in d["corrections"]]
        fixes = [f for f in fixes if f.row in by_row and f.field in FIXABLE_FIELDS]
        records = [f.model_dump() | {"old_value": getattr(by_row[f.row], f.field), "round": state["fix_round"],
                                     "source": "human", "by": d["by"]} for f in fixes]
        store.audit(_import_id(config), "corrected", actor=d["by"], corrections=[f.model_dump() for f in fixes])
        return {"lines": [ln.model_dump() for ln in apply_fixes(lines, fixes)], "applied_fixes": records,
                "log": [f"{len(fixes)} correction(s) from {d['by']}; re-validating"]}

    def commit(state: ImportState, config: RunnableConfig) -> ImportState:
        import_id = _import_id(config)
        d = state["decision"]
        bad_rows = {i["row"] for i in state["issues"]}
        ready = _ready_lines(state, set(d["exclude_rows"]))
        changes = erp.preview_changes(ready)
        to_write = [{k: ln[k] for k in WRITE_FIELDS} for ln in ready]
        snapshot = erp.snapshot(to_write)  # taken before writing, so the import can be rolled back
        written = erp.upsert_bom_lines(to_write)

        # Learn only from what a human approved and what actually landed in the ERP. Rule fixes are not
        # stored (rules re-derive them, and e.g. "G -> KG" is only right together with a quantity conversion);
        # a unit is only learned when the old spelling was not a valid unit at all.
        written_rows = {ln["row"] for ln in ready}
        learned: list[dict] = []
        for f in state.get("applied_fixes", []):
            if f["source"] not in LEARN_FROM or f["row"] not in written_rows or f.get("old_value") in (None, ""):
                continue
            if f["field"] == "unit" and f["old_value"] in ALLOWED_UNITS:
                continue
            if f["field"] in LEARNABLE_FIELDS:
                item = {"field": f["field"], "wrong": str(f["old_value"]), "right": f["new_value"].strip().upper()}
                if store.learn_correction(item["field"], item["wrong"], item["right"], f["source"]):
                    learned.append(item)
        store.save_commit(import_id, snapshot, learned)
        for field, src in state.get("column_map_sources", {}).items():
            if src == "llm":
                store.learn_header(state["column_map"][field], field)

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        output_dir.mkdir(parents=True, exist_ok=True)
        csv_path = output_dir / f"erp_import_{stamp}_{import_id[:8]}.csv"
        with csv_path.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(WRITE_FIELDS), extrasaction="ignore")
            w.writeheader()
            w.writerows(ready)
        result = {"status": "committed", "rows_written": written, "rows_skipped": sorted(bad_rows),
                  "rows_excluded": sorted(d["exclude_rows"]), "approved_by": d["by"],
                  "changes": {"new": len(changes["new"]), "updated": len(changes["updated"]),
                              "unchanged": changes["unchanged"], "impacted_parents": changes["impacted_parents"]},
                  "learned_corrections": len(learned), "export_csv": str(csv_path)}
        report_path = output_dir / f"report_{stamp}_{import_id[:8]}.json"
        report_path.write_text(json.dumps({
            "import_id": import_id, "file_sha256": state["file_sha256"], "result": result, "decision": d,
            "changes": changes, "issues": state["issues"],
            "warnings": state["review_summary"].get("warnings", []), "fixes": state.get("applied_fixes", []),
            "rejected_fixes": state.get("rejected_fixes", []), "column_map": state["column_map"],
            "column_map_sources": state.get("column_map_sources", {}), "llm_usage": state.get("llm_usage", []),
            "log": state.get("log", []),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        result["report"] = str(report_path)
        store.audit(import_id, "committed", actor=d["by"], file_sha256=state["file_sha256"], rows_written=written,
                    rows_skipped=sorted(bad_rows), rows_excluded=d["exclude_rows"], report=str(report_path))
        return {"result": result, "log": [f"committed {written} line(s), learned {len(learned)} correction(s)"]}

    def reject(state: ImportState, config: RunnableConfig) -> ImportState:
        d = state["decision"]
        reason = "rejected by reviewer" if d["authorized"] else f"'{d['by']}' is not an authorised approver"
        store.audit(_import_id(config), "rejected", actor=d["by"], reason=reason, comment=d.get("comment"))
        return {"result": {"status": "rejected", "rows_written": 0, "reason": reason}, "log": [reason]}

    g = StateGraph(ImportState)
    for name, fn in [("load", load), ("map_columns", map_columns), ("fail", fail), ("validate", validate_node),
                     ("fix", fix), ("summarize", summarize), ("review", review), ("human_fix", human_fix),
                     ("commit", commit), ("reject", reject)]:
        g.add_node(name, fn)
    g.add_edge(START, "load")
    g.add_edge("load", "map_columns")
    g.add_conditional_edges("map_columns", route_after_map)
    g.add_conditional_edges("validate", route_after_validate)
    g.add_edge("fix", "validate")
    g.add_edge("summarize", "review")
    g.add_conditional_edges("review", route_after_review)
    g.add_edge("human_fix", "validate")
    for n in ("fail", "commit", "reject"):
        g.add_edge(n, END)
    return g.compile(checkpointer=checkpointer or store.checkpointer())
