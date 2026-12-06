"""Isolated source-bound AI specialist and genuinely separate QA execution."""
import json
from unittest.mock import Mock

import pytest

from services.business_events import ai_specialists as ai


def event():
    return {"id": "evt-test", "event_type": "source.snapshot",
            "source_ref": "ashbelos:owner-telegram",
            "facts": {"review_scope": "deal", "work_item_subject": "משפחה לבדיקה"}}


def context():
    return {"health": "read_ok", "snapshot_sha256": "synthetic-fingerprint",
            "governing_spec": {"health": "read_ok", "revision": "rev-synthetic",
                               "text": "פנייה חיצונית רק עם אישור ספציפי."},
            "actions": [{"subject": "משפחה לבדיקה", "status": "ממתין",
                         "action": "לבדוק פרופילים", "owner": "עמית",
                         "evidence": {"range": "'תור עבודה'!A3:H3"},
                         "disposition": "waiting"}]}


def test_disabled_has_no_calls_or_data_mutation(monkeypatch):
    monkeypatch.delenv("ASHBEL_AI_SPECIALISTS_ENABLED", raising=False)
    task = Mock(side_effect=AssertionError("AI tasks must not run"))
    monkeypatch.setattr(ai, "_traced", task)
    assert ai.run_for_owner_review(event(), context(), ["sales"], "trace") == {
        "status": "disabled", "specialists": {},
    }
    task.assert_not_called()


def test_model_claim_needs_actual_source_refs_and_cannot_claim_money():
    good = json.dumps({
        "role": "sales", "assessment": "ממתינים לבחירת פרופילים",
        "next_action": "לבדוק מתי הלקוח אמור להשיב",
        "missing": ["אין מועד מאושר"],
        "evidence_refs": ["'תור עבודה'!A3:H3"]
    }, ensure_ascii=False)
    assert ai._validated(good, "sales", ["'תור עבודה'!A3:H3"])["external_execution"] is False
    with pytest.raises(ValueError):
        ai._validated(good, "finance", ["'תור עבודה'!A3:H3"])
    with pytest.raises(ValueError):
        ai._validated(good, "sales", ["'תור עבודה'!A9:H9"])
    unsafe = json.loads(good)
    unsafe["assessment"] = "גביתי ₪1000"
    with pytest.raises(ValueError):
        ai._validated(json.dumps(unsafe, ensure_ascii=False), "sales", ["'תור עבודה'!A3:H3"])


def test_two_real_roles_can_be_dispatched_parallel_and_qa_is_distinct(monkeypatch):
    monkeypatch.setenv("ASHBEL_AI_SPECIALISTS_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_LIVE_SPEC_REQUIRED", "true")
    observed = []
    def traced(role, event_data, context_data, trace_id, source):
        observed.append((role, source["source_fingerprint"], trace_id))
        return {"status": "completed_advice_only", "next_action": "בדיקה פנימית",
                "role": role, "task_id": "task-" + role}
    monkeypatch.setattr(ai, "_traced", traced)
    qa = Mock(return_value={"passed": True, "status": "provider_checked",
                            "task_id": "task-auditor"})
    monkeypatch.setattr(ai, "_traced_qa", qa)
    result = ai.run_for_owner_review(event(), context(),
                                     ["sales", "finance", "marketing"], "trace-1")
    assert result["status"] == "qa_verified_advice_only"
    assert set(result["specialists"]) == {"sales", "finance"}
    assert len(observed) == 2
    assert all(x[1] == "synthetic-fingerprint" and x[2] == "trace-1"
               for x in observed)
    qa.assert_called_once()
    assert result["external_execution"] is False


def test_no_spec_prevents_provider_call_even_with_enabled_feature(monkeypatch):
    monkeypatch.setenv("ASHBEL_AI_SPECIALISTS_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_LIVE_SPEC_REQUIRED", "true")
    context_data = context()
    context_data["governing_spec"] = {"health": "unavailable"}
    run = Mock(side_effect=AssertionError("provider must never be called"))
    monkeypatch.setattr(ai, "_traced", run)
    result = ai.run_for_owner_review(event(), context_data, ["sales"], "trace")
    assert result["status"] == "blocked"
    assert result["reason"] == "governing_spec_unavailable"
    run.assert_not_called()


def test_incorrect_qa_result_is_not_reported_as_accepted(monkeypatch):
    monkeypatch.setattr(ai, "_invoke_model", Mock(return_value='{"passed":"yes","reason":"ok"}'))
    qa = ai._independent_qa({"items": []}, {"sales": {"status": "completed_advice_only"}})
    assert qa["passed"] is False
    assert qa["status"] == "unverified"


def test_model_task_trace_is_persisted_only_after_valid_response(monkeypatch):
    from services.storage.db import create_all_tables, get_session
    from services.storage.models.task import TaskModel

    create_all_tables()
    payload = ai._payload(event(), context())
    def model(name, system, prompt, **kwargs):
        assert name == "claude_haiku"
        return json.dumps({
            "role": "sales", "assessment": "ממתינים לבחירת פרופילים",
            "next_action": "לברר פנימית האם יש החלטה",
            "missing": [], "evidence_refs": payload["allowed_refs"]
        }, ensure_ascii=False)
    monkeypatch.setattr(ai, "_invoke_model", model)
    output = ai._traced("sales", event(), context(), "trace-special", payload)
    assert output["status"] == "completed_advice_only"
    with get_session() as session:
        task = session.get(TaskModel, output["task_id"])
        assert task.status == "done" and task.model_used == "claude_haiku"
        assert task.trace_id == "trace-special"
        assert task.output_data["external_execution"] is False
