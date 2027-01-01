"""Synthetic Sheets evidence; no network, credentials or customer records."""
import copy
from unittest.mock import patch

import pytest

from services.integrations.business_source import (
    WORK_HEADERS, LEAD_HEADERS, PILOT_RANGE, PILOT_SUBJECT,
    interpret_snapshot, load_business_context, context_plan,
)


def fixture():
    return {"valueRanges": [
        {"values": [list(LEAD_HEADERS), ["דוגמה סינתטית", "synthetic-1", "טיוטה מאושרת", "בדיקה", "לא נשלח"]]},
        {"values": [list(WORK_HEADERS),
                    ["ספק סינתטי", "הכשרת ספק חלופי", "2026-11-16", "ספק חסום", "בעלים", "אין יכולת תמחור", "fixture:capacity", "תפעול"],
                    ["פרויקט סינתטי", "תמחור מתקדם", "", "ממתין לאולם", "בעלים", "בחירת מפרט", "fixture:spec", "תפעול"],
                    ["שיווק", "הרחבת לידים", "", "פתוח", "בעלים", "", "fixture:growth", "שיווק"],
                    ["מעקבי לידים — מתעדכן אוטומטית מהלידים לפי תאריך פעולה"],
                    ["שם לקוח", "טלפון", "מועד חזרה", "פעולה ב־CRM", "הערות אחרונות"],
                    ["לא משימה נוספת", "000", "", "", ""]]},
    ]}


def snapshot():
    return interpret_snapshot(fixture(), "synthetic-sheet-identifier", "2026-11-16T12:00:00+00:00")


def test_bounded_source_evidence_and_idempotent_fingerprint():
    result = snapshot()
    assert result["work_count"] == 3  # dynamic CRM section is not another queue
    assert result["snapshot_sha256"] == snapshot()["snapshot_sha256"]
    assert result["source_updated_at"] is None
    assert result["source_freshness"] == "not_verified"
    assert result["decisions"][0]["evidence"]["range"] == "'תור עבודה'!A2:H2"
    assert result["lead_count"] == 1


def test_capacity_spec_delivery_and_money_boundaries():
    result = snapshot()
    assert result["lead_acquisition_allowed"] is False
    assert {d["code"] for d in result["decisions"]} == {"supplier_capacity_blocked", "specification_pending"}
    plan = context_plan(result)
    assert [a["action"] for a in plan["priority_items"]] == ["הכשרת ספק חלופי"]
    assert "קיבולת" in plan["top_action"]
    assert result["financial_truth"]["collected_commission_ils"] is None
    assert result["delivery_truth"] == "approved_draft_is_not_sent"


def test_schema_and_missing_boundary_fail_closed():
    data = fixture()
    data["valueRanges"][1]["values"] = data["valueRanges"][1]["values"][:4]
    with pytest.raises(ValueError, match="boundary_missing"):
        interpret_snapshot(data, "synthetic", "2026-11-16T12:00:00+00:00")
    data = fixture()
    data["valueRanges"][0]["values"][0][0] = "unknown header"
    with pytest.raises(ValueError, match="schema_mismatch"):
        interpret_snapshot(data, "synthetic", "2026-11-16T12:00:00+00:00")


def test_duplicate_and_truncated_sources_rejected():
    data = fixture()
    data["valueRanges"][0]["values"].append(copy.copy(data["valueRanges"][0]["values"][1]))
    with pytest.raises(ValueError, match="duplicate_lead_ids"):
        interpret_snapshot(data, "synthetic", "2026-11-16T12:00:00+00:00")
    data = fixture()
    data["valueRanges"][0]["values"] *= 600
    with pytest.raises(ValueError):
        interpret_snapshot(data, "synthetic", "2026-11-16T12:00:00+00:00")


def test_disabled_and_unconfigured_do_not_contact_google(monkeypatch):
    monkeypatch.setenv("ASHBEL_SOURCE_CONTEXT_ENABLED", "false")
    with patch("services.integrations.business_source._read_values") as remote:
        assert load_business_context()["health"] == "disabled"
        monkeypatch.setenv("ASHBEL_SOURCE_CONTEXT_ENABLED", "true")
        monkeypatch.delenv("ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON", raising=False)
        assert load_business_context()["health"] == "not_configured"
        remote.assert_not_called()


def test_provider_error_is_redacted_and_never_falls_back_to_optimistic_plan(monkeypatch):
    monkeypatch.setenv("ASHBEL_SOURCE_CONTEXT_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_SOURCE_SPREADSHEET_ID", "synthetic-sheet-identifier")
    monkeypatch.setenv("ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON", "synthetic-not-a-credential")
    with patch("services.integrations.business_source._read_values", side_effect=RuntimeError("SECRET")):
        context = load_business_context()
    assert context["health"] == "unavailable"
    assert "SECRET" not in str(context)
    assert context_plan(context)["priority_items"] == []


def test_existing_daily_plan_uses_source_without_local_crm(monkeypatch):
    monkeypatch.setenv("ASHBEL_SOURCE_CONTEXT_ENABLED", "true")
    from services.crm.daily_plan import build_daily_plan
    with patch("services.integrations.business_source.load_business_context", return_value=snapshot()), \
         patch("services.crm.daily_plan._load_active_deals", side_effect=AssertionError("duplicate CRM read")):
        plan = build_daily_plan().to_dict()
    assert plan["business_context"]["health"] == "read_ok"
    assert plan["pipeline_value"] is None
    assert plan["total_deals"] is None
    assert plan["total_leads"] == 1


def test_source_change_changes_fingerprint():
    data = fixture()
    data["valueRanges"][1]["values"][1][1] = "בדיקת קיבולת חדשה"
    assert interpret_snapshot(data, "synthetic", "2026-11-16T12:00:00+00:00")["snapshot_sha256"] != snapshot()["snapshot_sha256"]


@pytest.mark.parametrize(("result", "evidence_complete", "state", "disposition"), [
    ("ממתין לנתונים", False, "waiting", "actionable"),
    ("עצור — מרווח או תזרים", True, "stopped", "needs_review"),
    ("מוכן לבדיקת מנכ״ל", False, "unverified", "needs_review"),
    ("מוכן לבדיקת מנכ״ל", True, "ready_for_review", "actionable"),
])
def test_pilot_decision_uses_live_gate_without_granting_execution(
        result, evidence_complete, state, disposition):
    data = fixture()
    data["valueRanges"][1]["values"].insert(1, [
        PILOT_SUBJECT, "לקלוט הצעת ייצור", "2026-11-16", "פתוח",
        "בעלים", "", "fixture:pilot", "רכש",
    ])
    checks = ["מתועד"] * 4 + ["הוזן", "הוזנה", "חיובי"]
    if not evidence_complete:
        checks[2] = "חסר"
    data["valueRanges"].append({"values": [
        ["שער החלטה — פיילוט מעוז", "קלט מאומת", "מצב"],
        *[["בדיקה סינתטית", "", status] for status in checks],
        ["הכרעת מערכת", result],
    ]})

    context = interpret_snapshot(data, "synthetic", "2026-11-16T12:00:00+00:00")
    plan = context_plan(context)
    pilot = context["actions"][0]

    assert pilot["pilot_gate"]["state"] == state
    assert pilot["pilot_gate"]["evidence"]["range"] == PILOT_RANGE
    assert pilot["disposition"] == disposition
    assert context["permissions"] == "read_only_no_external_actions"
    assert plan["recommendations_only"] is True
    assert (pilot in plan["priority_items"]) == (disposition == "actionable")
    if state == "ready_for_review":
        assert "להכרעת מנכ״ל" in pilot["action"]


def test_closed_supplier_task_does_not_block_new_capacity():
    data = fixture()
    data["valueRanges"][1]["values"][1][3] = "הושלם"
    context = interpret_snapshot(data, "synthetic", "2026-11-16T12:00:00+00:00")
    assert context["capacity_state"] == "unknown"
    assert context["lead_acquisition_allowed"] is False


def test_unknown_capacity_never_becomes_permission():
    data = fixture()
    row = data["valueRanges"][1]["values"][1]
    row[0:6] = ["מועמדים לספקים", "בדיקת חלופה", "", "פתוח", "בעלים", "טרם נוצר קשר או הוכשרה חלופה"]
    context = interpret_snapshot(data, "synthetic", "2026-11-16T12:00:00+00:00")
    assert context["capacity_state"] == "unknown"
    assert context["lead_acquisition_allowed"] is False
    row[3] = "קיבולת ספק מאומתת"
    assert interpret_snapshot(data, "synthetic", "2026-11-16T12:00:00+00:00")["capacity_state"] == "confirmed"


def test_negative_approval_is_not_approval():
    data = fixture()
    data["valueRanges"][1]["values"][2][3] = "מפרט טרם אושר"
    result = interpret_snapshot(data, "synthetic", "2026-11-16T12:00:00+00:00")
    assert any(d["code"] == "specification_pending" for d in result["decisions"])
    assert "תמחור מתקדם" not in [a["action"] for a in context_plan(result)["priority_items"]]


def test_proposal_facts_exclude_unprepared_and_report_truncation():
    data = fixture()
    headers = data["valueRanges"][0]["values"][0]
    headers.append("מצב הצעת מחיר")
    data["valueRanges"][0]["values"][1].append("טרם הוכנה")
    for i in range(27):
        data["valueRanges"][0]["values"].append(["לקוח סינתטי", f"s-{i}", "בטיפול", "בדיקה", "", "טיוטה מאושרת"])
    context = interpret_snapshot(data, "synthetic", "2026-11-16T12:00:00+00:00")
    assert context["proposal_lead_facts_total"] == 27
    assert context["proposal_lead_facts_truncated"] == 2
    assert len(context["proposal_lead_facts"]) == 25
    assert all(x["proposal_status"] == "טיוטה מאושרת" and x["delivery"] == "not_verified" for x in context["proposal_lead_facts"])


def test_command_daily_plan_uses_read_only_context(monkeypatch):
    monkeypatch.setenv("ASHBEL_SOURCE_CONTEXT_ENABLED", "true")
    from services.execution.executor import _handle_daily_plan
    with patch("services.integrations.business_source.load_business_context", return_value=snapshot()), \
         patch("engines.outreach_engine.outreach_engine.build_daily_summary", side_effect=AssertionError("old CRM")):
        result = _handle_daily_plan(None)
    assert result.success is True
    assert result.output["business_context"]["health"] == "read_ok"
    assert [x["action"] for x in result.output["priority_items"]] == ["הכשרת ספק חלופי"]


def test_scheduler_uses_same_context_and_no_outreach(monkeypatch):
    monkeypatch.setenv("ASHBEL_SOURCE_CONTEXT_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_BUSINESS_EVENTS_ENABLED", "true")
    from scheduler.revenue_scheduler import _job_daily_plan
    source = snapshot()
    source.update(source_freshness="verified_same_version", source_version="10",
                  source_coverage={name: {"sha256": "digest", "range_count": 2}
                                   for name in ("לידים", "תור עבודה", "לוח בקרה")})
    spec = {"health": "read_ok", "revision": "v1"}
    # Test scheduler wiring separately from the real management gate/persistence
    # (covered by test_management_review_gate and test_business_events).
    with patch("services.integrations.business_source.load_business_context", return_value=source) as read, \
         patch("services.integrations.governing_spec.load_governing_spec", return_value=spec) as policy, \
         patch("scheduler.management_review.run_management_review", return_value={"status": "review_required"}) as review, \
         patch("engines.outreach_engine.outreach_engine.build_daily_summary", side_effect=AssertionError("old CRM")) as legacy, \
         patch("events.event_bus.event_bus.publish") as publish, \
         patch("scheduler.revenue_scheduler._record_last_run") as record:
        assert _job_daily_plan() == {"status": "review_required"}
    policy.assert_called_once_with()
    read.assert_called_once_with()
    review.assert_called_once_with({**source, "governing_spec": spec})
    legacy.assert_not_called()
    publish.assert_called_once()
    assert publish.call_args.kwargs["payload"]["plan"]["business_context"]["health"] == "read_ok"
    record.assert_called_once_with("daily_plan")


def test_scheduler_does_not_publish_when_management_gate_blocks(monkeypatch):
    monkeypatch.setenv("ASHBEL_SOURCE_CONTEXT_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_BUSINESS_EVENTS_ENABLED", "true")
    from scheduler.revenue_scheduler import _job_daily_plan
    denied = {"status": "blocked", "reason": "source_unverified"}
    with patch("services.integrations.business_source.load_business_context", return_value=snapshot()), \
         patch("services.integrations.governing_spec.load_governing_spec", return_value={"health": "read_ok", "revision": "v1"}), \
         patch("scheduler.management_review.run_management_review", return_value=denied), \
         patch("events.event_bus.event_bus.publish") as publish, \
         patch("scheduler.revenue_scheduler._record_last_run"):
        assert _job_daily_plan() == denied
    publish.assert_not_called()


def test_scheduler_blocks_before_crm_if_live_policy_unavailable(monkeypatch):
    monkeypatch.setenv("ASHBEL_SOURCE_CONTEXT_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_BUSINESS_EVENTS_ENABLED", "true")
    from scheduler.revenue_scheduler import _job_daily_plan
    with patch("services.integrations.business_source.load_business_context", side_effect=AssertionError("unverified policy")) as read, \
         patch("services.integrations.governing_spec.load_governing_spec", return_value={"health": "unavailable"}) as policy, \
         patch("scheduler.management_review.run_management_review") as review, \
         patch("events.event_bus.event_bus.publish") as publish, \
         patch("scheduler.revenue_scheduler._record_last_run"):
        assert _job_daily_plan() == {"status": "blocked", "reason": "governing_spec_unavailable", "preexecution_blocked": True}
    policy.assert_called_once_with()
    read.assert_not_called()
    review.assert_not_called()
    publish.assert_not_called()


def test_supplier_remediation_is_not_customer_spec_and_ranks_first():
    data = fixture()
    rows = data["valueRanges"][1]["values"]
    supplier = rows.pop(1)
    supplier[1] = "הכשרת חלופה ובדיקת יכולת תמחור"
    supplier[3] = "פתוח"
    supplier[5] = "מועמדים טרם נוצר קשר; לקוחות ממתינים לביקור באולם"
    # Put remediation after ten other valid tasks: the 10-item projection must
    # still promote capacity, without confusing incidental showroom notes.
    for i in range(11):
        rows.insert(1, [f"תפעול סינתטי {i}", "בדיקה פנימית", "", "פתוח", "בעלים", "", "fixture:other", "תפעול"])
    rows.insert(14, supplier)
    context = interpret_snapshot(data, "synthetic", "2026-11-16T12:00:00+00:00")
    task = next(a for a in context["actions"] if a["kind"] == "supplier")
    assert context["capacity_state"] == "unknown"
    assert task["disposition"] == "actionable"
    assert task["blocked_reasons"] == []
    assert not any(d["code"] == "specification_pending" and d["subject"] == task["subject"] for d in context["decisions"])
    assert context_plan(context)["priority_items"][0] == task


def test_future_waiting_and_review_tasks_preserved_but_not_proposed_now():
    data = fixture()
    rows = data["valueRanges"][1]["values"]
    rows.insert(1, ["פרויקט סינתטי עתידי", "שיחת המשך", "25.11.2026 15:00", "פתוח", "בעלים", "", "fixture:future", "מכירות"])
    rows.insert(2, ["פרויקט בבדיקה", "בדיקת מסמך", "", "לא מאומת", "בעלים", "", "fixture:review", "מכירות"])
    rows.insert(3, ["מסמכים כלליים", "סידור מסמכים", "", "פתוח", "בעלים", "כולל חומר של אולם ובחירת מפרט", "fixture:docs", "ידע"])
    rows.insert(4, ["לקוח בהשהיה", "לפתוח מחדש רק בעקבות תגובה", "", "העסקה בהשהיה תפעולית", "בעלים", "", "fixture:hold", "מכירות"])
    context = interpret_snapshot(data, "synthetic", "2026-11-16T12:00:00+00:00")
    disposition = {a["subject"]: a["disposition"] for a in context["actions"]}
    assert disposition["פרויקט סינתטי עתידי"] == "future"
    assert disposition["פרויקט בבדיקה"] == "needs_review"
    assert disposition["פרויקט סינתטי"] == "waiting"
    assert disposition["מסמכים כלליים"] == "actionable"
    assert disposition["לקוח בהשהיה"] == "waiting"
    assert len(context["actions"]) == 7
    assert {a["subject"] for a in context_plan(context)["priority_items"]} == {"ספק סינתטי", "מסמכים כלליים"}


def test_new_demand_held_but_existing_followup_not_held_by_capacity():
    data = fixture()
    rows = data["valueRanges"][1]["values"]
    rows.insert(1, ["משפחת דוגמה", "שיחת המשך להצעה קיימת", "2026-11-15", "פתוח", "בעלים", "", "fixture:existing", "מכירות"])
    rows.insert(2, ["לקוחות חדשים", "טיפול בליד חדש", "", "פתוח", "בעלים", "", "fixture:new", "מכירות"])
    context = interpret_snapshot(data, "synthetic", "2026-11-16T12:00:00+00:00")
    assert next(a for a in context["actions"] if a["subject"] == "לקוחות חדשים")["disposition"] == "blocked"
    assert any(a["subject"] == "משפחת דוגמה" for a in context_plan(context)["priority_items"])


def test_due_dates_use_jerusalem_and_completed_tasks_keep_evidence():
    data = fixture()
    data["valueRanges"][1]["values"][1][2] = "17.11.2026"
    context = interpret_snapshot(data, "synthetic", "2026-11-16T23:00:00+00:00")
    assert context["as_of_date_il"] == "2026-11-17"
    assert context["actions"][0]["disposition"] == "actionable"
    data["valueRanges"][1]["values"][1][3] = "הושלם"
    context = interpret_snapshot(data, "synthetic", "2026-11-16T12:00:00+00:00")
    assert context["actions"][0]["disposition"] == "completed"
    assert context["actions"][0]["evidence"]["range"] == "'תור עבודה'!A2:H2"


@pytest.mark.parametrize("action", ["revenue_insights", "bottleneck_analysis", "next_best_action", "generate_report", "compound_analysis"])
def test_ceo_source_actions_never_use_old_crm(monkeypatch, action):
    from types import SimpleNamespace
    from agents.departments.executive.ceo_agent import CEOAgent
    monkeypatch.setenv("ASHBEL_SOURCE_CONTEXT_ENABLED", "true")
    data = fixture()
    data["valueRanges"][1]["values"][1][3] = "פתוח"
    data["valueRanges"][1]["values"][1][5] = "טרם הוכשרה חלופה"
    source = interpret_snapshot(data, "synthetic", "2026-11-16T12:00:00+00:00")
    task_type = "summarization" if action == "generate_report" else "strategy" if action == "compound_analysis" else "revenue"
    task = SimpleNamespace(id="synthetic-task", type=task_type, action=action)
    with patch("services.integrations.business_source.load_business_context", return_value=source) as load, \
         patch("engines.revenue_engine.revenue_snapshot", side_effect=AssertionError("old CRM")), \
         patch("engines.reporting_engine.daily_summary", side_effect=AssertionError("old report")):
        result = CEOAgent().execute(task)
    assert result.success is True
    assert result.output["business_context"]["capacity_state"] == "unknown"
    assert result.output["pipeline_value"] is None
    assert result.output["collected_commission_ils"] is None
    load.assert_called_once()
    assert "פנה אליהם היום" not in result.message
    expected = {"revenue_insights": "insights", "bottleneck_analysis": "bottlenecks", "next_best_action": "next_actions", "generate_report": "report", "compound_analysis": "plan"}
    assert expected[action] in result.output


@pytest.mark.parametrize("action", ["revenue_insights", "bottleneck_analysis", "next_best_action", "generate_report", "compound_analysis"])
def test_ceo_without_provider_is_blocked(monkeypatch, action):
    from types import SimpleNamespace
    from agents.departments.executive.ceo_agent import CEOAgent
    monkeypatch.setenv("ASHBEL_SOURCE_CONTEXT_ENABLED", "true")
    monkeypatch.delenv("ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON", raising=False)
    task_type = "summarization" if action == "generate_report" else "strategy" if action == "compound_analysis" else "revenue"
    task = SimpleNamespace(id="synthetic-task", type=task_type, action=action)
    with patch("engines.revenue_engine.revenue_snapshot", side_effect=AssertionError("old CRM")), \
         patch("engines.reporting_engine.daily_summary", side_effect=AssertionError("old report")):
        result = CEOAgent().execute(task)
    assert result.success is False
    assert result.output["blocked"] is True
    assert result.output["error"] == "business_source_unavailable"
    assert result.output["pipeline_value"] is None


def test_ceo_disabled_keeps_existing_revenue_and_report_paths(monkeypatch):
    from types import SimpleNamespace
    from agents.departments.executive.ceo_agent import CEOAgent
    monkeypatch.setenv("ASHBEL_SOURCE_CONTEXT_ENABLED", "false")
    ceo = CEOAgent()
    with patch.object(ceo, "_source_action", side_effect=AssertionError("source disabled")), \
         patch("engines.revenue_engine.revenue_snapshot", return_value=SimpleNamespace(next_actions=[])) as old, \
         patch("engines.reporting_engine.daily_summary", return_value={"legacy": True}) as summary, \
         patch("engines.reporting_engine.build_text_report", return_value="legacy report"):
        result = ceo.execute(SimpleNamespace(type="revenue", action="next_best_action", id="synthetic"))
        report = ceo.execute(SimpleNamespace(type="summarization", action="generate_report", id="synthetic"))
    old.assert_called_once()
    summary.assert_called_once()
    assert result.success is True
    assert report.output["report"] == "legacy report"


def test_scheduled_review_reads_policy_before_crm_and_blocks_if_unavailable(monkeypatch):
    monkeypatch.setenv("ASHBEL_SOURCE_CONTEXT_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_BUSINESS_EVENTS_ENABLED", "true")
    from scheduler.revenue_scheduler import _job_daily_plan
    with patch("services.integrations.governing_spec.load_governing_spec", return_value={"health": "unavailable"}), \
         patch("services.integrations.business_source.load_business_context") as load, \
         patch("scheduler.revenue_scheduler._record_last_run"):
        result = _job_daily_plan()
    assert result == {"status": "blocked", "reason": "governing_spec_unavailable", "preexecution_blocked": True}
    load.assert_not_called()


def test_dated_customer_followup_precedes_supplier_and_waiting_is_not_promoted():
    data = fixture()
    headers = data["valueRanges"][0]["values"][0]
    # Explicit headers for the two fields referenced below.
    if "תאריך פעולה" not in headers:
        headers.append("תאריך פעולה")
    if "הרשאת פנייה" not in headers:
        headers.append("הרשאת פנייה")
    for name, identifier, status, action in [
            ("חזרה אמיתית", "due-id", "פתוח", "חזרה מוסכמת"),
            ("בהמתנה", "wait-id", "בהמתנה", "להמתין"),
            ("סגור", "closed-id", "לא רלוונטי — סגור", "לא לפנות")]:
        values = {"שם הלקוח": name, "מזהה ליד": identifier, "סטטוס": status,
                  "פעולה הבאה": action, "תאריך פעולה": "2026-11-16",
                  "הרשאת פנייה": "הסכמה מתועדת" if identifier == "due-id" else ""}
        data["valueRanges"][0]["values"].append([values.get(header, "") for header in headers])
    context = interpret_snapshot(data, "synthetic", "2026-11-16T12:00:00+00:00")
    priorities = context_plan(context)["priority_items"]
    assert priorities[0]["subject"] == "חזרה אמיתית"
    assert not any(item["subject"] in ("בהמתנה", "סגור") for item in priorities)


def test_explicit_marketing_pause_overrides_confirmed_capacity():
    data = fixture()
    rows = data["valueRanges"][1]["values"]
    rows[1][3], rows[1][5] = "קיבולת מאומתת", ""
    rows[3][3] = "שיווק יזום מושהה"
    context = interpret_snapshot(data, "synthetic", "2026-11-16T12:00:00+00:00")
    assert context["capacity_state"] == "confirmed"
    assert not context["lead_acquisition_allowed"]


@pytest.mark.parametrize("action,expected", [
    ("existing task", "idle"),
    ("existing task\n[ashbel-project-review:" + "a" * 32 + "]", "request"),
    ("[ashbel-project-review:" + "a" * 32 + ":prospecting]", "request"),
    ("[ashbel-project-review:" + "a" * 32 + ":prospecting] send", "blocked"),
    ("[ashbel-project-review:" + "a" * 32 + "]\n[ashbel-project-review:" + "b" * 32 + "]", "blocked"),
])
def test_project_probe_is_only_a_small_routing_hint(monkeypatch, action, expected):
    from scheduler.management_review import PROJECT_SUBJECT
    from services.integrations import business_source as bs
    monkeypatch.setenv("ASHBEL_SOURCE_CONTEXT_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_SOURCE_SPREADSHEET_ID", "synthetic-spreadsheet-id")
    monkeypatch.setenv("ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON", "synthetic")
    rows = [list(bs.WORK_HEADERS[:4]), [PROJECT_SUBJECT, action, "", "פתוח"],
            [bs.WORK_SECTION_END]]
    with patch.object(bs, "_read_values", return_value={"values": rows}) as read:
        result = bs.project_request_probe()
    assert result["status"] == expected
    if expected == "request":
        assert result["request_id"] == "a" * 32
    read.assert_called_once_with("synthetic-spreadsheet-id", project_probe=True)
