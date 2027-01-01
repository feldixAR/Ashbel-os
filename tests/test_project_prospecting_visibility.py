"""Owner-visible scoped prospecting does not replace the daily occurrence."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import uuid
from tests.test_owner_web import app, login, BASE
from services.business_events import runtime as rt
from services.business_events.owner_decisions import owner_tasks, outstanding_public_tasks
from services.storage.db import get_session
from services.storage.models.business_event import BusinessEventModel
from scheduler.management_review import read_daily_management_result, read_project_prospecting_result


def test_owner_overview_and_task_history_use_verified_scoped_receipt(app, monkeypatch):
    from api.routes import owner_chat
    from services.business_events import owner_decisions, openai_pilot
    from services.integrations import calendar, governing_spec
    import scheduler.management_review as management

    clock = datetime.now(ZoneInfo("Asia/Jerusalem"))
    today = clock.date().isoformat()
    yesterday = (clock.date() - timedelta(days=1)).isoformat()
    tomorrow = (clock.date() + timedelta(days=1)).isoformat()
    monkeypatch.setenv("BUSINESS_ID", "visibility-fixture")
    with get_session() as session:
        BusinessEventModel.__table__.create(session.get_bind())

    task_id = "b"*64
    opportunity_id = "c"*64
    def stored(kind, day, due, minute, *, correct_slot=True, audit=True, candidate=True):
        rid = uuid.uuid4().hex
        stamp = datetime.fromisoformat(day+"T07:00:00").replace(tzinfo=ZoneInfo("Asia/Jerusalem")) + timedelta(minutes=minute)
        facts = {"snapshot_sha256":"fixture-source","source_version":"10","spec_revision":"fixture-v1",
                 "tab_digests":{name:"digest" for name in ("לידים","תור עבודה","לוח בקרה")},
                 "lead_review":{key:0 for key in ("identified_records","active_unclosed_records","missing_next_action",
                       "missing_followup_date","dated_due_today","dated_overdue")}}
        task={"id":task_id,"internal_due":due,"subject":"synthetic project","next_action":"verify project need","owner":"sales"}
        row={"opportunity_id":opportunity_id,"project_name":"synthetic project","revenue_axis":"private_homes",
             "phase1_decision":"HOLD","internal_task":task}
        if kind == "project":
            facts.update(review_scope="prospecting",project_request_id=rid,
                         request_slot=day if correct_slot else tomorrow)
            key=f"project-review:{rid}"
        else:
            key=f"daily-plan:{day}"
        event=rt.ingest_event(dict(source="scheduled_management",source_event_id=key,event_type="source.snapshot",
                     source_ref="isolated-workbook",occurred_at=stamp.isoformat(),facts=facts))
        with get_session() as session:
            model=session.get(BusinessEventModel,event["id"])
            model.status="analyzed"; model.trace_id="fixture-trace"
            research=({"status":"screened_read_only","canonical_snapshot_sha256":"fixture-source",
                       "projection_audit":{"passed":audit},"revenue_axis_coverage":{"private_homes":{"status":"screened","candidate_count":1}},
                       "candidates":[row]} if candidate else {"status":"not_applicable","reason":"non_workday"})
            model.output={"source_fingerprint":"fixture-source","external_execution":False,
                          "independent_auditor":{"passed":True},"departments":{"sales":{}},
                          "public_opportunity_research":research,
                          "ceo_decision":{"public_opportunity_tasks":[task] if candidate else []}}
        return event["id"]

    stored("project",yesterday,yesterday,0)
    daily_id=stored("daily",today,today,0,candidate=False)
    stored("project",today,today,1)
    project_id=stored("project",today,today,2)
    stored("project",today,yesterday,3,correct_slot=False)
    stored("project",today,yesterday,4,audit=False)

    # Separate audit receipts: today's non-workday status remains unchanged.
    daily=read_daily_management_result(clock=clock)
    scoped=read_project_prospecting_result(clock=clock)
    assert daily["event_id"]==daily_id and daily["research_reason"]=="non_workday"
    assert scoped["event_id"]==project_id and scoped["qa_passed"]
    assert scoped["candidates"][0]["opportunity_id"]==opportunity_id
    assert scoped["business_acceptance"] is False
    assert read_project_prospecting_result(clock=clock+timedelta(days=1)) is None

    tasks=outstanding_public_tasks(today)
    assert len(tasks)==1 and tasks[0]["event_id"]==project_id and tasks[0]["due_date"]==yesterday
    tomorrow_tasks=outstanding_public_tasks(tomorrow)
    assert len(tomorrow_tasks)==1 and tomorrow_tasks[0]["due_date"]==yesterday
    assert "HOLD" in tomorrow_tasks[0]["status"]
    assert rt._previous_public_task_dates(tomorrow)=={task_id:yesterday}

    # Authentic browser entry point with isolated source services and real
    # event repository; no production writes or provider calls.
    context={"as_of_date_il":today,"snapshot_sha256":"fixture"}
    monkeypatch.setattr(owner_chat,"load_business_context",lambda:context)
    monkeypatch.setattr(governing_spec,"load_governing_spec",lambda:{})
    monkeypatch.setattr(owner_decisions,"overview",lambda ctx,spec,*,outstanding:
        {"date":today,"tasks":owner_tasks(ctx,outstanding=outstanding)})
    monkeypatch.setattr(calendar,"read_owner_day",lambda day:{"status":"fixture"})
    monkeypatch.setattr(openai_pilot,"budget_snapshot",lambda:{"status":"fixture"})
    # read_project_prospecting_result resolves read_daily_management_result
    # dynamically; accept the clock only once when the wrapper passes it in.
    monkeypatch.setattr(management,"read_daily_management_result",
        lambda **kwargs:read_daily_management_result(**{"clock":clock,**kwargs}))
    client=app.test_client()
    login(client)
    response=client.get("/api/owner/overview",base_url=BASE)
    assert response.status_code==200,response.json
    data=response.json["data"]
    assert data["daily_management_result"]["event_id"]==daily_id
    assert data["project_prospecting_result"]["event_id"]==project_id
    assert data["project_prospecting_result"]["candidates"][0]["opportunity_id"]==opportunity_id
    assert data["tasks"]["overdue"][0]["opportunity_id"]==opportunity_id


def test_project_result_reads_guard_and_axis_receipts_without_live_ledger(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from services.business_events import openai_pilot
    from scheduler.management_review import read_daily_management_result
    runtime=Mock()
    clock=datetime.now(ZoneInfo("Asia/Jerusalem"))
    budget_read=Mock(side_effect=AssertionError("history cannot query live budget"))
    monkeypatch.setattr(openai_pilot,"budget_snapshot",budget_read)
    guard=openai_pilot._ledger_summary([SimpleNamespace(action="research",
        output_data={"guard_micro_usd":850_000,"settled":False})]*5)
    runtime.get_source_event.return_value={"status":"blocked","facts":{},"output":{
        "public_opportunity_research":{"status":"blocked","reason":"openai_pilot_lifetime_limit",
            "revenue_axis_coverage":{"private_homes":{"status":"direct_scan_partial_no_qualified",
                "candidate_count":None,"direct_attempt_count":2,"remaining_url_count":5},
                "residential_buildings":{"status":"research_blocked"}},
            "research":{"pilot_guard_before_research":guard,
                "axis_failure_receipts":{"private_homes":{"reason":"openai_pilot_lifetime_limit",
                    "receipt_reused":False},
                    "residential_buildings":{"reason":"provider_response_failed"}},
                "axis_receipts":{"residential_buildings":{"method":"direct_discovery","search_calls":0}}}
        }}}
    result=read_daily_management_result(runtime=runtime,clock=clock)
    assert result["pilot_guard_before_research"]["research_admission_blockers"]==["guarded_amount_limit"]
    assert result["axes"]["private_homes"]["direct_attempt_count"]==2
    assert result["axes"]["private_homes"]["remaining_url_count"]==5
    assert result["axes"]["private_homes"]["observed_tool_calls"]==0
    # An uncertain provider failure cannot be mislabeled as zero paid calls
    # merely because the direct source reader itself did not call a tool.
    assert result["axes"]["residential_buildings"]["observed_tool_calls"] is None
    budget_read.assert_not_called()
