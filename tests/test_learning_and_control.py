"""Learning from approved work, human corrections, authorisation, guardrails and durable state."""

import pandas as pd
from conftest import FakeLLM, tool_call
from langgraph.types import Command

from erp_agent import MockERP, build_graph
from erp_agent.store import AgentStore


def cfg(thread="t"):
    return {"configurable": {"thread_id": thread}}


def test_human_correction_is_revalidated_then_learned_and_reused(erp, sample_file, tmp_path):
    store = AgentStore(":memory:")
    g = build_graph(erp, llm=None, output_dir=tmp_path, store=store)

    paused = g.invoke({"file_path": sample_file}, cfg("a"))
    assert 9 in paused["__interrupt__"][0].value["rows_blocked"]

    # Reviewer fixes row 9 instead of just approving; the import is validated and reviewed again.
    again = g.invoke(Command(resume={"by": "ayse", "corrections": [
        {"row": 9, "field": "component_code", "new_value": "mt-1009"}]}), cfg("a"))
    review = again["__interrupt__"][0].value
    assert 9 not in review["rows_blocked"] and review["rows_ready"] == 10
    assert any(f["source"] == "human" and f["old_value"] == "XX-9999" for f in review["applied_fixes"])

    done = g.invoke(Command(resume={"approved": True, "by": "ayse"}), cfg("a"))
    assert done["result"]["rows_written"] == 10
    assert store.recall_correction("component_code", "XX-9999")["right_value"] == "MT-1009"

    # A new file with the same legacy code: fixed from memory, no LLM needed.
    path = tmp_path / "next.xlsx"
    pd.DataFrame({"Ana Ürün": ["KL-2100"], "Bileşen": ["XX-9999"], "Miktar": [1], "Birim": ["AD"]}).to_excel(path, index=False)
    out = g.invoke({"file_path": str(path), "auto_approve": True}, cfg("b"))
    assert out["result"]["rows_written"] == 1
    assert [f["source"] for f in out["applied_fixes"]] == ["memory"]


def test_rule_fixes_are_not_memorised(erp, sample_file, tmp_path):
    store = AgentStore(":memory:")
    build_graph(erp, llm=None, output_dir=tmp_path, store=store).invoke(
        {"file_path": sample_file, "auto_approve": True}, cfg())
    # "G -> KG" is only right together with a quantity conversion, so it must not become a memory.
    assert store.corrections() == []


def test_unauthorised_reviewer_cannot_approve(erp, sample_file, tmp_path):
    store = AgentStore(":memory:")
    g = build_graph(erp, llm=None, output_dir=tmp_path, store=store, approvers={"ayse"})
    g.invoke({"file_path": sample_file}, cfg())
    out = g.invoke(Command(resume={"approved": True, "by": "mehmet"}), cfg())
    assert out["result"]["status"] == "rejected" and "not an authorised" in out["result"]["reason"]
    assert erp.bom_lines() == []
    assert [e["event"] for e in store.audit_trail("t")][-1] == "rejected"


def test_llm_cannot_touch_rows_without_issues(erp, sample_file, tmp_path):
    llm = FakeLLM(responses=[tool_call("submit_fixes", {"fixes": [
        {"row": 2, "field": "component_code", "new_value": "MT-1002", "reason": "sneaky change of a valid row"},
    ]})])
    out = build_graph(erp, llm=llm, output_dir=tmp_path).invoke(
        {"file_path": sample_file, "auto_approve": True, "max_fix_rounds": 1}, cfg())
    assert out["rejected_fixes"][0]["row"] == 2
    assert next(ln for ln in out["lines"] if ln["row"] == 2)["component_code"] == "MT-1001"


def test_exclude_rows_and_change_preview(erp, sample_file, tmp_path):
    g = build_graph(erp, llm=None, output_dir=tmp_path)
    g.invoke({"file_path": sample_file, "auto_approve": True}, cfg("first"))

    paused = g.invoke({"file_path": sample_file}, cfg("second"))
    review = paused["__interrupt__"][0].value
    assert review["previously_committed"]["import_id"] == "first"  # same bytes imported before
    assert review["changes"]["new"] == [] and review["changes"]["unchanged"] == 9

    done = g.invoke(Command(resume={"approved": True, "by": "ayse", "exclude_rows": [2]}), cfg("second"))
    assert done["result"]["rows_written"] == 8 and done["result"]["rows_excluded"] == [2]


def test_where_used_and_explosion(erp):
    erp.upsert_bom_lines([
        {"parent_code": "SG-5000", "component_code": "KL-2000", "quantity": 2, "unit": "AD"},
        {"parent_code": "KL-2000", "component_code": "MT-1003", "quantity": 2.5, "unit": "M"},
    ])
    assert erp.where_used("MT-1003") == ["KL-2000", "SG-5000"]
    leaf = next(r for r in erp.explode("SG-5000") if r["component_code"] == "MT-1003")
    assert leaf["level"] == 2 and leaf["total_quantity"] == 5.0
    preview = erp.preview_changes([{"parent_code": "KL-2000", "component_code": "MT-1003", "quantity": 3, "unit": "M"}])
    assert preview["updated"][0]["old"]["quantity"] == 2.5 and preview["impacted_parents"] == ["SG-5000"]


def test_pending_review_survives_restart(sample_file, tmp_path):
    state_db, erp_db = tmp_path / "state.db", tmp_path / "erp.db"
    g1 = build_graph(MockERP(erp_db), None, tmp_path, store=AgentStore(state_db))
    g1.invoke({"file_path": sample_file}, cfg("pending"))

    # New process: fresh objects pointing at the same files.
    g2 = build_graph(MockERP(erp_db), None, tmp_path, store=AgentStore(state_db))
    assert g2.get_state(cfg("pending")).next == ("review",)
    done = g2.invoke(Command(resume={"approved": True, "by": "ayse"}), cfg("pending"))
    assert done["result"]["rows_written"] == 9


def test_llm_usage_is_recorded_for_mapping(erp, tmp_path):
    path = tmp_path / "odd.xlsx"
    pd.DataFrame({"Üst Seviye": ["KL-2000"], "Parça No": ["MT-1001"], "Kaç tane": [1], "Birim": ["AD"]}).to_excel(path, index=False)
    store = AgentStore(":memory:")
    llm = FakeLLM(structured={"mapping": {"parent_code": "Üst Seviye", "component_code": "Parça No", "quantity": "Kaç tane"}})
    g = build_graph(erp, llm=llm, output_dir=tmp_path, store=store)
    out = g.invoke({"file_path": str(path), "auto_approve": True}, cfg("a"))
    assert out["llm_usage"][0] | {"model": None} == {"task": "mapping", "model": None, "calls": 1,
                                                     "input_tokens": 120, "output_tokens": 30}
    # Approved LLM header mapping is remembered: the next file needs no model call.
    calls = len(llm.calls)
    out2 = g.invoke({"file_path": str(path), "auto_approve": True}, cfg("b"))
    assert len(llm.calls) == calls and out2["column_map_sources"]["quantity"] == "memory"


def test_valid_but_wrong_code_from_llm_is_flagged_for_review(erp, tmp_path):
    path = tmp_path / "remote.xlsx"
    pd.DataFrame({"Ana Ürün": ["KL-2000", "KL-2000"], "Bileşen": ["KUM-1", "KUM-2"], "Miktar": [1, 1],
                  "Birim": ["AD", "AD"], "Açıklama": ["Kumanda", "Kumanda"]}).to_excel(path, index=False)
    llm = FakeLLM(responses=[tool_call("submit_fixes", {"fixes": [
        {"row": 2, "field": "component_code", "new_value": "MT-1009", "reason": "Kumanda"},
        {"row": 3, "field": "component_code", "new_value": "MT-1001", "reason": "plausible but wrong part"},
    ]})])
    paused = build_graph(erp, llm=llm, output_dir=tmp_path).invoke(
        {"file_path": str(path), "max_fix_rounds": 1}, cfg())
    review = paused["__interrupt__"][0].value
    # Both codes exist, so validation passes; only the description check catches the compressor.
    assert review["rows_blocked"] == []
    assert [w["row"] for w in review["warnings"]] == [3]
