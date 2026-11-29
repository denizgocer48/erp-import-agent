"""REST API. Upload starts an import and stops at human review; a decision resumes it.

    uvicorn erp_agent.api:app --reload

Imports waiting for review are checkpointed in ERP_AGENT_STATE, so they survive a restart.
Set ERP_APPROVERS (comma separated) to restrict who may approve or correct an import.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import uuid

from fastapi import FastAPI, HTTPException, UploadFile
from langgraph.types import Command
from pydantic import BaseModel, Field

from . import MockERP, build_graph, get_llm
from .rollback import RollbackError, rollback_import
from .store import AgentStore


def _approvers() -> set[str] | None:
    raw = os.getenv("ERP_APPROVERS", "").strip()
    return {a.strip() for a in raw.split(",") if a.strip()} or None


app = FastAPI(title="ERP Import Agent")
erp = MockERP(os.getenv("ERP_DB", "erp.db"))
store = AgentStore(os.getenv("ERP_AGENT_STATE", "agent_state.db"))
approvers = _approvers()
graph = build_graph(erp, get_llm("repair"), os.getenv("ERP_OUTPUT", "output"),
                    mapping_llm=get_llm("mapping"), store=store, approvers=approvers)


class Correction(BaseModel):
    row: int
    field: str
    new_value: str
    reason: str | None = None


class Decision(BaseModel):
    approved: bool = False
    by: str = "api"
    exclude_rows: list[int] = Field(default_factory=list, description="ready rows the reviewer does not want written")
    corrections: list[Correction] = Field(default_factory=list,
                                          description="manual fixes; the import is re-validated and reviewed again")
    comment: str | None = None


def _cfg(import_id: str) -> dict:
    return {"configurable": {"thread_id": import_id}}


def _respond(import_id: str, state: dict) -> dict:
    if "__interrupt__" in state:
        return {"import_id": import_id, "status": "awaiting_review", "review": state["__interrupt__"][0].value}
    return {"import_id": import_id, **state["result"]}


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "llm": bool(os.getenv("ANTHROPIC_API_KEY")), "approval_restricted": bool(approvers)}


@app.post("/imports")
async def start_import(file: UploadFile) -> dict:
    import_id = str(uuid.uuid4())
    suffix = os.path.splitext(file.filename or "")[1] or ".xlsx"
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        shutil.copyfileobj(file.file, tmp)
    return _respond(import_id, graph.invoke({"file_path": tmp.name}, _cfg(import_id)))


@app.get("/imports/{import_id}")
def get_import(import_id: str) -> dict:
    snapshot = graph.get_state(_cfg(import_id))
    if not snapshot.values:
        raise HTTPException(404, "unknown import id")
    if snapshot.next and "review" in snapshot.next:
        return {"import_id": import_id, "status": "awaiting_review", "review": snapshot.values.get("review_summary")}
    return {"import_id": import_id, **snapshot.values.get("result", {"status": "running"})}


@app.post("/imports/{import_id}/decision")
def decide(import_id: str, decision: Decision) -> dict:
    snapshot = graph.get_state(_cfg(import_id))
    if not snapshot.next or "review" not in snapshot.next:
        raise HTTPException(404, "no import waiting for review with this id")
    if approvers is not None and decision.by not in approvers:
        # Refuse before resuming, so the import stays open for an authorised reviewer.
        store.audit(import_id, "unauthorized_decision", actor=decision.by)
        raise HTTPException(403, f"'{decision.by}' is not an authorised approver")
    state = graph.invoke(Command(resume=decision.model_dump()), _cfg(import_id))
    return _respond(import_id, state)


class Actor(BaseModel):
    by: str = "api"


@app.post("/imports/{import_id}/rollback")
def rollback(import_id: str, actor: Actor) -> dict:
    """Undo a committed import: new lines removed, updated lines restored, its learned corrections forgotten.
    Refuses with 409 (and changes nothing) if any of its lines were modified after the import."""
    try:
        return rollback_import(erp, store, import_id, actor.by, approvers)
    except RollbackError as e:
        raise HTTPException(e.status, {"message": e.message, "conflicts": e.conflicts}) from e


@app.get("/imports/{import_id}/audit")
def audit(import_id: str) -> list[dict]:
    return store.audit_trail(import_id)


@app.get("/memory/corrections")
def learned_corrections() -> list[dict]:
    return store.corrections()


@app.get("/bom/{parent_code}")
def bom(parent_code: str) -> list[dict]:
    return erp.bom_lines(parent_code.upper())


@app.get("/bom/{parent_code}/explode")
def explode(parent_code: str) -> list[dict]:
    return erp.explode(parent_code.upper())


@app.get("/where-used/{code}")
def where_used(code: str) -> list[str]:
    return erp.where_used(code.upper())
