import pandas as pd
from conftest import FakeLLM, tool_call
from langgraph.types import Command

from erp_agent import build_graph


def run(graph, inputs, thread="t"):
    return graph.invoke(inputs, {"configurable": {"thread_id": thread}})


def test_rules_only_run_fixes_what_is_certain(erp, sample_file, tmp_path):
    g = build_graph(erp, llm=None, output_dir=tmp_path)
    out = run(g, {"file_path": sample_file, "auto_approve": True})

    assert out["result"]["status"] == "committed"
    assert out["result"]["rows_skipped"] == [8, 9, 10]  # zero qty, unknown code, duplicate
    assert out["result"]["rows_written"] == 9
    fixed = {(f["row"], f["field"], f["new_value"]) for f in out["applied_fixes"]}
    assert (4, "component_code", "MT-1003") in fixed  # typo
    assert (5, "quantity", "0.85") in fixed and (5, "unit", "KG") in fixed  # 850 g -> 0.85 kg
    assert {ln["component_code"] for ln in erp.bom_lines("KL-2000")} >= {"MT-1003", "MT-1005"}


def test_human_review_pauses_and_reject_writes_nothing(erp, sample_file, tmp_path):
    g = build_graph(erp, llm=None, output_dir=tmp_path)
    paused = run(g, {"file_path": sample_file})
    review = paused["__interrupt__"][0].value
    assert review["rows_ready"] == 9 and review["rows_blocked"] == [8, 9, 10]
    assert erp.bom_lines() == []  # nothing written before approval

    done = g.invoke(Command(resume={"approved": False}), {"configurable": {"thread_id": "t"}})
    assert done["result"]["status"] == "rejected"
    assert erp.bom_lines() == []


def test_llm_agent_uses_tools_and_its_fix_is_revalidated(erp, sample_file, tmp_path):
    llm = FakeLLM(responses=[
        tool_call("search_materials", {"query": "kumanda"}, "a"),
        tool_call("submit_fixes", {"fixes": [
            {"row": 9, "field": "component_code", "new_value": "MT-1009", "reason": "matches 'Kumanda'"},
            {"row": 8, "field": "component_code", "new_value": "MADE-UP-1", "reason": "hallucinated"},
        ]}, "b"),
    ])
    g = build_graph(erp, llm=llm, output_dir=tmp_path)
    out = run(g, {"file_path": sample_file, "auto_approve": True, "max_fix_rounds": 1})

    assert "search_materials" in llm.tool_names
    # The tool result was fed back to the model before it submitted.
    assert any(getattr(m, "type", "") == "tool" for m in llm.calls[-1])
    # Good fix accepted; the invented code fails validation and the row stays blocked.
    assert 9 not in out["result"]["rows_skipped"]
    assert 8 in out["result"]["rows_skipped"]


def test_llm_maps_unfamiliar_headers(erp, tmp_path):
    path = tmp_path / "odd.xlsx"
    pd.DataFrame({"Üst Seviye": ["KL-2000"], "Parça No": ["MT-1001"], "Kaç tane": [1], "Birim": ["AD"]}).to_excel(path, index=False)
    llm = FakeLLM(structured={"mapping": {"parent_code": "Üst Seviye", "component_code": "Parça No",
                                          "quantity": "Kaç tane", "unit": "NOT A HEADER"}})
    out = run(build_graph(erp, llm=llm, output_dir=tmp_path), {"file_path": str(path), "auto_approve": True})
    assert out["column_map"]["quantity"] == "Kaç tane"
    assert out["column_map"]["unit"] == "Birim"  # rule-based wins; bogus LLM header ignored
    assert out["result"]["rows_written"] == 1


def test_missing_required_column_stops_cleanly(erp, tmp_path):
    path = tmp_path / "bad.xlsx"
    pd.DataFrame({"Bileşen": ["MT-1001"], "Miktar": [1]}).to_excel(path, index=False)
    out = run(build_graph(erp, llm=None, output_dir=tmp_path), {"file_path": str(path)})
    assert out["result"]["status"] == "failed"
    assert "parent_code" in out["result"]["reason"]
