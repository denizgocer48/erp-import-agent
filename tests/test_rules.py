from erp_agent.mapping import rule_based_map
from erp_agent.schema import BomLine
from erp_agent.validation import normalize_unit, to_number, validate


def codes(issues):
    return {(i.row, i.code) for i in issues}


def test_turkish_headers_map_without_llm():
    m = rule_based_map(["Ana Ürün", "Bileşen", "Miktar", "Ölçü Birimi", "Açıklama"])
    assert m == {"parent_code": "Ana Ürün", "component_code": "Bileşen", "quantity": "Miktar",
                 "unit": "Ölçü Birimi", "description": "Açıklama"}


def test_unit_and_number_normalisation():
    assert normalize_unit("adet") == "AD"
    assert normalize_unit(" Pcs ") == "AD"
    assert normalize_unit("gr") == "G"
    assert to_number("2,5") == 2.5
    assert to_number("abc") is None


def test_validation_catches_each_problem(erp):
    lines = [
        BomLine(row=2, parent_code="KL-2000", component_code="MT-1001", quantity=1, unit="AD"),
        BomLine(row=3, parent_code="KL-2000", component_code="XX-1", quantity=1, unit="AD"),
        BomLine(row=4, parent_code="KL-2000", component_code="MT-1002", quantity=0, unit="AD"),
        BomLine(row=5, parent_code="KL-2000", component_code="MT-1001", quantity=1, unit="AD"),
        BomLine(row=6, parent_code="KL-2000", component_code="MT-1005", quantity=900, unit="G"),
        BomLine(row=7, parent_code="KL-2000", component_code=None, quantity=1, unit="AD"),
    ]
    got = codes(validate(lines, erp))
    assert {(3, "UNKNOWN_MATERIAL"), (4, "NON_POSITIVE"), (5, "DUPLICATE"),
            (6, "UNIT_MISMATCH"), (7, "MISSING")} <= got
    assert not any(r == 2 for r, _ in got)


def test_cycle_against_existing_erp_structure(erp):
    erp.upsert_bom_lines([{"parent_code": "KL-2000", "component_code": "SG-5000", "quantity": 1, "unit": "AD"}])
    lines = [BomLine(row=2, parent_code="SG-5000", component_code="KL-2000", quantity=1, unit="AD")]
    assert (2, "CYCLE") in codes(validate(lines, erp))


def test_turkish_windows_csv_is_read_like_excel(erp, tmp_path):
    from erp_agent import build_graph

    path = tmp_path / "export.csv"
    path.write_bytes("Ana Ürün;Bileşen;Miktar;Ölçü Birimi\nKL-2000;MT-1003;2,5;mt\n".encode("cp1254"))
    out = build_graph(erp, None, tmp_path).invoke({"file_path": str(path), "auto_approve": True},
                                                  {"configurable": {"thread_id": "csv"}})
    assert out["result"]["rows_written"] == 1
    assert erp.bom_lines("KL-2000")[0]["quantity"] == 2.5
