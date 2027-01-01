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
        assert name == "specialist_review"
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
        assert task.status == "done" and task.model_used == "specialist_review"
        assert task.trace_id == "trace-special"
        assert task.output_data["external_execution"] is False


@pytest.mark.parametrize("failure", [None, "first", "revision", "qa", "unresolved", "wrong_reply", "no_questions", "ceo",
                                     "synthesis", "synthesis_bad", "synthesis_qa", "expanded", "expanded_unresolved", "expanded_synthesis", "full", "full_paused"])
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
    full = failure in {"full", "full_paused"}
    paused = failure == "full_paused"
    expanded = failure in {"expanded", "expanded_unresolved", "expanded_synthesis"}
    if full:
        failure = "synthesis"
    elif expanded:
        failure = {"expanded": None, "expanded_unresolved": "unresolved", "expanded_synthesis": "synthesis"}[failure]
    roles = ([r for r in ai.ROLES if not paused or r != "marketing"] if full else
             ["sales", "finance", "engineering", "operations"] if expanded else ["sales", "finance"])
    monkeypatch.setenv("ASHBEL_OWNER_EXPANDED_COUNCIL_ENABLED", "true" if expanded or full else "false")
    monkeypatch.setenv("ASHBEL_OWNER_FULL_COUNCIL_ENABLED", "true" if full else "false")
    use_synthesis = failure in {"synthesis", "synthesis_bad", "synthesis_qa"}
    monkeypatch.setenv("ASHBEL_OWNER_CEO_SYNTHESIS_ENABLED", "true" if use_synthesis else "false")
    e = event()
    e["source_ref"] = "ashbelos:owner-console"
    e["facts"]["review_scope"] = "portfolio"
    if expanded:
        e["facts"]["review_roles"] = roles
    ctx = context()
    if full:
        e["facts"].update(owner_question="סקירת הנהלה מלאה", review_roles=list(ai.ROLES),
                          work_item_subject=None, spec_revision="rev-synthetic", snapshot_sha256="synthetic-fingerprint")
        ctx.update(source_freshness="verified_same_version", marketing_paused=paused,
                   decisions=[], capacity_state="unknown")
        ctx["actions"][0]["kind"] = "supplier"
    if failure == "ceo":
        import hashlib
        ctx["owner_ceo_draft"] = "draft"
        e["facts"]["ceo_draft_sha256"] = hashlib.sha256(b"draft").hexdigest()
    observed = []
    real_invoke = adapter.invoke

    def create(**kwargs):
        source = json.loads(kwargs["input"])
        schema = kwargs["text"]["format"]["schema"]
        is_qa = kwargs["model"] == "fixture-qa"
        revision = "revision_reason" in schema["required"]
        synthesis = "owner_role" in schema["required"]
        role = next((r for r in roles if f"specialist for {r}." in kwargs["instructions"]), "sales")
        observed.append(("qa" if is_qa else "ceo" if synthesis else "revision" if revision else "first", role))
        if is_qa:
            exchange = source["source"]["deliberation"]
            assert set(exchange["recommendations"]) == set(roles)
            assert all(v["revision_reason"] for v in source["specialists"].values())
            assert len(exchange["questions"]) == (0 if failure == "no_questions" else len(roles))
            for target, q in exchange["questions"].items():
                assert q["to"] == target and q["from"] != target
                assert source["specialists"][target]["peer_reply"]["question_id"] == q["id"]
            data = {"passed": failure != "qa", "reason": "fixture review"}
            if failure == "ceo":
                assert "ceo_passed" in schema["required"]
                data.update(ceo_passed=False, ceo_reason="draft needs reconciliation")
            if use_synthesis:
                assert "ceo_passed" in schema["required"]
                assert "CEO proposal" in source["source"]["ceo_draft"]
                data.update(ceo_passed=failure != "synthesis_qa", ceo_reason="fixture synthesis review")
        elif synthesis:
            assert set(schema["properties"]["owner_role"]["enum"]) == set(roles)
            assert set(source["revisions"]) == set(roles)
            assert all(v["revision_reason"] for v in source["revisions"].values())
            data = {"assessment": "CEO proposal", "next_action": "internal review", "missing": [],
                    "evidence_index": 1, "owner_role": "unknown" if failure == "synthesis_bad" else "sales",
                    "followup": "internal next review"}
        else:
            if revision:
                assert set(source["deliberation"]["prior_task_ids"]) == set(roles)
                q = source["deliberation"]["questions"].get(role)
                assert (q is None) == (failure == "no_questions")
                assert source["your_question"] == q
                assert schema["properties"]["reply_status"]["enum"] == (["not_needed"] if q is None else ["answered", "unresolved"])
                if q is None:
                    assert schema["properties"]["reply"]["enum"] == [""]
            else:
                assert "deliberation" not in source
            data = {"assessment": "initial", "next_action": "revise" if revision else "check",
                    "missing": [], "evidence_index": 1}
            if revision:
                data["revision_reason"] = "" if failure == "revision" and role == "finance" else "peer finding"
                data["reply_status"] = ("not_needed" if failure == "no_questions" or
                                        (failure == "wrong_reply" and role == "finance") else
                                        "unresolved" if failure == "unresolved" and role == "finance" else "answered")
                data["reply"] = "" if data["reply_status"] == "not_needed" else "source check"
            else:
                assert "peer_question" in schema["required"]
                assert source["question_target"] != role
                data["peer_question"] = "" if failure == "no_questions" else "verify source"
                if failure == "first" and role == "finance":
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
    result = ai.run_for_owner_review(e, ctx, list(ai.ROLES) if full else roles, trace)
    receipt = result["deliberation"]
    assert result["external_execution"] is False
    assert receipt["status"] == {None: "qa_verified_two_pass", "first": "blocked_first_pass",
                                 "revision": "blocked_revision", "qa": "qa_rejected",
                                 "unresolved": "unresolved_peer_questions", "wrong_reply": "blocked_revision",
                                 "no_questions": "qa_verified_two_pass", "ceo": "ceo_reconciliation_required",
                                 "synthesis": "qa_verified_ceo_synthesis", "synthesis_bad": "blocked_ceo_synthesis",
                                 "synthesis_qa": "ceo_reconciliation_required"}[failure]
    assert result["status"] == ("qa_verified_advice_only" if failure in (None, "no_questions", "synthesis") else "unverified")
    assert len(observed) == (2 * len(roles) + 2 if full else 9 + int(use_synthesis) if expanded else {None: 5, "first": 2, "revision": 4, "qa": 5,
                             "unresolved": 5, "wrong_reply": 4, "no_questions": 5, "ceo": 5,
                             "synthesis": 6, "synthesis_bad": 5, "synthesis_qa": 6}[failure])
    if full:
        assert result["coverage"]["requested_roles"] == list(ai.ROLES)
        assert result["coverage"]["selected_roles"] == roles
        assert result["coverage"]["blocked_roles"] == ({"marketing": "marketing_paused"} if paused else {})
        assert result["coverage"]["portfolio_complete"] is False
    if full:
        # Exercise the existing web receipt projection with actual isolated
        # provider-adapter and persisted specialist/CEO/QA results. A full
        # council has no earlier model draft; it must display its new proposal.
        from copy import deepcopy
        from flask import Flask
        from api.middleware import ok
        from api.routes import owner_chat

        persisted = {**e, "source": "fixture-source", "status": "analyzed", "trace_id": trace,
                     "output": {"source_fingerprint": ctx["snapshot_sha256"],
                                "external_execution": False,
                                "source_writeback": {"status": "not_attempted"},
                                "independent_auditor": {"passed": True},
                                "ai_specialists": result}}
        monkeypatch.setattr(owner_chat.runtime, "get_event", lambda _: persisted)
        with Flask(__name__).app_context():
            def web_result():
                response, status = owner_chat._web_evidence(
                    ok({"message": "native report", "event_id": e["id"]})[0],
                    200, "fixture-source", ctx)
                assert status == 200
                return response.get_json()["data"]
            projected = web_result()
            assert projected["message"].startswith(result["deliberation"]["ceo_synthesis"]["message"])
            assert "native report" not in projected["message"]
            assert "הרשומות שנבחרו בלבד" in projected["message"]
            assert "המלצות מומחים שעברו" not in projected["message"]
            evidence = projected["evidence"]
            run = evidence["runs"][0]
            assert evidence["ceo_synthesis_status"] == "verified"
            assert evidence["qa_scope"] == "ceo_proposal_and_specialist_advice"
            assert run["ceo_synthesis_task_id"] == result["deliberation"]["ceo_synthesis"]["task_id"]
            assert set(run["council_coverage"]["verified"]) == set(roles)
            assert run["council_coverage"]["portfolio_complete"] is False
            assert set(run["council_coverage"]["role_status"]) == set(ai.ROLES)
            if paused:
                assert run["council_coverage"]["role_status"]["marketing"] == {
                    "status": "blocked", "reason": "marketing_paused"}
            assert all(f["department_result"]["initial"] for f in run["specialists"])
            # Reuse the exact already-produced receipts; no further model calls.
            good = deepcopy(result)
            for fault in ("shared_initial_provider", "shared_ceo_task", "wrong_snapshot",
                          "digest", "qa_rejected", "missing_initial", "unresolved"):
                broken = deepcopy(good)
                persisted["output"]["ai_specialists"] = broken
                d = broken["deliberation"]
                if fault == "shared_initial_provider":
                    d["initial"]["sales"]["provider_response_id"] = d["initial"]["finance"]["provider_response_id"]
                elif fault == "shared_ceo_task":
                    d["ceo_synthesis"]["task_id"] = d["initial"]["sales"]["task_id"]
                elif fault == "wrong_snapshot":
                    broken["source_fingerprint"] = "another-snapshot"
                elif fault == "digest":
                    d["ceo_synthesis"]["message"] = "tampered proposal"
                elif fault == "qa_rejected":
                    broken["qa"]["ceo_passed"] = False
                elif fault == "missing_initial":
                    del d["initial"]["finance"]
                else:
                    d["open_questions"] = ["unresolved"]
                rejected = web_result()
                assert rejected["message"].startswith("native report"), fault
                assert rejected["evidence"]["ceo_synthesis_status"] == "not_verified", fault
                assert not rejected["evidence"]["runs"][0]["council_coverage"]["verified"], fault
                assert all("department_result" not in f for f in rejected["evidence"]["runs"][0]["specialists"]), fault
            persisted["output"]["ai_specialists"] = result
        assert len(observed) == 2 * len(roles) + 2
    with get_session() as session:
        tasks = session.query(TaskModel).filter_by(trace_id=trace).all()
        assert len(tasks) == len(observed)
        assert len({t.id for t in tasks}) == len(tasks)
        for t in tasks:
            assert t.input_data["source_fingerprint"] == "synthetic-fingerprint"
            assert t.output_data["provider"] == "openai"
            if t.input_data.get("phase") == "revision":
                assert len(t.input_data["prior_task_ids"]) == len(roles)
                q = t.input_data["incoming_question"]
                if q and t.status == "done":
                    assert t.output_data["peer_reply"]["question_id"] == q["id"]
        if not failure:
            assert all(v["recommendation_changed"] for v in receipt["revisions"].values())
            assert len({v["task_id"] for v in receipt["initial"].values()} |
                       {v["task_id"] for v in receipt["revisions"].values()} |
                       {result["qa"]["task_id"]}) == 2 * len(roles) + 1
        if use_synthesis:
            ceo = receipt["ceo_synthesis"]
            task = session.get(TaskModel, ceo["task_id"])
            assert task.type == "business_event_ai_ceo"
            assert task.input_data["revision_task_ids"] == {r: v["task_id"] for r, v in receipt["revisions"].items()}
            if failure == "synthesis":
                assert result["qa"]["ceo_draft_sha256"] == ceo["proposal_sha256"]
                assert result["qa"]["task_id"] != ceo["task_id"]


@pytest.mark.parametrize("variant", ["enabled", "no_opt_in", "scheduled", "bridge", "telegram", "deal", "no_spec"])
def test_expanded_council_role_selection_stays_inside_owner_gate(monkeypatch, variant):
    e, ctx = event(), context()
    e["source_ref"] = "ashbelos:owner-console"
    roles = ["sales", "finance", "engineering", "operations", "pricing"]
    e["facts"].update(review_scope="portfolio", review_roles=roles)
    monkeypatch.setenv("ASHBEL_OWNER_DELIBERATION_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_OWNER_EXPANDED_COUNCIL_ENABLED", "false" if variant == "no_opt_in" else "true")
    if variant == "scheduled":
        e["source"] = "scheduled_management"
        ctx.update(decisions=[], capacity_state="unknown")
    elif variant == "bridge":
        e["facts"]["project_request_id"] = "bridge"
    elif variant == "telegram":
        e["source_ref"] = "ashbelos:owner-telegram"
    elif variant == "deal":
        e["facts"]["review_scope"] = "deal"
    elif variant == "no_spec":
        ctx["governing_spec"]["health"] = "unavailable"
    selected = ai.select_model_roles(e, ctx, roles)
    assert len(selected) == (4 if variant == "enabled" else 2)
    if variant == "enabled":
        assert selected == roles[:4]


def test_full_council_is_explicit_gated_and_blocks_incomplete_coverage(monkeypatch):
    e, ctx = event(), context()
    e["source_ref"] = "ashbelos:owner-console"
    e["facts"].update(review_scope="portfolio", owner_question="סקירת הנהלה מלאה", review_roles=list(ai.ROLES),
                      spec_revision="rev-synthetic", snapshot_sha256="synthetic-fingerprint")
    ctx["source_freshness"] = "verified_same_version"
    for flag in ("ASHBEL_OWNER_DELIBERATION_ENABLED", "ASHBEL_OWNER_EXPANDED_COUNCIL_ENABLED",
                 "ASHBEL_OWNER_CEO_SYNTHESIS_ENABLED", "ASHBEL_AI_SPECIALISTS_ENABLED"):
        monkeypatch.setenv(flag, "true")
    monkeypatch.delenv("ASHBEL_OWNER_FULL_COUNCIL_ENABLED", raising=False)
    assert ai.select_model_roles(e, ctx, ai.ROLES) == []
    task = Mock(side_effect=AssertionError("full council must not invoke without gate"))
    monkeypatch.setattr(ai, "_traced", task)
    assert ai.run_for_owner_review(e, ctx, ai.ROLES, "trace")["status"] == "blocked"
    task.assert_not_called()
    monkeypatch.setenv("ASHBEL_OWNER_FULL_COUNCIL_ENABLED", "true")
    assert ai.select_model_roles(e, ctx, ["sales", "finance"]) == []
    assert ai.select_model_roles(e, ctx, ai.ROLES) == list(ai.ROLES)
    assert ai.full_council_question("אל תעשה סקירת הנהלה מלאה") is False
    assert ai.full_council_question("סקירת הנהלה מלאה ואז שלח הודעה") is False
    ctx["source_freshness"] = "not_verified"
    assert ai.select_model_roles(e, ctx, ai.ROLES) == []



def test_spec_review_binds_exact_report_and_only_relevant_roles():
    import hashlib
    ev = event()
    ev["source_ref"] = "ashbelos:owner-console"
    report = {"status": "review_required", "pricing_source_version": "sha256:test",
              "missing": ["installation"], "supplier_price_verified": False}
    ctx = {**context(), "project_spec_review": report}
    ev["facts"]["project_spec_review_sha256"] = hashlib.sha256(
        json.dumps(report, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    assert set(ai.select_model_roles(ev, ctx, ai.ROLES)) == {
        "sales", "finance", "operations", "engineering", "pricing", "procurement"}
    assert ai._payload(ev, ctx)["project_spec_review"] == report
    ctx["project_spec_review"] = {**report, "supplier_price_verified": True}
    assert ai.select_model_roles(ev, ctx, ai.ROLES) == []


def test_research_synthesis_candidate_selection_preserves_all_three_axes():
    rows = [{"revenue_axis": "residential_buildings", "project_name": str(i)} for i in range(5)]
    rows += [{"revenue_axis": "private_homes"}, {"revenue_axis": "referral_partners"}]
    assert {r["revenue_axis"] for r in ai._research_candidates({"candidates": rows})} == {
        "private_homes", "residential_buildings", "referral_partners"}


@pytest.mark.parametrize("batch", ["blocked", "mixed", "unsearched"])
@pytest.mark.parametrize("ceo_passed", [True, False, "missing_candidate", "duplicate_candidate"])
def test_prospecting_ceo_includes_all_axis_decisions_and_peer_questions(monkeypatch, batch, ceo_passed):
    """Replay collected research and specialist messages offline; separate QA
    sees the exact expanded draft, not the short model fields alone."""
    import hashlib
    from services.storage.db import create_all_tables
    create_all_tables()
    for key in ("ASHBEL_AI_SPECIALISTS_ENABLED", "ASHBEL_OWNER_DELIBERATION_ENABLED",
                "ASHBEL_OWNER_CEO_SYNTHESIS_ENABLED"):
        monkeypatch.setenv(key, "true")
    e, ctx = event(), context()
    e["source_ref"] = "ashbelos:owner-console"
    e["facts"].update(review_scope="prospecting", owner_question="בדוק את שלושת צירי ההכנסה")
    rows = [{"id": f"synthetic-{i}", "name": f"fixture {i}", "city": "פתח תקווה",
             "range": f"'לידים'!A{i+1}:AE{i+1}", "stage": "שלד", "status": "מעקב",
             "source_history": f"היסטוריית בדיקה {i}", "contact_permission": "לא מאושר",
             "source_verification_status": "לא מאומת", "recorded_next_action": f"בדוק מפרט {i}"}
            for i in range(1, 4)]
    ctx.update(prospect_records=rows, verified_prospecting_selection={"records_read":3,"eligible":3,"candidates":rows})
    axes = ("private_homes", "residential_buildings", "referral_partners")
    states = (["research_blocked"] * 3 if batch == "blocked" else
              ["candidate_needs_verification", "no_qualified_evidence_in_batch",
               "not_searched_in_this_batch" if batch == "unsearched" else "research_blocked"])
    ctx["public_opportunity_research"] = {
        "status": "blocked" if batch == "blocked" else "screened_read_only",
        "reason": "public_research_already_attempted_current_scope" if batch == "blocked" else None,
        "revenue_axis_coverage": {axis: {"status": status,
                                        "candidate_count": 2 if status == "candidate_needs_verification" else 0,
                                        **({"reason": "public_research_already_attempted_current_scope"}
                                           if status == "research_blocked" else {})}
                                  for axis, status in zip(axes, states)},
        "candidates": [], "verified_new_leads": 0}
    phases = []
    def invoke(name, system, prompt, **kw):
        payload = json.loads(prompt)
        if name == "independent_qa":
            phases.append("qa")
            assert "do not infer a one-sentence limit" in system
            assert "never to the CEO draft" in system
            assert "one assigned next task" in system
            draft = payload["source"]["ceo_draft"]
            assert hashlib.sha256(draft.encode()).hexdigest() == payload["source"]["ceo_draft_sha256"]
            assert all(label in draft for label in ("בתים פרטיים:", "בנייני מגורים:", "שותפי הפניה:"))
            assert draft.count("פעולה:") == 3
            assert all(draft.count(f"מועמד {i} —") == 1 and f"היסטוריית בדיקה {i}" in draft
                       and f"אמת מפרט {i}" in draft for i in range(1, 4))
            assert "12–30 דירות" in draft and "מוכנות הספקים" in draft
            assert draft.count("שאלה פתוחה") == 2 and "מה חסר לאימות?" in draft
            assert "פערים שסימנה מחלקת sales" in draft and "פערים שסימנה מחלקת marketing" in draft
            assert "חסר מקור לצורך" in draft and "אין פנייה או שינוי CRM" in draft
            if batch == "blocked":
                assert draft.count("מחקר חסום או לא אומת") == 3
                assert draft.count("כבר בוצע ניסיון באצווה זו") == 3
                assert "לא נמצאה ראיה מתאימה" not in draft
            else:
                assert "2 מועמדים לבדיקה; אין צורך מאומת" in draft
                assert "לא נמצאה ראיה מתאימה באצווה שהושלמה" in draft
                assert ("לא נבדק באצווה זו" in draft) == (batch == "unsearched")
            return json.dumps({"passed": True, "reason": "בדיקת ראיות",
                               "ceo_passed": ceo_passed, "ceo_reason": "בדיקה עצמאית"})
        data = {"assessment": "נדרש אימות", "next_action": "בדיקה פנימית",
                "missing": ["חסר מקור"], "evidence_index": 1}
        if kw.get("ceo_synthesis"):
            phases.append("ceo")
            assert set(kw["ceo_owner_roles"]) == {"sales", "marketing"}
            assert "mandatory_coverage" in payload
            assert set(payload["source"]["deliberation"]["questions"]) == {"sales", "marketing"}
            assert kw["ceo_candidate_indices"] == [1, 2, 3]
            data.update(owner_role="sales", followup="בדיקת הצורך", candidate_reviews=[
                {"index":i,"assessment":f"מתאים לבדיקה {i}","missing":f"מפרט {i}","next_action":f"אמת מפרט {i}",
                 "basis_field":"action","basis_quote":f"מפרט {i}"}
                for i in range(1, 4)])
            if ceo_passed == "missing_candidate":
                data["candidate_reviews"].pop()
            elif ceo_passed == "duplicate_candidate":
                data["candidate_reviews"][2]["index"] = 2
        elif kw.get("revision_review"):
            phases.append("revision")
            data.update(revision_reason="נדרש מקור", reply_status="unresolved", reply="חסר מקור לצורך")
        else:
            phases.append("initial")
            data["peer_question"] = "מה חסר לאימות?"
        return json.dumps(data)
    monkeypatch.setattr(ai, "_invoke_model", invoke)
    result = ai.run_for_owner_review(e, ctx, ["sales", "marketing"], "trace-prospecting")
    if isinstance(ceo_passed, str):
        assert phases == ["initial", "initial", "revision", "revision", "ceo"]
        assert result["status"] == "unverified"
        assert result["deliberation"]["ceo_synthesis"]["validation_code"] == "invalid_ceo_candidate_coverage"
        return
    assert phases == ["initial", "initial", "revision", "revision", "ceo", "qa"]
    proposal = result["deliberation"]["ceo_synthesis"]
    assert result["qa"]["ceo_draft_sha256"] == proposal["proposal_sha256"]
    assert all(f"אמת מפרט {i}" in proposal["summary"] for i in range(1, 4))
    assert result["status"] == ("qa_verified_advice_only" if ceo_passed else "unverified")
    assert result["external_execution"] is False


def test_ceo_coverage_rejects_unlinked_question_instead_of_inventing_answer():
    source = {"allowed_refs": ["fixture"], "public_research": {"status": "blocked"},
              "deliberation": {"questions": {"sales": {"id": "original", "from": "marketing",
                                                       "to": "sales", "text": "מה חסר?"}}}}
    accepted = {"marketing": {}, "sales": {"peer_reply": {"question_id": "different",
                      "status": "answered", "text": "הושלם"}}}
    with pytest.raises(ValueError, match="invalid_ceo_coverage_source"):
        ai._ceo_coverage(source, accepted)


@pytest.mark.parametrize("failure", [None, "ceo_timeout", "qa_rejected", "reused_receipt", "disabled", "wrong_first_task"])
def test_project_six_specialists_revisions_ceo_qa_and_hold(monkeypatch, failure):
    """Real provider adapter with a local fake transport, no paid request."""
    import hashlib
    import time
    from contextlib import contextmanager
    from types import SimpleNamespace
    from uuid import uuid4
    from routing import model_router as router
    from services.business_events import openai_responses as adapter
    from services.storage.db import create_all_tables, get_session
    from services.storage.models.task import TaskModel

    create_all_tables()
    for key, value in {
        "ASHBEL_AI_SPECIALISTS_ENABLED": "true", "ASHBEL_OWNER_DELIBERATION_ENABLED": "true",
        "ASHBEL_OWNER_CEO_SYNTHESIS_ENABLED": "false" if failure == "disabled" else "true",
        "ASHBEL_SPECIALIST_PROVIDER": "openai", "OPENAI_API_KEY": "offline-test-only",
        "ASHBEL_OPENAI_SPECIALIST_MODEL": "fixture-specialist", "ASHBEL_OPENAI_QA_MODEL": "fixture-qa",
    }.items():
        monkeypatch.setenv(key, value)
    e, ctx = event(), context()
    e["source_ref"] = "ashbelos:owner-console"
    report = {"status": "review_required", "pricing_source_version": "sha256:fixture",
              "openings": [{"part": str(i), "issues": ["מידות לא אומתו", "חומרה חסרה"],
                            "plan_ref": f"פתחים בתכנון!A{i}:N{i}"} for i in range(15)],
              "recorded_gaps": [{"part": str(i), "gap": "חסר מפרט שקול ותנאי תשלום",
                                 "action": "אימות הנדסי פנימי"} for i in range(13)],
              "supplier_price_verified": False, "full_cost_ils": None, "profit_ils": None,
              "quote_comparisons": [{"differences": [{"part": "1", "issues": ["גובה שונה", "זיגוג שונה"]}],
                                     "missing_commercial_scope": ["מדידה", "הובלה ופריקה", "אחריות וזמינות",
                                                                  "רזרבה ויתר עלויות"]}],
              "missing": ["מפרט ומידות ייצור מאושרים", "הצעת ספק על מפרט שקול",
                          "התקנה ומדידה, הובלה, יתר עלויות ורזרבה", "תנאי תשלום ומכירה מאומתים"]}
    ctx.update(project_spec_review=report, owner_model_deadline=time.monotonic() + 95)
    e["facts"]["project_spec_review_sha256"] = hashlib.sha256(
        json.dumps(report, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    roles = ai.select_model_roles(e, ctx, list(ai.ROLES))
    assert len(roles) == 6
    observed, reserves = [], []
    real_timeout = router.bounded_timeout
    def timeout(preferred, deadline=None, *, reserve=0):
        reserves.append(reserve)
        bounded = real_timeout(preferred, deadline, reserve=reserve)
        assert bounded <= preferred
        return bounded
    monkeypatch.setattr(router, "bounded_timeout", timeout)
    real_invoke = adapter.invoke

    def create(**kwargs):
        schema = kwargs["text"]["format"]["schema"]
        raw = json.loads(kwargs["input"])
        is_qa = kwargs["model"] == "fixture-qa"
        ceo = "owner_role" in schema["required"]
        revision = "revision_reason" in schema["required"]
        phase = "qa" if is_qa else "ceo" if ceo else "revision" if revision else "first"
        observed.append(phase)
        source = raw["source"] if is_qa or ceo else raw
        assert source["project_spec_review"] == report
        if ceo:
            assert set(raw["revisions"]) == set(roles)
            assert schema["properties"]["owner_role"]["enum"] == ["engineering"]
            assert raw["first_dependency"]["owner_role"] == "engineering"
            assert all(gap in raw["mandatory_coverage"] for gap in report["missing"])
            assert len(source["deliberation"]["questions"]) == 6
            if failure == "ceo_timeout":
                raise TimeoutError("owner_model_budget_exhausted")
            data = {"assessment": "נדרש מפרט שקול", "next_action": "אימות פנימי",
                    "missing": ["התקנה"], "evidence_index": 1,
                    "owner_role": "engineering", "followup": raw["first_dependency"]["followup"]}
            data["next_action"] = raw["first_dependency"]["next_action"]
            if failure == "wrong_first_task":
                data["next_action"] = "התחל משא ומתן"
        elif is_qa:
            assert len(raw["specialists"]) == 6
            assert source["ceo_draft"].startswith("החלטה: HOLD")
            assert set(source["deliberation"]["prior_task_ids"]) == set(roles)
            draft = source["ceo_draft"]
            assert all(gap in draft for gap in report["missing"])
            assert all(gap in draft for gap in report["quote_comparisons"][0]["missing_commercial_scope"])
            assert "גובה שונה" in draft and "זיגוג שונה" in draft
            assert "סדר האימות הפנימי" in draft and "מכירות — החלטת מו״מ רק לאחר השלמת הנתונים" in draft
            assert draft.count("שאלה פתוחה") == 6
            assert "האם התכולה שקולה?" in draft and "חסר תשלום מאומת" in draft
            assert hashlib.sha256(draft.encode()).hexdigest() == source["ceo_draft_sha256"]
            # The independent QA may accept expert facts while rejecting CEO.
            data = {"passed": True, "reason": "fixture",
                    "ceo_passed": failure != "qa_rejected", "ceo_reason": "fixture"}
        else:
            data = {"assessment": "חסר מפרט", "next_action": "בדיקה פנימית",
                    "missing": ["עלות לא מאומתת"], "evidence_index": 1}
            if revision:
                assert source["your_question"]
                data.update(revision_reason="חסר מקור", reply_status="unresolved", reply="חסר תשלום מאומת")
            else:
                data["peer_question"] = "האם התכולה שקולה?"
        return SimpleNamespace(status="completed", output_text=json.dumps(data), model=kwargs["model"],
                               id="reused" if failure == "reused_receipt" else str(uuid4()),
                               usage=SimpleNamespace(input_tokens=100, output_tokens=30, total_tokens=130))

    @contextmanager
    def factory(**kwargs):
        assert kwargs["max_retries"] == 0
        assert 0 < kwargs["timeout"] <= ai.OWNER_SPECIALIST_TIMEOUT
        yield SimpleNamespace(responses=SimpleNamespace(create=create))
    monkeypatch.setattr(adapter, "invoke", lambda *args, **kwargs:
                        real_invoke(*args, **kwargs, client_factory=factory))
    trace = str(uuid4())
    result = ai.run_for_owner_review(e, ctx, roles, trace)
    if failure == "disabled":
        assert result["status"] == "blocked" and not observed
        return
    receipt = result["deliberation"]
    assert observed[:12] == ["first"] * 6 + ["revision"] * 6
    assert reserves[:12] == [58] * 6 + [38] * 6
    assert result["external_execution"] is False
    if failure in {"ceo_timeout", "wrong_first_task"}:
        assert observed[-1] == "ceo" and "qa" not in observed
        assert receipt["status"] == "blocked_ceo_synthesis"
        assert receipt["ceo_synthesis"]["validation_code"] == (
            "owner_model_budget_exhausted" if failure == "ceo_timeout" else "invalid_ceo_dependency")
    else:
        assert observed[-2:] == ["ceo", "qa"] and reserves[-2:] == [18, 0]
        assert receipt["status"] == ({"qa_rejected": "ceo_reconciliation_required",
                                     "reused_receipt": "project_chain_receipts_unverified"}.get(failure)
                                    or "qa_verified_hold_synthesis")
        assert bool(ai.project_chain_verified(result, e["facts"], ctx["snapshot_sha256"])) == (failure is None)
        assert receipt["ceo_synthesis"]["decision"] == "hold"
        assert result["qa"]["ceo_draft_sha256"] == receipt["ceo_synthesis"]["proposal_sha256"]
    assert result["status"] == ("qa_verified_advice_only" if failure is None else "unverified")
    with get_session() as session:
        tasks = session.query(TaskModel).filter_by(trace_id=trace).all()
        assert len(tasks) == len(observed)
        assert len({t.id for t in tasks}) == len(tasks)


def test_project_six_roles_parallel_postgres_rounds_without_extra_calls(monkeypatch):
    """Check the PostgreSQL dispatch shape with a dual-round six-party barrier."""
    import hashlib
    import threading
    from types import SimpleNamespace
    from services.storage import db
    for name in ("ASHBEL_AI_SPECIALISTS_ENABLED", "ASHBEL_OWNER_DELIBERATION_ENABLED",
                 "ASHBEL_OWNER_CEO_SYNTHESIS_ENABLED"):
        monkeypatch.setenv(name, "true")
    e, ctx = event(), context()
    e["source_ref"] = "ashbelos:owner-console"
    report = {"status": "review_required", "pricing_source_version": "fixture"}
    ctx["project_spec_review"] = report
    e["facts"]["project_spec_review_sha256"] = hashlib.sha256(
        json.dumps(report, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    monkeypatch.setattr(db, "engine", SimpleNamespace(dialect=SimpleNamespace(name="postgresql")))
    barrier = threading.Barrier(6, timeout=3)
    observed = []
    def traced(role, event, context, trace_id, source):
        barrier.wait()
        rev = bool(source.get("deliberation"))
        observed.append((role, rev))
        return {"status": "completed_advice_only", "assessment": "fixture", "next_action": "check",
                "missing": [], "evidence_refs": source["allowed_refs"], "task_id": str(role) + str(rev),
                **({"revision_reason": "fixture"} if rev else {"peer_question": None})}
    monkeypatch.setattr(ai, "_traced", traced)
    monkeypatch.setattr(ai, "_traced_ceo_synthesis", Mock(return_value={"status": "failed"}))
    result = ai.run_for_owner_review(e, ctx, ai.ROLES, "fixture")
    assert len(observed) == 12
    assert result["deliberation"]["status"] == "blocked_ceo_synthesis"
    ai._traced_ceo_synthesis.assert_called_once()
