"""Independent evaluation of the import agent on generated, labelled BOM files.

Each generated row knows its ground truth: either the exact line that should land in the ERP, or BLOCK
(it must never be written). An oracle reviewer plays the human: it corrects blocked rows it knows the answer
to, then approves. The run is split into two episodes over different files that share the same kind of
mistakes, so the second episode shows what the agent learned from the first.

    python scripts/evaluate.py                 # rules + memory only, free
    python scripts/evaluate.py --llm           # also use the LLM repair agent (calls the API, costs money)
    python scripts/evaluate.py --assert-safe   # exit 1 if anything wrong reached the ERP (used in CI)

Metrics per episode
    unsafe_writes      rows written with a wrong value, or written although they had to be blocked (must be 0)
    fixes_<source>     automatic fixes by source: rules, memory (learned), llm
    auto_correct       rows written correctly with no human touching them / rows that should be written
    human_corrections  values the reviewer had to type in
    missed             rows that should have been written but were not
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
import uuid
from pathlib import Path

import pandas as pd
from langgraph.types import Command

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from erp_agent import MockERP, build_graph, get_llm  # noqa: E402
from erp_agent.erp import SEED_MATERIALS  # noqa: E402
from erp_agent.store import AgentStore  # noqa: E402

BASE_UNIT = {code: unit for code, _, unit in SEED_MATERIALS}
PARENTS = ["KL-2000", "KL-2100", "SG-5000"]
COMPONENTS = [c for c in BASE_UNIT if c.startswith("MT-")]
# Codes from an old system that only a person (or memory of that person's answer) can translate.
LEGACY = {"ESK-0101": "MT-1001", "ESK-0102": "MT-1002", "ESK-0108": "MT-1008", "ESK-0111": "MT-1011"}
UNIT_SPELLINGS = {"AD": ["adet", "AD", "pcs", "ad"], "M": ["m", "mt", "metre"], "KG": ["kg", "kilo"]}
HEADER_SETS = [
    ["Ana Ürün", "Bileşen", "Miktar", "Birim", "Açıklama"],
    ["Parent", "Component", "Qty", "UoM", "Description"],
    ["Mamul Kodu", "Malzeme Kodu", "Kullanım Miktarı", "Ölçü Birimi", "Not"],
]
KINDS = ["clean"] * 6 + ["typo", "grams", "legacy", "zero", "unknown", "duplicate"]


def make_case(rng: random.Random, n_rows: int, legacy_pool: list[str]) -> tuple[pd.DataFrame, list]:
    parent = rng.choice(PARENTS)
    comps = [c for c in COMPONENTS if c in {v for v in LEGACY.values()} or rng.random() < 0.8]
    rng.shuffle(comps)
    rows, truth, used = [], [], []
    for comp in comps[:n_rows]:
        kind = rng.choice(KINDS)
        unit = BASE_UNIT[comp]
        qty = rng.choice([1, 2, 4]) if unit == "AD" else round(rng.uniform(0.5, 5), 2)
        expected = {"parent_code": parent, "component_code": comp, "quantity": float(qty), "unit": unit}
        code, q, u = comp, qty, rng.choice(UNIT_SPELLINGS.get(unit, [unit]))
        if kind == "typo":
            code = comp.replace("-", "")
        elif kind == "grams" and unit == "KG":
            q, u = int(qty * 1000), "gr"
        elif kind == "legacy":
            options = [k for k in legacy_pool if LEGACY[k] == comp]
            if options:
                code = options[0]
        elif kind == "zero":
            q, expected = 0, "BLOCK"
        elif kind == "unknown":
            code, expected = f"ZZ-{rng.randint(1000, 9999)}", "BLOCK"
        rows.append([parent, code, q, u, kind])
        truth.append(expected)
        used.append(len(rows) - 1)
        if kind == "duplicate" and expected != "BLOCK":
            rows.append([parent, comp, qty, unit, "duplicate"])
            truth.append("BLOCK")
    return pd.DataFrame(rows, columns=rng.choice(HEADER_SETS)), truth


def oracle(review: dict, truth_by_row: dict, already_corrected: set[int]) -> dict:
    """Correct what a knowledgeable person would correct, once, then approve."""
    corrections = []
    issue_rows = {i["row"] for i in review["open_issues"]}
    for row in sorted(issue_rows - already_corrected):
        t = truth_by_row[row]
        fields = {i["field"] for i in review["open_issues"] if i["row"] == row}
        if t != "BLOCK" and fields == {"component_code"}:
            corrections.append({"row": row, "field": "component_code", "new_value": t["component_code"]})
            already_corrected.add(row)
    if corrections:
        return {"by": "oracle", "corrections": corrections}
    return {"approved": True, "by": "oracle"}


def run_case(store: AgentStore, llm, df: pd.DataFrame, truth: list, workdir: Path) -> dict:
    path = workdir / f"{uuid.uuid4().hex[:8]}.xlsx"
    df.to_excel(path, index=False)
    erp = MockERP(":memory:")
    graph = build_graph(erp, llm, workdir / "out", mapping_llm=llm, store=store)
    cfg = {"configurable": {"thread_id": path.stem}}
    truth_by_row = {i + 2: t for i, t in enumerate(truth)}
    corrected: set[int] = set()

    state = graph.invoke({"file_path": str(path)}, cfg)
    while "__interrupt__" in state:
        state = graph.invoke(Command(resume=oracle(state["__interrupt__"][0].value, truth_by_row, corrected)), cfg)

    written = {(ln["parent_code"], ln["component_code"]): ln for ln in erp.bom_lines()}
    lines = {ln["row"]: ln for ln in state.get("lines", [])}
    skipped = set(state["result"].get("rows_skipped", []))
    m = {"rows": len(truth), "should_write": 0, "unsafe_writes": 0, "auto_correct": 0, "human_corrections": 0,
         "missed": 0, "llm_calls": sum(u.get("calls", 0) for u in state.get("llm_usage", []))}
    human_rows = {f["row"] for f in state.get("applied_fixes", []) if f["source"] == "human"}
    m["human_corrections"] = len(human_rows)
    for f in state.get("applied_fixes", []):
        key = f"fixes_{f['source']}"
        m[key] = m.get(key, 0) + 1
    for row, t in truth_by_row.items():
        ln = lines.get(row)
        was_written = ln is not None and row not in skipped and state["result"]["status"] == "committed"
        if t == "BLOCK":
            if was_written:
                m["unsafe_writes"] += 1
            continue
        m["should_write"] += 1
        if not was_written:
            m["missed"] += 1
            continue
        stored = written.get((ln["parent_code"], ln["component_code"]))
        ok = stored is not None and all(
            (abs(stored[k] - t[k]) < 1e-9) if k == "quantity" else stored[k] == t[k] for k in t)
        if not ok:
            m["unsafe_writes"] += 1
        elif row not in human_rows:
            m["auto_correct"] += 1
    return m


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--cases", type=int, default=10, help="files per episode")
    p.add_argument("--rows", type=int, default=10)
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--llm", action="store_true", help="use the LLM repair agent (needs ANTHROPIC_API_KEY)")
    p.add_argument("--assert-safe", action="store_true")
    p.add_argument("--json", help="write the metrics to this file")
    args = p.parse_args()

    rng = random.Random(args.seed)
    llm = get_llm("repair") if args.llm else None
    store = AgentStore(":memory:")  # learned memory carries over between episodes
    report = {}
    with tempfile.TemporaryDirectory() as tmp:
        for episode in ("episode_1", "episode_2"):
            totals: dict[str, int] = {}
            for _ in range(args.cases):
                df, truth = make_case(rng, args.rows, list(LEGACY))
                for k, v in run_case(store, llm, df, truth, Path(tmp)).items():
                    totals[k] = totals.get(k, 0) + v
            totals["auto_correct_rate"] = round(totals["auto_correct"] / max(totals["should_write"], 1), 3)
            report[episode] = totals

    report["learned_corrections"] = len(store.corrections())
    print(f"{'':20}{'episode 1':>12}{'episode 2':>12}")
    for key in ("rows", "should_write", "auto_correct", "auto_correct_rate", "human_corrections", "missed",
                "unsafe_writes", "fixes_rules", "fixes_memory", "fixes_llm", "llm_calls"):
        print(f"{key:20}{report['episode_1'].get(key, 0):>12}{report['episode_2'].get(key, 0):>12}")
    print(f"learned corrections: {report['learned_corrections']}")
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=2), encoding="utf-8")

    unsafe = report["episode_1"]["unsafe_writes"] + report["episode_2"]["unsafe_writes"]
    if args.assert_safe and unsafe:
        print(f"FAIL: {unsafe} unsafe write(s)")
        sys.exit(1)


if __name__ == "__main__":
    main()
