import importlib

from fastapi.testclient import TestClient


def test_upload_review_approve(monkeypatch, tmp_path, sample_file):
    monkeypatch.setenv("ERP_DB", str(tmp_path / "erp.db"))
    monkeypatch.setenv("ERP_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("ERP_AGENT_STATE", str(tmp_path / "state.db"))
    monkeypatch.setenv("ERP_APPROVERS", "deniz,ayse")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    import erp_agent.api as api

    api = importlib.reload(api)
    client = TestClient(api.app)

    with open(sample_file, "rb") as fh:
        r = client.post("/imports", files={"file": ("bom.xlsx", fh)})
    body = r.json()
    assert r.status_code == 200 and body["status"] == "awaiting_review"
    assert body["review"]["rows_ready"] == 9

    import_id = body["import_id"]
    assert client.get(f"/imports/{import_id}").json()["status"] == "awaiting_review"

    # Not on the approver list: refused, and the import stays open.
    r = client.post(f"/imports/{import_id}/decision", json={"approved": True, "by": "intruder"})
    assert r.status_code == 403
    assert client.get(f"/imports/{import_id}").json()["status"] == "awaiting_review"

    r = client.post(f"/imports/{import_id}/decision", json={"approved": True, "by": "deniz"})
    assert r.json()["status"] == "committed" and r.json()["approved_by"] == "deniz"
    assert len(client.get("/bom/kl-2000").json()) == 6
    events = [e["event"] for e in client.get(f"/imports/{import_id}/audit").json()]
    assert events == ["started", "review_requested", "unauthorized_decision", "committed"]
    assert client.get("/where-used/mt-1003").json() == ["KL-2000"]

    assert client.post(f"/imports/{import_id}/rollback", json={"by": "intruder"}).status_code == 403
    r = client.post(f"/imports/{import_id}/rollback", json={"by": "ayse"})
    assert r.json()["status"] == "rolled_back" and client.get("/bom/kl-2000").json() == []
    assert client.post(f"/imports/{import_id}/rollback", json={"by": "ayse"}).status_code == 409

    assert client.post("/imports/unknown/decision", json={"approved": True}).status_code == 404
