"""Dot 15:41 acceptance reproductions. Synthetic fixtures, no live services."""
from datetime import date, timedelta
import hashlib
import json
from types import SimpleNamespace as NS
from unittest.mock import MagicMock
import pytest

from tests.test_shared_contact_daily_plan import lead, TODAY
from tests.test_public_opportunities import SIGNAL, AREA, context
from tests.test_owner_web import app, login, new, send, BASE
from services.integrations.business_source import _scheduled_lead_followups, context_plan
from api.routes.owner_chat_intent import call_queue_reply, previous_contacts
from engines.lead_acquisition_engine import screen_existing_prospects, review_public_opportunities
from services.business_events import openai_responses as research
from api.routes import owner_web, owner_chat
from api.middleware import ok


@pytest.mark.parametrize("consent,expected", [("בוטלה","blocked"),("לא מעוניין","blocked"),
    ("לא מאושר","needs_review"),("","needs_review"),("הסכמה מתועדת","actionable")])
def test_contact_gate(consent, expected):
    row = {**lead(1,"0500000001"), "הרשאת פנייה":consent, "סטטוס אימות מקור":"מאומת"}
    items = _scheduled_lead_followups([row], [], TODAY, "fixture")
    ctx = dict(health="read_ok", decisions=[], capacity_state="confirmed", actions=[], lead_followups=items)
    assert items[0]["contact_gate"] == expected
    assert items[0]["history"] == row["סיכום ומעקב"] and items[0]["due_date"] == TODAY.isoformat()
    reply,n = call_queue_reply(ctx)
    assert ("0500000001" in reply) == (expected == "actionable")
    old = {"last_answer": "פרויקט 1\n0500000001"}
    assert bool(previous_contacts(ctx,old)) == (expected == "actionable")
    assert any(t["kind"] == "customer" for t in context_plan(ctx)["priority_items"]) == (expected=="actionable")


def test_rank_actual_demand_before_old_hot_label():
    rows = [dict(id=str(i), name=f"fixture-{i}", city=AREA[0], status="חדש", relevance="חם",
                 stage="שלד", work_type=t, contact_permission=p)
            for i,t,p in [(1,"חשמל","בוטלה"),(2,"ריצוף",""),(3,"פרגולה בלבד","")]]
    rows += [dict(rows[0], id="4", relevance="אפשרי", work_type="חלונות אלומיניום",
                  recorded_need="בקשת הצעת מחיר לכל החלונות", contact_permission="הסכמה מתועדת")]
    r = screen_existing_prospects(rows, AREA)
    assert r["records_read"] == 4 and r["candidates"][0]["id"] == "4"
    assert r["candidates"][0]["qualification"] == "qualified"
    assert r["qualification_counts"]["blocked"] >= 1


def test_building_scope_and_size_not_confused():
    big = {**SIGNAL,"project_name":"מגדל בדיקה","source_url":"https://example.test/tower",
           "evidence_text":"מגדל בדיקה מגורים 200 דירות בפתח תקווה בשלב חפירת מרתף קירות מסך בלבד"}
    fit = {**SIGNAL,"evidence_text":SIGNAL["evidence_text"]+" 22 דירות חלונות ותריסים"}
    r=review_public_opportunities(context(),[big,fit],AREA,today=TODAY)
    assert r["candidates"][0]["project_name"]==fit["project_name"]
    assert not any(c["project_name"]==big["project_name"] for c in r["candidates"])
    assert any(x["reason"]=="curtain_wall_scope_outside_focus" for x in r["rejected"])
    conventional={**big,"evidence_text":big["evidence_text"].replace("קירות מסך בלבד","חלונות ותריסים")}
    r=review_public_opportunities(context(),[fit,conventional],AREA,today=TODAY)
    assert len(r["candidates"])==2 and r["candidates"][0]["project_name"]==fit["project_name"]


def test_axis_budget_fair_across_simulated_cycles(monkeypatch):
    # At the actual direct receipt boundary each axis receives a turn across
    # days, even when one slow collection exhausts the shared deadline.
    import datetime,time
    from services.business_events import research_receipt as ledger
    from routing.provider_access import ProviderAccessBlocked
    from unittest.mock import Mock
    clock=[0.0];day=[TODAY];first=[]
    class Clock(datetime.datetime):
        @classmethod
        def now(cls,tz=None): return cls.combine(day[0],datetime.time(9),tzinfo=tz)
    monkeypatch.setattr(datetime,"datetime",Clock)
    monkeypatch.setattr(time,"monotonic",lambda:clock[0])
    monkeypatch.setattr(ledger,"fair_axis_order",lambda _a,_d,targets,**kw:targets)
    def collect(areas,today,fetch,*,axis,can_fetch,prefer_direct,**kwargs):
        assert prefer_direct
        if not can_fetch():raise ProviderAccessBlocked("public_research_time_budget_exhausted")
        first.append(axis);clock[0]+=44.5
        raise ProviderAccessBlocked("direct_sources_unavailable")
    monkeypatch.setattr(ledger,"research_once",collect)
    paid=Mock(side_effect=AssertionError("no paid search"))
    monkeypatch.setattr(research,"research_public_opportunities",paid)
    for offset in range(3):
        day[0]=TODAY+timedelta(days=offset);clock[0]=0
        research.screen_live_opportunities(context(),AREA,timeout=45,allow_paid_discovery=True)
    assert set(first)=={"private_homes","residential_buildings","referral_partners"}
    paid.assert_not_called()


def test_changed_evidence_same_identity_retained(monkeypatch):
    factory=MagicMock()
    create=factory.return_value.__enter__.return_value.responses.create
    s={**SIGNAL,"evidence_text":SIGNAL["evidence_text"]+" חלונות ותריסים",
       "contact_route":"vendor_portal","contact_page_url":"https://example.test/vendors",
       "contact_evidence":"פרויקט בדיקה ספקים"}
    create.return_value=NS(status="completed",id="fixture",model="fixture",usage=NS(),
        output_text=json.dumps({"signals":[s]}),output=[NS(type="web_search_call",status="completed",
        action=NS(sources=[NS(url=s["source_url"]),NS(url=s["contact_page_url"])]))])
    for k,v in {"ASHBEL_AI_SPECIALISTS_ENABLED":"true","ASHBEL_SPECIALIST_PROVIDER":"openai",
                "ASHBEL_OPENAI_SPECIALIST_MODEL":"fixture","OPENAI_API_KEY":"fixture",
                "ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS":"example.test"}.items(): monkeypatch.setenv(k,v)
    r=research.research_public_opportunities(AREA,TODAY,client_factory=factory,axis="residential_buildings",recent=[SIGNAL])
    assert r["signals"]==[s]


def test_verified_rfq_progresses_to_internal_draft_not_send():
    s={**SIGNAL,"kind":"aluminum_rfq","deadline":"2027-01-05",
       "evidence_text":SIGNAL["evidence_text"]+" מכרז אלומיניום חלונות ותריסים 22 דירות עד 2027-01-05",
       "contact_route":"vendor_portal","contact_page_url":SIGNAL["source_url"],
       "contact_evidence":"פרויקט בדיקה רכש ספקים"}
    digest=hashlib.sha256(json.dumps(s,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
    check={"status":"verified_current_page","source_url":s["source_url"],
           "checked_at":"2026-12-29T09:00:00+00:00",
           "contact_route_verified":True,"contact_page_url":s["source_url"]}
    def screen(checks):
        return review_public_opportunities(context(),[s],AREA,today=TODAY,
            consulted_urls={s["source_url"]},source_checks=checks)
    r=screen({digest:check})
    candidate=r["candidates"][0]
    assert candidate["draft_eligible"] and candidate["internal_task"]["id"]
    assert not r["outreach_authorized"] and not r["crm_written"] and not r["sent_outreach"]
    assert candidate["contact_route"]["can_send"] is False
    assert r["verified_open_rfqs"]==1 and r["verified_new_leads"]==0
    assert screen({digest:check})["candidates"][0]["internal_task"]["id"]==candidate["internal_task"]["id"]
    assert not screen({})["candidates"][0]["draft_eligible"]
    assert not screen({digest:{**check,"checked_at":"2026-12-28T09:00:00+00:00"}})["candidates"][0]["draft_eligible"]
    rejected = screen({digest:{**check,"rfq_status_conflict":True}})
    assert not rejected["candidates"] and rejected["rejected"][0]["reason"] == "source_demand_contradicted"


def test_active_chat_sliding_inactivity_not_fixed_and_session_cap(app,monkeypatch):
    t=[100000]
    monkeypatch.setattr(owner_web,"_now",lambda:t[0])
    received=[]
    def respond(text,state,**kw):
        received.append(state.get("last_request"))
        return ok({"message":text,"intent":"business_answer"})
    monkeypatch.setattr(owner_chat,"respond",respond)
    c=app.test_client(); csrf=login(c); cid=new(c,csrf)
    assert send(c,csrf,cid,"א").status_code==200
    t[0]+=7190
    assert send(c,csrf,cid,"ב").status_code==200
    t[0]+=20
    assert send(c,csrf,cid,"ג").status_code==200
    assert received==[None,"א","ב"]
    assert c.get(f"/api/owner/conversations/{cid}",base_url=BASE).status_code==200
    t[0]+=7201
    assert send(c,csrf,cid,"התיישן").status_code==404
    assert len(received)==3

def test_durable_axis_fairness_and_material_history(monkeypatch):
    from services.storage.db import create_all_tables
    from services.business_events.research_receipt import research_once, fair_axis_order, recently_reviewed, material_evidence_signature
    create_all_tables()
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS","example.test")
    areas=["fixture-area-fairness"]
    order=("referral_partners","residential_buildings","private_homes")
    receipt={"signals":[SIGNAL], "consulted_urls":{SIGNAL["source_url"]},
             "search_calls":1, "provider_trace":{"provider_response_id":"synthetic"}}
    from unittest.mock import Mock
    fetch=Mock(return_value=receipt)
    day=date(2031,1,1)
    research_once(areas,day,fetch,axis=order[0])
    assert fair_axis_order(areas,day+timedelta(days=1),order)[0]==order[1]
    research_once(areas,day+timedelta(days=1),fetch,axis=order[1])
    assert fair_axis_order(areas,day+timedelta(days=2),order)[0]==order[2]
    assert research_once(areas,day,fetch,axis=order[0])["reused"]
    assert fetch.call_count==2
    hints=recently_reviewed(areas,day+timedelta(days=1),axis=order[0])
    assert hints[0]["evidence_signature"]==material_evidence_signature(SIGNAL)
    assert "evidence_text" not in hints[0]
    assert material_evidence_signature({**SIGNAL,"observed_date":"2031-01-02"})==hints[0]["evidence_signature"]
    assert material_evidence_signature({**SIGNAL,"evidence_text":"material change"})!=hints[0]["evidence_signature"]


def test_auth_cap_and_replay_no_second_execution(app,monkeypatch):
    import uuid
    t=[150000]
    monkeypatch.setattr(owner_web,"_now",lambda:t[0])
    engine=MagicMock(side_effect=lambda *a,**kw:ok({"message":"מאומת","intent":"business_answer"}))
    monkeypatch.setattr(owner_chat,"respond",engine)
    c=app.test_client(); csrf=login(c); cid=new(c,csrf)
    rid=str(uuid.uuid4())
    assert send(c,csrf,cid,"פעולה",rid).status_code==200
    for n in range(4):
        t[0]+=7190
        assert send(c,csrf,cid,"פעולה",rid).status_code==200
    assert engine.call_count==1
    t[0]+=41
    assert send(c,csrf,cid,"פעולה",rid).status_code==401
    assert engine.call_count==1


def test_direct_rfq_route_corroborates_exact_public_evidence(monkeypatch):
    import socket, sys, time
    s={**SIGNAL,"kind":"aluminum_rfq","deadline":"2027-01-05",
       "evidence_text":"פרויקט בדיקה מגורים בפתח תקווה חפירת מרתף מכרז אלומיניום 22 דירות חלונות עד 2027-01-05",
       "contact_route":"vendor_portal","contact_page_url":"https://example.test/vendors",
       "contact_evidence":"פרויקט בדיקה מרכז רכש ספקים"}
    session=MagicMock()
    get=session.return_value.__enter__.return_value.get
    pages={s["source_url"]:s["evidence_text"]+" 02.12.2026",
           s["contact_page_url"]:s["contact_evidence"]}
    def response(url,**kw):
        res=MagicMock()
        entry=res.__enter__.return_value
        entry.status_code=200; entry.headers={"Content-Type":"text/html"}; entry.encoding="utf-8"
        entry.iter_content.return_value=[("<html>"+pages[url]+"</html>").encode()]
        return res
    get.side_effect=response
    monkeypatch.setitem(sys.modules,"requests",NS(Session=session,RequestException=RuntimeError))
    monkeypatch.setattr(socket,"getaddrinfo",lambda *a,**k:[(2,1,6,"",("93.184.216.34",443))])
    consulted=set(pages)
    verification=research._verify_public_sources([s],consulted,["example.test"],time.monotonic()+10)
    check=next(iter(verification.values()))
    assert check["contact_route_verified"] is True and not check["rfq_status_conflict"]
    pages[s["contact_page_url"]]="דף לא קשור"
    check=next(iter(research._verify_public_sources([s],consulted,["example.test"],time.monotonic()+10).values()))
    assert not check.get("contact_route_verified")
    pages[s["source_url"]]+=" המכרז בוטל"
    check=next(iter(research._verify_public_sources([s],consulted,["example.test"],time.monotonic()+10).values()))
    assert check["rfq_status_conflict"]


def test_five_day_business_progress_never_invents_collection_or_perm():
    from tests.test_lifecycle import fixture, evaluate
    events=fixture()
    row={**lead(1,"0500000001"),"הרשאת פנייה":"לא מאושר"}
    for day,step in enumerate((1,2,3,7,9)):
        now=TODAY+timedelta(days=day)
        followups=_scheduled_lead_followups([row],[],now,"fixture")
        assert call_queue_reply({"actions":[],"lead_followups":followups})[1]==0
        result=evaluate(events[:step])
        assert result["status"]==("fixture_pass" if day==4 else "hold")
        assert not result["business_acceptance"] and not result["source_write"] and not result["external_execution"]
        if day<4:
            assert not result.get("fixture_contribution_net_agorot")
        else:
            assert result["fixture_collected_gross_agorot"]==11800000
            assert result["fixture_contribution_net_agorot"]==3000000
    events[-1]["evidence"]["payments"][-1]["gross_agorot"]-=1
    assert evaluate(events)["reason"]=="collection_incomplete_or_overpaid"
