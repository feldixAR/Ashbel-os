"""Dependency/parallel execution tests; no provider or external calls."""
from threading import Barrier

import pytest

from services.business_events.department_coordination import (
    CoordinationFailed, coordinate_native,
)

EVENT = {"id": "event", "fingerprint": "event-hash", "source_ref": "fixture"}
CONTEXT = {"snapshot_sha256": "source-hash"}


def role_result(role):
    return {
        "department": role, "mode": "native_deterministic", "status": "action",
        "task_id": f"task-{role}", "missing": [],
        "evidence": {"event_id": "event", "source_ref": "fixture",
                     "source_fingerprint": "event-hash",
                     "context_fingerprint": "source-hash"},
        "permissions": {"external_send": False, "spend": False, "source_write": False},
    }


def test_independent_roles_parallel_then_dependency_receipts():
    barrier = Barrier(2)
    seen = {}

    def invoke(role, previous):
        if role in {"sales", "operations"}:
            barrier.wait(timeout=3)
        seen[role] = previous
        return role_result(role)

    results, receipt = coordinate_native(
        ["sales", "operations", "finance"], EVENT, CONTEXT, invoke, max_workers=2)
    assert list(results) == ["sales", "operations", "finance"]
    assert receipt["waves"] == [["sales", "operations"], ["finance"]]
    assert {q["answer_task_id"] for q in seen["finance"]["consultations"]} == {
        "task-sales", "task-operations"}
    assert all(q["answer_status"] == "unresolved" for q in receipt["consultations"])
    assert receipt["ai_recommendations_revised"] is False


def test_bad_role_provenance_blocks_and_preserves_successful_sibling():
    def invoke(role, _):
        result = role_result(role)
        if role == "operations":
            result["evidence"]["context_fingerprint"] = "wrong"
        return result

    with pytest.raises(CoordinationFailed) as err:
        coordinate_native(["sales", "operations", "finance"],
                          EVENT, CONTEXT, invoke)
    assert err.value.error_code == "ValueError"
    assert list(err.value.checkpoint["completed"]) == ["sales"]
    assert err.value.checkpoint["failed_roles"] == ["operations"]
