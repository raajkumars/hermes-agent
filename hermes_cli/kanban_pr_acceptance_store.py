"""Persist acceptance with the same ownership snapshot as the terminal write."""
from __future__ import annotations

from hermes_cli.kanban_db_connect import write_txn
from hermes_cli.kanban_pr_acceptance import (
    _PR,
    _REPO,
    _REVIEW_REF,
    collect_acceptance,
    collect_review_ref_acceptance,
)


def _snapshot(conn, task_id):
    row = conn.execute("SELECT current_run_id, status, completion_contract FROM tasks WHERE id=?", (task_id,)).fetchone()
    return tuple(row) if row else None


def prepare_acceptance(conn, task_id, expected_run_id, metadata):
    snapshot = _snapshot(conn, task_id)
    if snapshot is None:
        return False
    run_id, status, contract = snapshot
    if not contract or contract == "local-only":
        return None
    if status not in {"running", "ready", "blocked", "review"} or (expected_run_id is not None and run_id != expected_run_id):
        return False
    published_pr = metadata.get("published_pr") if isinstance(metadata, dict) else None
    match = _PR.fullmatch(published_pr) if isinstance(published_pr, str) else None
    # Publication binds once. Retrying cannot replace the task's PR with a green sibling.
    if match and contract == match[1]:
        with write_txn(conn):
            if _snapshot(conn, task_id) != snapshot:
                return False
            conn.execute("UPDATE tasks SET completion_contract=? WHERE id=?", (published_pr, task_id))
        snapshot = (run_id, status, published_pr)
        contract = published_pr
    review_ref = metadata.get("review_ref") if isinstance(metadata, dict) else None
    head_sha = metadata.get("head_sha") if isinstance(metadata, dict) else None
    review_match = _REVIEW_REF.fullmatch(review_ref) if isinstance(review_ref, str) else None
    if (
        review_match
        and isinstance(review_ref, str)
        and isinstance(head_sha, str)
        and isinstance(contract, str)
        and _REPO.fullmatch(contract)
    ):
        if conn.execute("SELECT 1 FROM tasks WHERE id=?", (review_match[1],)).fetchone() is None:
            receipt = {
                "ok": False,
                "classification": "missing",
                "head_sha": head_sha,
                "pr_url": None,
                "review_ref": review_ref,
                "checks": [],
                "detail": "review_ref names an unknown task.",
                "recovery": (
                    "Correct metadata.review_ref/head_sha, then retry completion. Use kanban_block "
                    "if human input is needed; receipts remain on the task event log."
                ),
            }
            return snapshot, receipt
        return snapshot, collect_review_ref_acceptance(contract, review_ref, head_sha)
    return snapshot, collect_acceptance(contract, published_pr)


def record_acceptance(conn, task_id, acceptance):
    """Called under complete_task's write_txn, before its terminal UPDATE."""
    from hermes_cli.kanban_db import _append_event
    snapshot, receipt = acceptance
    if _snapshot(conn, task_id) != snapshot:
        return False
    _append_event(conn, task_id, "pr_acceptance", receipt, run_id=snapshot[0])
    if not receipt["ok"]:
        detail = f"PR acceptance {receipt['classification']}: {receipt.get('detail', '')} {receipt['recovery']}"
        conn.execute("UPDATE tasks SET last_failure_error=? WHERE id=?", (detail, task_id))
    return receipt["ok"]
