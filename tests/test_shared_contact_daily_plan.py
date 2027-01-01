"""Acceptance of the reported shared-channel daily-plan bug; synthetic data only."""
from copy import deepcopy
from datetime import date

import pytest

from services.integrations.business_source import (
    LEAD_HEADERS, WORK_HEADERS, _scheduled_lead_followups, context_plan, interpret_snapshot,
)
from api.routes.owner_chat_intent import call_queue_reply, previous_contacts
from api.routes.owner_chat import _task_page

TODAY = date(2026, 12, 29)


def lead(i, phone, due="2026-12-29", action="לחייג ללקוח", status="מעקב"):
    return {"_row": i + 1, "מזהה ליד": f"L{i}", "שם הלקוח": f"פרויקט {i}",
            "טלפון": phone, "תאריך פעולה": due, "פעולה הבאה": action,
            "סטטוס": status, "סיכום ומעקב": f"היסטוריה {i}"}


def pair(**kwargs):
    return [lead(1, "050-1234567"), lead(2, "+972501234567", **kwargs)]


def work(i, due="2026-12-29", action="לחייג ללקוח", status="פתוח"):
    return [f"פרויקט {i}", action, due, status, "לשכה", f"היסטוריית משימה {i}",
            f"'לידים'!A{i+1}", "מכירות"]


def snapshot(leads, works=(), today=TODAY):
    headers = [*LEAD_HEADERS, "טלפון", "תאריך פעולה", "הרשאת פנייה", "סטטוס אימות מקור"]
    return interpret_snapshot({"valueRanges": [
        {"values": [headers, *[[row.get(k, "") for k in headers] for row in leads]]},
        {"values": [list(WORK_HEADERS), *works, ["מעקבי לידים"]]},
    ]}, "fixture", f"{today.isoformat()}T09:00:00+02:00")


def priorities(context):
    return context_plan(context, limit=None)["priority_items"]


def one_review(items):
    assert len(items) == 1
    review = items[0]
    assert review["contact_identity_review"] is True
    assert review["kind"] == "internal"
    assert review["outreach_authorized"] is False
    assert not review.get("phone")
    assert {row["id"] for row in review["contact_alias_records"]} == {"L1", "L2"}
    return review


def test_dot_exact_reproduction():
    rows = pair()
    before = deepcopy(rows)
    found = _scheduled_lead_followups(rows, [], TODAY, "fixture")
    ctx = dict(health="read_ok", decisions=[], actions=[], lead_followups=found,
               capacity_state="confirmed")
    review = one_review(priorities(ctx))
    assert rows == before
    assert {r["recorded_due"] for r in review["contact_alias_records"]} == {"2026-12-29"}


@pytest.mark.parametrize("works", [
    [work(1)],
    [work(1), work(2)],
    [work(1, "2026-12-28")],
    [work(1, "2026-12-30"), work(2)],
])
def test_linked_work_and_followup_form_one_review(works):
    rows = pair()
    ctx = snapshot(rows, works)
    one_review(priorities(ctx))
    assert len(ctx["prospect_records"]) == 2
    assert {r["source_history"] for r in ctx["prospect_records"]} == {"היסטוריה 1", "היסטוריה 2"}
    assert call_queue_reply(ctx)[1] == 0
    assert len(_task_page(ctx, {}, "all_tasks")[1]) == 1


@pytest.mark.parametrize("kwargs", [
    {"due": "2026-12-30"}, {"due": "2026-12-28"},
    {"status": "סגור"}, {"status": "ממתין"}, {"action": "להמתין"},
])
def test_different_dates_and_held_records_keep_source_truth(kwargs):
    rows = pair(**kwargs)
    ctx = snapshot(rows)
    review = one_review(priorities(ctx))
    records = {r["id"]: r for r in review["contact_alias_records"]}
    assert records["L2"]["recorded_due"] == rows[1]["תאריך פעולה"]
    assert records["L2"]["recorded_status"] == rows[1]["סטטוס"]
    assert records["L2"]["recorded_action"] == rows[1]["פעולה הבאה"]
    assert records["L2"]["range"] == "'לידים'!A3:AE3"
    assert call_queue_reply(ctx)[1] == 0


def test_future_and_waiting_do_not_become_actionable():
    rows = [lead(1, "0501234567", due="2026-12-30"),
            lead(2, "+972501234567", status="ממתין")]
    assert not priorities(snapshot(rows))
    one_review(priorities(snapshot(rows, today=date(2026, 12, 30))))
    # A stale linked call on a closed/waiting CRM record must not re-open it.
    rows[0]["סטטוס"] = "סגור"
    assert not priorities(snapshot(rows, [work(1), work(2)]))


def test_independent_project_actions_not_suppressed_and_resolution_restores_calls():
    ctx = snapshot(pair(action="להכין הצעת מחיר"), [work(1, action="בדיקת מפרט")])
    items = priorities(ctx)
    assert {i["action"] for i in items if not i.get("contact_identity_review")} == {
        "להכין הצעת מחיר", "בדיקת מפרט"}
    one_review([i for i in items if i.get("contact_identity_review")])
    rows = pair()
    rows[1]["טלפון"] = "0501234568"  # source corrected after independent verification
    for row in rows:
        row.update({"הרשאת פנייה":"הסכמה מתועדת", "סטטוס אימות מקור":"מאומת"})
    ctx = snapshot(rows)
    assert len(priorities(ctx)) == 2
    assert call_queue_reply(ctx)[1] == 2


def test_stale_contact_cards_do_not_expose_unresolved_channel():
    ctx = snapshot(pair())
    old = {"last_answer": "פרויקט 1\n050-1234567\n\nפרויקט 2\n+972501234567"}
    assert previous_contacts(ctx, old) == {}


def test_daily_receipt_and_task_identity_remain_single_across_days():
    from api.routes.owner_chat import _task_key
    from services.business_events.owner_decisions import goal_progress

    rows = pair(due="2026-12-30")
    keys = set()
    for day in (TODAY, date(2026, 12, 30), date(2026, 12, 31)):
        ctx = snapshot(rows, [work(2, "2026-12-28")], today=day)
        # Minimal isolated, source-bound dashboard/policy fixture; no live source.
        ctx.update(source_freshness="verified_same_version", source_version="test-only",
                   dashboard_metrics={"status": "source_recorded_only",
                                      "snapshot_sha256": ctx["snapshot_sha256"]})
        spec = {"health": "read_ok", "revision": "1.15-fixture",
                "text": "שגרת עבודה להשגת היעד העסקי 31.12.2026 15.2.2027 10.5.2027 100,000"}
        items = priorities(ctx)
        review = one_review(items)
        keys.add(_task_key(review))
        plan = goal_progress(ctx, spec, items)["daily_action_plan"]
        assert len(plan["actions"]) == 1
        task = plan["actions"][0]
        assert task["execution"] == "internal_review_only" and not task["outreach_authorized"]
        assert {r["recorded_due"] for r in task["related_records"]} == {
            "2026-12-29", "2026-12-30"}
        assert "2026-12-28" in {t["recorded_due"] for t in task["related_tasks"]}
        assert plan["business_execution_verified"] is False
        page, seen = _task_page(ctx, {}, "all_tasks")
        assert len(seen) == 1 and "פרויקט 1 / פרויקט 2" in page
    assert len(keys) == 1


def test_independent_project_work_with_conversation_history_is_not_a_call():
    ctx = snapshot(pair(action="לבדוק מידות לאחר שיחה עם אדריכל"))
    items = priorities(ctx)
    assert len(items) == 2
    assert any(i["action"] == "לבדוק מידות לאחר שיחה עם אדריכל" for i in items)
    one_review([i for i in items if i.get("contact_identity_review")])
