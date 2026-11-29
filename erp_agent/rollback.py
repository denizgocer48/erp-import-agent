"""Rolling back a committed import.

Approval is a human judgement, and humans notice mistakes after the fact. Every commit stores what the
touched BOM lines looked like before, so it can be undone: new lines are removed, updated lines get their
old values back, and the corrections the import taught the memory are forgotten again.

Rollback is all or nothing and refuses to overwrite newer data: if any line was changed after the import,
nothing is touched and the conflicts are reported.
"""

from __future__ import annotations

from .erp import MockERP
from .store import AgentStore


class RollbackError(Exception):
    def __init__(self, status: int, message: str, conflicts: list[dict] | None = None) -> None:
        super().__init__(message)
        self.status, self.message, self.conflicts = status, message, conflicts or []


def rollback_import(erp: MockERP, store: AgentStore, import_id: str, by: str,
                    approvers: set[str] | None = None) -> dict:
    if approvers is not None and by not in approvers:
        store.audit(import_id, "unauthorized_rollback", actor=by)
        raise RollbackError(403, f"'{by}' is not an authorised approver")
    commit = store.get_commit(import_id)
    if commit is None:
        raise RollbackError(404, "no committed import with this id")
    if commit["rolled_back_at"]:
        raise RollbackError(409, f"already rolled back at {commit['rolled_back_at']} by {commit['rolled_back_by']}")

    outcome = erp.restore(commit["snapshot"])
    if outcome["conflicts"]:
        store.audit(import_id, "rollback_refused", actor=by, conflicts=outcome["conflicts"])
        raise RollbackError(409, "lines were changed after this import; nothing was rolled back", outcome["conflicts"])

    for item in commit["learned"]:
        store.forget_correction(item["field"], item["wrong"], item["right"])
    store.mark_rolled_back(import_id, by)
    store.audit(import_id, "rolled_back", actor=by, lines_restored=outcome["restored"],
                corrections_forgotten=len(commit["learned"]))
    return {"import_id": import_id, "status": "rolled_back", "lines_restored": outcome["restored"],
            "corrections_forgotten": len(commit["learned"]), "by": by}
