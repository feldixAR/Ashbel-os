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


@pytest.mark.parametrize("failure", [None, "first", "revision", "qa"])
def test_owner_council_two_pass_offline_provider_and_persisted_receipts(monkeypatch, failure):
    from types import SimpleNamespace
    from contextlib import contextmanager
    from uuid import uuid4
    from services.business_events import openai_responses as adapter
    from services.storage.db import create_all_tables, get_session
    from services.storage.models.task import TaskModel

    create_all_tables()
    for key, value in {
        "ASHBEL_AI_SPECIALISTS_ENABLED": "true",
        "ASHBEL_OWNER_DELIBERATION_ENABLED": "true",
        "ASHBEL_SPECIALIST_PROVIDER": "openai",
        "OPENAI_API_KEY": "offline-test-only",
        "ASHBEL_OPENAI_SPECIALIST_MODEL": "fixture-specialist",
        "ASHBEL_OPENAI_QA_MODEL": "fixture-qa",
    }.items():
        monkeypatch.setenv(key, value)
    e = event()
    e["source_ref"] = "ashbelos:owner-console"
    e["facts"]["review_scope"] = "portfolio"
    observed = []
    real_invoke = adapter.invoke

    def create(**kwargs):
        source = json.loads(kwargs["input"])
        schema = kwargs["text"]["format"]["schema"]
        is_qa = kwargs["model"] == "fixture-qa"
        revision = "revision_reason" in schema["required"]
        role = "finance" if "specialist for finance." in kwargs["instructions"] else "sales"
        observed.append(("qa" if is_qa else "revision" if revision else "first", role))
        if is_qa:
            exchange = source["source"]["deliberation"]
            assert set(exchange["recommendations"]) == {"sales", "finance"}
            assert all(v["revision_reason"] for v in source["specialists"].values())
            data = {"passed": failure != "qa", "reason": "fixture review"}
        else:
            if revision:
                assert set(source["deliberation"]["prior_task_ids"]) == {"sales", "finance"}
            else:
                assert "deliberation" not in source
            data = {"assessment": "initial", "next_action": "revise" if revision else "check",
                    "missing": [], "evidence_index": 1}
            if revision:
                data["revision_reason"] = "" if failure == "revision" and role == "finance" else "peer finding"
            elif failure == "first" and role == "finance":
                data["evidence_index"] = 999
        return SimpleNamespace(status="completed", output_text=json.dumps(data),
                               model=kwargs["model"], id=str(uuid4()),
                               usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15))

    @contextmanager
    def factory(**kwargs):
        assert kwargs["max_retries"] == 0
        yield SimpleNamespace(responses=SimpleNamespace(create=create))

    def injected(*args, **kwargs):
        return real_invoke(*args, **kwargs, client_factory=factory)
    monkeypatch.setattr(adapter, "invoke", injected)
    trace = str(uuid4())
    result = ai.run_for_owner_review(e, context(), ["sales", "finance"], trace)
    receipt = result["deliberation"]
    assert result["external_execution"] is False
    assert receipt["status"] == {None: "qa_verified_two_pass", "first": "blocked_first_pass",
                                 "revision": "blocked_revision", "qa": "qa_rejected"}[failure]
    assert result["status"] == ("qa_verified_advice_only" if failure is None else "unverified")
    assert len(observed) == {None: 5, "first": 2, "revision": 4, "qa": 5}[failure]
    with get_session() as session:
        tasks = session.query(TaskModel).filter_by(trace_id=trace).all()
        assert len(tasks) == len(observed)
        assert len({t.id for t in tasks}) == len(tasks)
        for t in tasks:
            assert t.input_data["source_fingerprint"] == "synthetic-fingerprint"
            assert t.output_data["provider"] == "openai"
            if t.input_data.get("phase") == "revision":
                assert len(t.input_data["prior_task_ids"]) == 2
        if not failure:
            assert all(v["recommendation_changed"] for v in receipt["revisions"].values())
            assert len({v["task_id"] for v in receipt["initial"].values()} |
                       {v["task_id"] for v in receipt["revisions"].values()} |
                       {result["qa"]["task_id"]}) == 5
