"""Command line: python -m erp_agent.cli data/sample_bom.xlsx [--auto-approve] [--db erp.db] [--state agent_state.db]
               python -m erp_agent.cli --rollback <import_id>

At the review prompt:  y = write ready rows,  n = reject,
                       x 4,7 = write but leave rows 4 and 7 out,
                       c 9 component_code MT-1009 = correct a value (re-validated, then reviewed again)
"""

from __future__ import annotations

import argparse
import getpass
import json
import uuid

from langgraph.types import Command

from . import MockERP, build_graph, get_llm
from .llm import model_for
from .rollback import RollbackError, rollback_import
from .store import AgentStore


def print_review(s: dict) -> None:
    print(f"\nReady: {s['rows_ready']}/{s['rows_total']} rows")
    if s.get("previously_committed"):
        p = s["previously_committed"]
        print(f"  WARNING: this exact file was already committed ({p['ts']}, import {p['import_id'][:8]})")
    for f in s["applied_fixes"]:
        print(f"  fixed  row {f['row']:>3} {f['field']}: {f.get('old_value')} -> {f['new_value']}"
              f"  [{f['source']}] ({f['reason']})")
    for f in s.get("rejected_fixes", []):
        print(f"  refused row {f['row']:>3} {f['field']} -> {f['new_value']}  ({f['why']})")
    for i in s["open_issues"]:
        print(f"  BLOCK  row {i['row']:>3} {i['field']}: {i['message']}")
    for w in s.get("warnings", []):
        print(f"  CHECK  row {w['row']:>3} {w['field']}: {w['message']}")
    c = s["changes"]
    print(f"\nERP impact: {len(c['new'])} new, {len(c['updated'])} updated, {c['unchanged']} unchanged")
    for u in c["updated"]:
        print(f"  update {u['parent_code']} / {u['component_code']}: {u['old']} -> {u['new']}")
    if c["impacted_parents"]:
        print(f"  also affects (where-used): {', '.join(c['impacted_parents'])}")
    for u in s.get("llm_usage", []):
        print(f"  LLM {u['task']}: {u.get('model')} {u.get('calls', 0)} call(s), "
              f"{u.get('input_tokens', 0)} in / {u.get('output_tokens', 0)} out tokens")


def ask(user: str) -> dict:
    answer = input("\n[y]es / [n]o / x <rows> / c <row> <field> <value>: ").strip()
    cmd, _, rest = answer.partition(" ")
    cmd = cmd.lower()
    if cmd == "x":
        return {"approved": True, "by": user, "exclude_rows": [int(r) for r in rest.replace(",", " ").split()]}
    if cmd == "c":
        row, field, value = rest.split(maxsplit=2)
        return {"by": user, "corrections": [{"row": int(row), "field": field, "new_value": value}]}
    return {"approved": cmd == "y", "by": user}


def main() -> None:
    p = argparse.ArgumentParser(description="Import a BOM spreadsheet into the ERP with an AI agent.")
    p.add_argument("file", nargs="?")
    p.add_argument("--rollback", metavar="IMPORT_ID", help="undo a committed import instead of importing")
    p.add_argument("--db", default="erp.db", help="SQLite file used as the ERP stand-in")
    p.add_argument("--state", default="agent_state.db", help="learned memory, audit log and checkpoints")
    p.add_argument("--out", default="output")
    p.add_argument("--auto-approve", action="store_true")
    p.add_argument("--max-fix-rounds", type=int, default=2)
    args = p.parse_args()
    user = getpass.getuser()

    if args.rollback:
        try:
            out = rollback_import(MockERP(args.db), AgentStore(args.state), args.rollback, user)
        except RollbackError as e:
            out = {"status": "refused", "reason": e.message, "conflicts": e.conflicts}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return
    if not args.file:
        p.error("a spreadsheet file is required (or use --rollback)")

    llm = get_llm("repair")
    if llm:
        print(f"LLM: repair={model_for('repair')}, mapping={model_for('mapping')}")
    else:
        print("LLM: off (rules only; set ANTHROPIC_API_KEY to enable)")
    graph = build_graph(MockERP(args.db), llm, args.out, mapping_llm=get_llm("mapping"), store=AgentStore(args.state))
    cfg = {"configurable": {"thread_id": str(uuid.uuid4())}}

    state = graph.invoke({"file_path": args.file, "auto_approve": args.auto_approve,
                          "max_fix_rounds": args.max_fix_rounds}, cfg)
    while "__interrupt__" in state:
        print_review(state["__interrupt__"][0].value)
        state = graph.invoke(Command(resume=ask(user)), cfg)

    print("\n" + json.dumps(state["result"], ensure_ascii=False, indent=2))
    if state["result"]["status"] == "committed":
        print(f"\nTo undo: python -m erp_agent.cli --rollback {cfg['configurable']['thread_id']}")


if __name__ == "__main__":
    main()
