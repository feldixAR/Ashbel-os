"""Phase 1 business acceptance regressions; in-memory fixtures, no live access."""
import datetime as dt
import json
import time
import urllib.error
import uuid
from unittest.mock import Mock
import pytest

from services.business_events.owner_decisions import owner_tasks, project_candidate
from services.integrations.calendar import read_owner_day
from services.integrations.business_source import _read_values

class Response:
    status=200
    def __init__(self,payload): self.payload=json.dumps(payload).encode()
    def __enter__(self): return self
    def __exit__(self,*args): pass
    def read(self,limit): return self.payload
    def iter_content(self,size): yield self.payload
    def raise_for_status(self): pass

def test_calendar_is_verified_get_not_internal_task_insertion(monkeypatch):
    from services.integrations import calendar
    monkeypatch.setattr(calendar,"_calendar_authorization",lambda:("fixture","business-fixture"))
    event={"id":"ev1","summary":"Meeting","start":{"dateTime":"2027-01-03T09:00:00+02:00"},"end":{"dateTime":"2027-01-03T10:00:00+02:00"}}
    get=Mock(return_value=Response({"items":[event]}))
    report=read_owner_day("2027-01-03",opener=get)
    assert report["status"]=="read_ok" and not report["calendar_written"]
    assert report["events"][0]["event_id"]=="ev1"
    req=get.call_args.args[0]
    assert req.get_method()=="GET" and "timeMin=" in req.full_url
    def denied(req,timeout): raise urllib.error.HTTPError(req.full_url,403,"denied",None,None)
    assert read_owner_day("2027-01-03",opener=denied)["status"]=="permission_not_verified"

def test_owner_tasks_grouping_and_projection_use_current_evidence_only():
    def row(i, due, status="פתוח", disposition="actionable", fingerprint="fixture"):
        return {"subject":"fixture","action":"internal check","due_date":due,"status":status,"disposition":disposition,
                "evidence":{"snapshot_sha256":fingerprint,"range":f"row-{i}"}}
    c={"snapshot_sha256":"fixture","as_of_date_il":"2027-01-03",
       "actions":[row(1,"2027-01-03"),row(2,"2027-01-02"),row(3,None,"חדש"),row(4,"2027-01-04"),
                  row(5,"2027-01-03",fingerprint="stale"),row(6,None,disposition="completed")],
       "lead_followups":[row(1,"2027-01-03")]}
    groups=owner_tasks(c)
    assert all(len(v)==1 for v in groups.values())
    candidate=project_candidate({"opportunity_id":"fixture","ready_for_approval":False,"approval_draft":"ineligible",
                    "contact_route":{"status":"unverified","private_phone":"hidden"},"scope_evidence":"source",
                    "internal_task":{"owner":"sales","internal_due":"2027-01-03"}})
    assert "approval_draft" not in candidate and "private_phone" not in candidate["contact_route"]
    assert candidate["scope_evidence"]=="source" and candidate["internal_task"]["owner"]=="sales"

@pytest.mark.parametrize("denial_at,changed",[(1,False),(2,False),(1,True),(2,True)])
def test_drive_403_uses_two_full_verified_content_reads(monkeypatch,denial_at,changed):
    from tests.test_sheet_snapshot import metadata, fixture
    from google.oauth2.service_account import Credentials
    import requests
    monkeypatch.setenv("ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON",json.dumps({"type":"service_account","token_uri":"https://oauth2.googleapis.com/token"}))
    credentials=Mock(token="fixture-token")
    monkeypatch.setattr(Credentials,"from_service_account_info",lambda *a,**k:credentials)
    calls={"drive":0,"metadata":0,"values":0}
    def get(url,**kwargs):
        if "drive/v3" in url:
            calls["drive"]+=1
            if calls["drive"]==denial_at:
                response=requests.Response();response.status_code=403
                raise requests.HTTPError(response=response)
            return Response({"version":"1","modifiedTime":"2026-12-31T00:00:00Z"})
        if "batchGet" in url:
            calls["values"]+=1
            rows=fixture()
            if changed and calls["values"]==2: rows[0]["values"][1][0]="changed"
            return Response({"valueRanges":rows})
        calls["metadata"]+=1
        return Response({**metadata(),"spreadsheetId":"fixture"})
    monkeypatch.setattr(requests,"get",get)
    if changed:
        with pytest.raises(ValueError,match="source_content_changed"):
            _read_values("fixture")
    else:
        result=_read_values("fixture")
        assert result["source_version_kind"]=="verified_content_hash"
        assert result["source_updated_at"] is None
    assert calls["metadata"]==calls["values"]==2

@pytest.mark.parametrize("general,verdicts,expected_ready,expected_rejected",
 [(True,[True,False],1,1),(False,[True,False],0,1),(True,[True],0,0)])
def test_candidate_specific_qa_trace(general,verdicts,expected_ready,expected_rejected,monkeypatch):
    from services.storage.db import create_all_tables
    from services.business_events import ai_specialists
    from services.business_events.owner_decisions import phase1_approval_packet,apply_phase1_qa
    from tests.test_public_opportunities import context
    create_all_tables()
    ctx=context();eid=str(uuid.uuid4())
    rows=[{"opportunity_id":str(i+1)*64,"project_name":f"fixture-{i}","city":"פתח תקווה",
            "revenue_axis":axis,"source_url":f"https://example.test/{i}","scope_evidence":"fixture",
            "contact_route":{"permission_verified":True,"can_send":False},"commercial_evidence":{"verified":True},
            "approval_draft":"fixture only","phase1_decision":"QUALIFIED","ready_for_approval":False}
            for i,axis in enumerate(("private_homes","residential_buildings"))]
    research={"candidates":rows};packet=phase1_approval_packet(research,ctx)
    class Answer(str):
        provider="openai";measured_usage={"input_tokens":1,"output_tokens":1};actual_model="fixture";stop_reason="completed"
        provider_response_id="fixture-"+eid
    answer=Answer(json.dumps({"passed":general,"reason":"fixture","candidate_verdicts":[
        {"index":i,"passed":v,"reason":"fixture"} for i,v in enumerate(verdicts)]}))
    monkeypatch.setattr(ai_specialists,"_invoke_model",lambda *a,**k:answer)
    qa=ai_specialists._traced_qa({"id":eid,"source_ref":"fixture"},eid,
             {"phase1_approval_packet":packet,"source_fingerprint":ctx["snapshot_sha256"]},{"sales":{"assessment":"fixture"}})
    ready=apply_phase1_qa(research,ctx,{"status":"qa_verified_advice_only" if general else "unverified",
          "qa":qa,"source_fingerprint":ctx["snapshot_sha256"]},eid)
    assert len(ready)==expected_ready
    assert sum(r.get("phase1_qa_outcome")=="rejected" for r in rows)==expected_rejected
    assert all(not r["contact_route"]["can_send"] for r in rows)


def test_focus_receipt_reused_is_not_new_discovery(monkeypatch):
    """Owner clicking twice sees a candidate once; reuse doesn't claim new effort."""
    from tests.test_phase1_final_batch import AREA, ROOT, FEED, fixture_csv
    from tests.test_public_opportunities import context
    from skills.bonim_public_map import scan
    from services.business_events import openai_responses, research_receipt
    from zoneinfo import ZoneInfo
    day=dt.datetime.now(ZoneInfo("Asia/Jerusalem")).date()
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS","bonim-beisrael.com")
    monkeypatch.setenv("ASHBEL_OPENAI_PILOT_ENABLED","false")
    batch=scan(fixture_csv(day),FEED,AREA,day)
    assert batch["candidates"]
    receipt={"method":"direct_structured_scan","signals":[],"consulted_urls":{ROOT,FEED},
        "search_calls":0,"structured_sources":[batch],"source_checks":{},"direct_source_lineage":{},
        "discovery_blocked_reason":"public_research_source_focus_direct_only","direct_revalidation_status":"structured_source_scanned"}
    monkeypatch.setattr(research_receipt,"research_once",Mock(side_effect=[{**receipt,"reused":False},{**receipt,"reused":True}]))
    first=openai_responses.screen_live_opportunities(context(),AREA,axis="private_homes",source_focus="bonim-beisrael.com")
    second=openai_responses.screen_live_opportunities(context(),AREA,axis="private_homes",source_focus="bonim-beisrael.com")
    assert first["candidates"] and not second["candidates"]
    assert second["reason"]=="focused_receipt_reused_no_new_scan"
    assert second["revenue_axis_coverage"]["private_homes"]["new_discovery_completed"] is False
    assert first["source_performance"]["actual_profit"] is None
    assert first["source_performance"]["current_source_funnel"]
