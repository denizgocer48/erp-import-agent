"""Undoing a committed import."""

import pandas as pd
import pytest
from langgraph.types import Command

from erp_agent import build_graph
from erp_agent.rollback import RollbackError, rollback_import
from erp_agent.store import AgentStore


def cfg(thread):
    return {"configurable": {"thread_id": thread}}


def one_line_file(tmp_path, name, component, qty):
    path = tmp_path / f"{name}.xlsx"
    pd.DataFrame({"Ana Ürün": ["KL-2000"], "Bileşen": [component], "Miktar": [qty], "Birim": ["AD"]}).to_excel(path, index=False)
    return str(path)


def test_rollback_removes_new_lines_and_restores_updated_ones(erp, tmp_path):
    store = AgentStore(":memory:")
    erp.upsert_bom_lines([{"parent_code": "KL-2000", "component_code": "MT-1001", "quantity": 1, "unit": "AD"}])
    g = build_graph(erp, None, tmp_path, store=store)
    path = tmp_path / "two.xlsx"
    pd.DataFrame({"Ana Ürün": ["KL-2000", "KL-2000"], "Bileşen": ["MT-1001", "MT-1002"],
                  "Miktar": [3, 1], "Birim": ["AD", "AD"]}).to_excel(path, index=False)
    g.invoke({"file_path": str(path), "auto_approve": True}, cfg("imp"))
    assert {ln["component_code"]: ln["quantity"] for ln in erp.bom_lines()} == {"MT-1001": 3, "MT-1002": 1}

    out = rollback_import(erp, store, "imp", "ayse")
    assert out["lines_restored"] == 2
    # Back to exactly how it was: the pre-existing line has its old quantity, the new line is gone.
    assert [(ln["component_code"], ln["quantity"]) for ln in erp.bom_lines()] == [("MT-1001", 1)]
    assert store.audit_trail("imp")[-1]["event"] == "rolled_back"

    with pytest.raises(RollbackError) as again:
        rollback_import(erp, store, "imp", "ayse")
    assert again.value.status == 409


def test_rollback_refuses_to_overwrite_newer_changes(erp, tmp_path):
    store = AgentStore(":memory:")
    g = build_graph(erp, None, tmp_path, store=store)
    g.invoke({"file_path": one_line_file(tmp_path, "a", "MT-1001", 2), "auto_approve": True}, cfg("first"))
    g.invoke({"file_path": one_line_file(tmp_path, "b", "MT-1001", 5), "auto_approve": True}, cfg("second"))

    with pytest.raises(RollbackError) as refused:
        rollback_import(erp, store, "first", "ayse")
    assert refused.value.status == 409 and refused.value.conflicts[0]["found"]["quantity"] == 5
    assert erp.bom_lines()[0]["quantity"] == 5  # untouched

    # Undoing in reverse order works.
    rollback_import(erp, store, "second", "ayse")
    rollback_import(erp, store, "first", "ayse")
    assert erp.bom_lines() == []


def test_rollback_forgets_what_the_import_taught(erp, sample_file, tmp_path):
    store = AgentStore(":memory:")
    g = build_graph(erp, None, tmp_path, store=store)
    g.invoke({"file_path": sample_file}, cfg("imp"))
    g.invoke(Command(resume={"by": "ayse", "corrections": [
        {"row": 9, "field": "component_code", "new_value": "MT-1009"}]}), cfg("imp"))
    g.invoke(Command(resume={"approved": True, "by": "ayse"}), cfg("imp"))
    assert store.recall_correction("component_code", "XX-9999") is not None

    rollback_import(erp, store, "imp", "ayse")
    assert store.recall_correction("component_code", "XX-9999") is None
    assert erp.bom_lines() == []


def test_rollback_needs_an_approver_and_a_known_import(erp, tmp_path):
    store = AgentStore(":memory:")
    g = build_graph(erp, None, tmp_path, store=store)
    g.invoke({"file_path": one_line_file(tmp_path, "a", "MT-1001", 2), "auto_approve": True}, cfg("imp"))
    with pytest.raises(RollbackError) as denied:
        rollback_import(erp, store, "imp", "mehmet", approvers={"ayse"})
    assert denied.value.status == 403 and len(erp.bom_lines()) == 1
    with pytest.raises(RollbackError) as missing:
        rollback_import(erp, store, "nope", "ayse")
    assert missing.value.status == 404
