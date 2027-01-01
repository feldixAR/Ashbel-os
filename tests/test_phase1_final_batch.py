"""Phase 1 acceptance regressions. Fixtures only: no live writes or paid calls."""
import csv
import datetime as dt
import io
import time
from unittest.mock import Mock
import pytest

from engines.lead_acquisition_engine import review_public_opportunities
from services.business_events.openai_responses import _verify_public_sources
from services.business_events.research_receipt import _extract_direct_signal, research_once, revalidate_previous_sources
from skills.bonim_public_map import ROOT, scan, COLUMNS
from services.storage.db import create_all_tables, get_session
from services.storage.models.business_event import BusinessEventModel
from tests.test_public_opportunities import context
from routing.provider_access import ProviderAccessBlocked

AREA = ["פתח תקווה"]
URL = "https://example.test/project"
FEED = ROOT + "wp-content/uploads/2026/11/projects-map-test.csv?v=20261128b"

@pytest.mark.parametrize("axis,phrase", [
    ("private_homes", "לא דרושים חלונות אלומיניום, העבודה כבר הוזמנה והקבלן מבצע אותה"),
    ("private_homes", "אין צורך בחלונות אלומיניום; בעבר היו דרושים חלונות אלומיניום"),
    ("residential_buildings", "בקשת הצעות חלונות אלומיניום אינה פתוחה עוד; ההתקשרות הושלמה"),
    ("private_homes", "דרושים חשמלאים. חלונות אלומיניום כבר הותקנו"),
    ("residential_buildings", "דרושים טייחים. חלונות אלומיניום הוזמנו"),
    ("residential_buildings", "בקשת הצעות לעבודות חשמל. חלונות אלומיניום אינם כלולים במכרז"),
    ("referral_partners", "ניהול פרויקטים פיקוח בנייה. החברה נסגרה ואינה פעילה יותר"),
    ("referral_partners", "בעבר ניהלנו פרויקטים, כיום איננו עוסקים בפיקוח בנייה ואין קבלת שותפים חדשים"),
])
def test_dot_negative_actual_extraction_verification_review(axis, phrase):
    from zoneinfo import ZoneInfo
    today = dt.datetime.now(ZoneInfo("Asia/Jerusalem")).date()
    if axis == "referral_partners":
        name, kind, stage, scope = "משרד בדיקה", "referral_partner", "פיקוח בנייה", "פיקוח בנייה"
    elif axis == "private_homes":
        name, kind, stage, scope = "פרויקט בדיקה", "private_home", "שלב שלד", "בית פרטי"
    else:
        name, kind, stage, scope = "פרויקט בדיקה", "residential_project", "שלב שלד", "מגורים 22 דירות"
    excerpt = f"{name} {AREA[0]} {scope} {stage}. {phrase}. פנייה עסקית. פורסם {today.isoformat()}"
    page = {"headings": [name], "text": excerpt, "links": []}
    assert _extract_direct_signal(page, URL, AREA, today, axis) is None
    signal = {"kind":kind,"project_name":name,"city":AREA[0],"project_stage":stage,
              "source_url":URL,"published_date":today.isoformat(),"observed_date":today.isoformat(),
              "deadline":"","evidence_text":excerpt,"contact_page_url":URL,
              "contact_route":"business_inquiry","contact_evidence":"פנייה עסקית"}
    checks = _verify_public_sources([signal], {URL}, ["example.test"], time.monotonic()+5, reader=lambda _:page)
    assert checks
    result = review_public_opportunities(context(), [signal], AREA, axis=axis, today=today, consulted_urls={URL}, source_checks=checks)
    assert not any(r["internal_review_ready"] or r["draft_eligible"] or r["ready_for_approval"] for r in result["candidates"])
    assert not result["verified_open_rfqs"] and not result["sent_outreach"]

@pytest.mark.parametrize("axis,name,scope,phrase", [
    ("private_homes", "פרויקט בית בדיקה", "בית פרטי בשלב שלד", "דרושים חלונות אלומיניום"),
    ("residential_buildings", "פרויקט בניין בדיקה", "מגורים 22 דירות בשלב שלד", "בקשת הצעות חלונות אלומיניום"),
    ("referral_partners", "משרד בדיקה", "ניהול פרויקטים פיקוח בנייה", "פנייה עסקית"),
])
def test_positive_current_source_internal_only(axis,name,scope,phrase):
    from zoneinfo import ZoneInfo
    today = dt.datetime.now(ZoneInfo("Asia/Jerusalem")).date()
    page = {"headings":[name],"text":f"{name} {AREA[0]} {scope} {phrase}. פורסם {today} פנייה עסקית", "links":[]}
    signal = _extract_direct_signal(page, URL, AREA, today, axis)
    assert signal
    checks = _verify_public_sources([signal], {URL}, ["example.test"], time.monotonic()+5, reader=lambda _:page)
    result = review_public_opportunities(context(), [signal], AREA, today=today, consulted_urls={URL}, source_checks=checks, axis=axis)
    row = result["candidates"][0]
    assert row["internal_review_ready"] and row["phase1_decision"] == "HOLD"
    assert not row["ready_for_approval"] and not row["contact_route"]["can_send"]


def fixture_csv(day, *, count=35, changed=False):
    f = io.StringIO()
    writer = csv.DictWriter(f, fieldnames=[*COLUMNS,"manager","phone"])
    writer.writeheader()
    for i in range(count):
        writer.writerow({"id":str(i+100),"city":"פתח תקוה","region":"מרכז","type":"בית פרטי","size_sqm":"120",
                         "stage":"טיח" if not changed or i else "סוף שלד", "needs":"אלומיניום וחלונות",
                         "updated":day.isoformat(),"status":"פנוי","slots_left":"2","manager":"PRIVATE TEST","phone":"0501234567"})
    return f.getvalue()


def test_structured_feed_complete_five_day_idempotence_and_crm_reconciliation(monkeypatch):
    create_all_tables()
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS","bonim-beisrael.com")
    start = dt.date(2032, 1, 1)
    fetch = Mock(side_effect=ProviderAccessBlocked("public_research_direct_evidence_preferred"))
    class Reader:
        def __call__(self, url):
            return {"text":"public map","headings":[],"links":[],"public_map_feed":FEED} if url == ROOT else None
        def bonim_feed(self, url):
            assert url == FEED
            return fixture_csv(start, changed=self.changed)
    reader=Reader()
    for i in range(5):
        day=start+dt.timedelta(days=i)
        reader.changed=i>=3
        def revalidate():
            return revalidate_previous_sources(AREA,day,"private_homes",deadline=time.monotonic()+10,discover=True,reader=reader)
        result=research_once(AREA,day,fetch,axis="private_homes",prefer_direct=True,revalidate=revalidate)
        batch=result["structured_sources"][0]
        assert batch["counts"]["rows_read"] == 35 and len(batch["candidates"]) == 35
        assert batch["material_changed"] == (i in (0,3))
        assert "PRIVATE TEST" not in str(batch) and "0501234567" not in str(batch)
        crm=context([{"id":"crm-1","name":"existing","external_source_key":"bonim:100"}])
        screened=review_public_opportunities(crm,[],AREA,today=day,axis="private_homes",structured_sources=[batch])
        assert len(screened["candidates"]) == 34
        assert all(r["phase1_decision"]=="HOLD" and not r["draft_eligible"] for r in screened["candidates"])
        assert screened["verified_new_leads"] == 0 and not screened["crm_written"]
        replay=research_once(AREA,day,fetch,axis="private_homes",prefer_direct=True,revalidate=revalidate)
        assert replay["reused"] and replay["structured_sources"] == result["structured_sources"]
    fetch.assert_not_called()


def test_source_focus_same_existing_receipt_and_never_paid(monkeypatch):
    create_all_tables()
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS","bonim-beisrael.com")
    day=dt.date(2033,1,1)
    batch=scan(fixture_csv(day),FEED,AREA,day)
    direct={"status":"structured_source_scanned","signals":[],"source_checks":{},"source_lineage":{},
            "consulted_urls":[ROOT,FEED],"structured_sources":[batch]}
    revalidate=Mock(return_value=direct)
    fetch=Mock()
    for _ in range(2):
        result=research_once(AREA,day,fetch,axis="private_homes",prefer_direct=True,revalidate=revalidate,source_focus="bonim-beisrael.com")
        assert result["method"]=="direct_structured_scan"
    revalidate.assert_called_once()
    fetch.assert_not_called()


def test_owner_rejection_stable_and_explicit_reopen():
    from services.business_events.owner_decisions import opportunity_identity, opportunity_decision, record_opportunity_decision
    from services.business_events.runtime import tenant
    import uuid
    create_all_tables()
    row={"project_name":"פרויקט בדיקה לדחייה","city":"פתח תקווה","source_sha256":"a"*64}
    ident=opportunity_identity(row)
    eid=str(uuid.uuid4())
    with get_session() as session:
        session.add(BusinessEventModel(id=eid,business_id=tenant(),source="test",source_event_id=eid,
            event_type="source.snapshot",source_ref="fixture",occurred_at="2030-01-01",fingerprint="b"*64,
            facts={},status="analyzed",output={"independent_auditor":{"passed":True},
                "public_opportunity_research":{"status":"screened_read_only","projection_audit":{"passed":True},"candidates":[row]}}))
    assert record_opportunity_decision(eid,ident,"reject")["decision"]=="REJECT"
    assert opportunity_identity({**row,"source_sha256":"f"*64,"source_url":"https://else.test/"})==ident
    assert opportunity_decision(ident)=="REJECT"
    assert record_opportunity_decision(eid,ident,"reopen")["decision"]=="REOPENED"
    assert opportunity_decision(ident)=="REOPENED"
    with pytest.raises(ValueError):
        record_opportunity_decision(eid,"f"*64,"reject")


def test_phase1_two_actual_native_rounds():
    from services.business_events.department_coordination import coordinate_phase1
    from services.business_events.departments import DepartmentExpert,register_department_experts
    from services.business_events.runtime import _run_role
    import uuid
    create_all_tables()
    register_department_experts()
    ctx=context()
    event={"id":str(uuid.uuid4()),"fingerprint":"a"*64,"source_ref":"fixture","occurred_at":"2030-01-01",
           "event_type":"source.snapshot","facts":{}}
    row={"opportunity_id":"f"*64,"source_sha256":"a"*64,"revenue_axis":"private_homes","demand_status":"active",
         "phase1_decision":"HOLD","ready_for_approval":False,"internal_review_ready":True,"next_action":"בדיקת התאמה"}
    report=coordinate_phase1([row], lambda role,packet:_run_role(role,event,ctx,event["id"],packet))
    assert report["status"]=="native_hold_review_audited"
    assert len(report["round_one"])==7 and len(report["round_two"])==5
    assert len({r["task_id"] for r in [*report["round_one"].values(),*report["round_two"].values()]})==12
    assert not report["independent_professional_qa"] and not report["outreach_authorized"]


def test_direct_public_reader_reads_only_advertised_same_origin_map(monkeypatch):
    from unittest.mock import MagicMock
    import socket
    import sys
    from types import SimpleNamespace
    from services.business_events.openai_responses import _public_page_reader
    day=dt.date(2030,1,1)
    html=("<html><script>var CSV_URL = '"+FEED+"';</script><body>public map</body></html>").encode()
    session=MagicMock()
    handle=session.return_value.__enter__.return_value
    response=handle.get.return_value.__enter__.return_value
    response.status_code=200
    response.encoding="utf-8"
    data=fixture_csv(day).encode()
    def get(url, **kwargs):
        assert kwargs["allow_redirects"] is False
        response.headers={"Content-Type":"text/html" if url==ROOT else "text/csv"}
        response.iter_content.return_value=[html if url==ROOT else data]
        return handle.get.return_value
    handle.get.side_effect=get
    monkeypatch.setitem(sys.modules,"requests",SimpleNamespace(Session=session,RequestException=RuntimeError))
    monkeypatch.setattr(socket,"getaddrinfo",lambda *a,**k:[(2,1,6,"",("93.184.216.34",443))])
    reader=_public_page_reader(["bonim-beisrael.com"],time.monotonic()+10)
    assert reader(ROOT)["public_map_feed"] == FEED
    assert reader.bonim_feed("https://other.test/x.csv") is None
    assert reader.bonim_feed(FEED+"&redirect=external") is None
    assert reader.bonim_feed(FEED)==data.decode()
    assert handle.get.call_count==2


def test_live_direct_discovers_more_than_legacy_three_pages(monkeypatch):
    from zoneinfo import ZoneInfo
    create_all_tables()
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS","broad-fixture.test")
    day=dt.datetime.now(ZoneInfo("Asia/Jerusalem")).date()
    base="https://broad-fixture.test/"
    links=[(base+str(i),"פרויקט מגורים") for i in range(15)]
    def reader(url):
        if url==base:
            return {"headings":[],"text":"מאגר פרויקטים","links":links}
        if url not in dict(links):
            return None
        name="פרויקט בדיקה "+url.rsplit("/",1)[1]
        return {"headings":[name],"text":f"{name} פתח תקווה מגורים 22 דירות בשלב שלד. דרושים חלונות אלומיניום. פורסם {day}.","links":[]}
    result=revalidate_previous_sources(AREA,day,"residential_buildings",deadline=time.monotonic()+10,discover=True,reader=reader)
    assert len(result["signals"])==15
    screened=review_public_opportunities(context(),result["signals"],AREA,today=day,axis="residential_buildings",
                                          source_checks=result["source_checks"],consulted_urls=set(result["consulted_urls"]))
    assert len(screened["candidates"])==15
    assert all(r["internal_review_ready"] and not r["ready_for_approval"] for r in screened["candidates"])


@pytest.mark.parametrize("axis,name,scope,phrase", [
    ("private_homes","פרויקט בית קבלה","בית פרטי בשלב שלד","דרושים חלונות אלומיניום. מוזמנים לפנות בנושא האלומיניום"),
    ("residential_buildings","פרויקט בניין קבלה","מגורים 22 דירות בשלב שלד","בקשת הצעות חלונות אלומיניום. מוזמנים להגיש הצעות"),
    ("referral_partners","משרד קבלה","ניהול פרויקטים פיקוח בנייה","מוזמנים לפנות לשיתוף פעולה"),
])
def test_positive_complete_phase1_qa_exact_packet_no_send(monkeypatch,axis,name,scope,phrase):
    import hashlib
    import uuid
    from zoneinfo import ZoneInfo
    from services.business_events.owner_decisions import (opportunity_identity, phase1_commercial_evidence, phase1_approval_packet, apply_phase1_qa)
    from services.business_events.department_coordination import coordinate_phase1
    from services.business_events.departments import register_department_experts
    from services.business_events.runtime import _run_role
    from services.business_events import ai_specialists
    today=dt.datetime.now(ZoneInfo("Asia/Jerusalem")).date()
    create_all_tables()
    register_department_experts()
    page={"headings":[name],"text":f"{name} {AREA[0]} {scope} {phrase}. פורסם {today} פנייה עסקית","links":[]}
    signal=_extract_direct_signal(page,URL,AREA,today,axis)
    assert signal
    checks=_verify_public_sources([signal],{URL},["example.test"],time.monotonic()+5,reader=lambda _:page)
    ctx=context()
    ctx["capacity_state"]="confirmed"
    ctx["marketing_paused"]=False
    result=review_public_opportunities(ctx,[signal],AREA,today=today,axis=axis,consulted_urls={URL},source_checks=checks)
    row=result["candidates"][0]
    assert row["contact_route"]["permission_verified"] is True
    assert not row["ready_for_approval"]
    row["opportunity_id"]=opportunity_identity(row)
    note=("לפני מע״מ:\nמחיר מכירה: 100000\nעלות ייצור: 45000\nהתקנה: 15000\nהובלה: 1000\nיתר עלויות: 3000\nרזרבה: 5000\n"
          "תכולה: חלונות ותריסים לפי היקף המקור\nקיבולת: צוות התקנה וספק בכשירות מתועדת\nתנאי סף: בדיקת סף תועדה בהפניה למסמך\n"
          "תנאי תשלום: מקדמה לפני רכש ויתרה במסירה\nמסלול משפטי: הזמנה מפורשת בערוץ עסקי מאומת\n"
          f"בדוק תרחיש תזרים: סכומים כולל מע״מ; התחלה: {today}; יתרת פתיחה: 10000; רזרבה: 5000; תקבול {today}: 50000; תשלום {today+dt.timedelta(days=1)}: 30000")
    ctx["actions"]=[{"subject":name,"status":"בדיקת היתכנות הושלמה","history":note,
                     "evidence":{"range":"'תור עבודה'!A9:H9","source_reference":URL,"snapshot_sha256":ctx["snapshot_sha256"],
                                 "note_sha256":hashlib.sha256(note.encode()).hexdigest()}}]
    commercial=phase1_commercial_evidence(row,ctx)
    assert commercial and commercial["scenario_margin_ils_ex_vat"]==31000
    assert phase1_commercial_evidence(row,{**ctx,"capacity_state":"unknown"}) is None
    row["commercial_evidence"]=commercial
    eid=str(uuid.uuid4())
    event={"id":eid,"fingerprint":"b"*64,"source_ref":"fixture","occurred_at":"2030-01-01","event_type":"source.snapshot","facts":{}}
    council=coordinate_phase1([row],lambda role,packet:_run_role(role,event,ctx,eid,packet))
    assert council["status"]=="native_phase1_review_audited"
    assert council["decisions"][0]["decision"]=="QUALIFIED"
    row["phase1_decision"]="QUALIFIED"
    packet=phase1_approval_packet(result,ctx)
    assert packet
    # Exact isolated provider response and actual traced QA task; never live.
    class Answer(str):
        provider="openai"
        provider_response_id="offline-qa-"+eid
        measured_usage={"input_tokens":1,"output_tokens":1}
        actual_model="fixture"
        stop_reason="completed"
    monkeypatch.setattr(ai_specialists,"_invoke_model",lambda *a,**k: Answer('{"passed":true,"reason":"fixture verified"}'))
    qa=ai_specialists._traced_qa(event,eid,{"phase1_approval_packet":packet,"source_fingerprint":ctx["snapshot_sha256"]},
                                {"sales":{"assessment":"fixture"}})
    assert qa["phase1_packet_sha256"]==packet["sha256"]
    ai={"status":"qa_verified_advice_only","qa":qa,"source_fingerprint":ctx["snapshot_sha256"]}
    assert apply_phase1_qa(result,ctx,{**ai,"qa":{**qa,"phase1_packet_sha256":"x"}},eid)==[]
    assert apply_phase1_qa(result,ctx,ai,eid)==[row["opportunity_id"]]
    assert row["ready_for_approval"] and row["phase1_decision"]=="READY_FOR_APPROVAL"
    assert not row["contact_route"]["can_send"] and not result["sent_outreach"] and not result["crm_written"]


def test_source_focus_owner_chat_routes_directly_without_planner(monkeypatch):
    from api.routes import owner_chat
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS","bonim-beisrael.com")
    received=[]
    def execute(plan,source,ctx,items,item,state,message,**kwargs):
        received.append((plan,message))
        return "source-receipt",200
    monkeypatch.setattr(owner_chat,"_execute_plan",execute)
    monkeypatch.setattr(owner_chat,"_model_answer",Mock(side_effect=AssertionError("no planner for focus")))
    answer=owner_chat._respond_context("אתר הזדמנויות חדשות בתים פרטיים במקור www.bonim-beisrael.com",{},"fixture",context(),"ashbelos:owner-console")
    assert answer == ("source-receipt",200)
    assert received[0][0]["intent"]=="prospecting"


def test_bonim_approved_area_alias_and_shomron_group():
    day=dt.date(2030,1,1)
    data=fixture_csv(day,count=1).replace("פתח תקוה","שערי תקוה")
    exact=scan(data,FEED,["שערי תקווה"],day)
    regional=scan(data,FEED,["שומרון"],day)
    assert len(exact["candidates"])==len(regional["candidates"])==1
    assert not scan(data,FEED,["פתח תקווה"],day)["candidates"]


@pytest.mark.parametrize("missing_prices", [False, True])
def test_scheduled_discovery_collects_existing_source_evidence_without_candidate_note(monkeypatch, missing_prices):
    """Real event/receipt/extractor/council/QA; only external transports are fixtures."""
    import hashlib
    import json
    from zoneinfo import ZoneInfo
    from services.business_events import runtime, openai_responses, ai_specialists
    from services.integrations import pricing_reference as prices
    from tests.test_business_events import context as base_context
    from services.storage.models.task import TaskModel
    create_all_tables()
    day = dt.datetime.now(ZoneInfo("Asia/Jerusalem")).date()
    clock = dt.datetime.combine(day, dt.time(10), tzinfo=ZoneInfo("Asia/Jerusalem"))
    # The scheduler accepts an explicit clock; public source dates stay current.
    if clock.weekday() in (4, 5):
        clock -= dt.timedelta(days=clock.weekday() - 3)
    date = clock.date().isoformat()
    domains = ["private.example.test", "building.example.test", "partner.example.test"]
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS", ",".join(domains))
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_AREAS", AREA[0])
    monkeypatch.setenv("ASHBEL_OPENAI_PILOT_RESEARCH_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_OPENAI_PILOT_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_OPENAI_SPECIALIST_MODEL", "gpt-6-luna")
    monkeypatch.setenv("ASHBEL_AI_SPECIALISTS_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_MANAGEMENT_AI_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_BUSINESS_EVENTS_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_MANAGEMENT_WRITEBACK_ENABLED", "false")
    from services.business_events import openai_pilot
    monkeypatch.setattr(openai_pilot, "authorize", lambda *a: None)
    monkeypatch.setattr(openai_pilot, "budget_snapshot", lambda: {"status": "verified_guard_ledger"})
    # Exact, separate public pages. No manually assessed prospect or CRM write.
    suffix = "חסר" if missing_prices else "תקין"
    names = ["פרויקט בית " + suffix, "פרויקט בניין " + suffix, "משרד פיקוח " + suffix]
    deadline = day + dt.timedelta(days=14)
    texts = ["בית פרטי בשלב שלד דרושים חלונות אלומיניום. מוזמנים לפנות בנושא האלומיניום",
             f"מגורים 22 דירות בשלב שלד. מכרז פתוח: בקשת הצעות מחיר לחלונות אלומיניום; הגשת הצעות עד {deadline}. מוזמנים לפנות בנושא האלומיניום לקבלת מסמכי מכרז. תנאי סף במסמכים",
             "ניהול פרויקטים פיקוח בנייה. מעוניינים בשיתוף פעולה עם ספקי אלומיניום; מוזמנים לפנות לשיתוף פעולה"]
    pages = {f"https://{d}/": {"headings": [n], "text": f"{n} {AREA[0]} {t}. פורסם {day} פנייה עסקית", "links": []}
             for d,n,t in zip(domains,names,texts)}
    # Different receipt key in each parameter; no stale candidate reused.
    domains = [d.replace(".example", f"{'x' if missing_prices else 'y'}.example") for d in domains]
    pages = {f"https://{d}/": p for d,p in zip(domains,pages.values())}
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS", ",".join(domains))
    monkeypatch.setattr(openai_responses, "_public_page_reader", lambda *a: pages.get)
    monkeypatch.setattr(openai_responses, "research_public_opportunities",
                        Mock(side_effect=AssertionError("direct evidence needs no paid discovery")))
    tables = {k: [[], [], [], list(header)] for k, (_,header) in prices._AUDIT_SHEETS.items()}
    for qid, typ, amount in (("AA1","הצעת מתחרה ללקוח","1000"), ("BB2","הצעת ספק כוללת","650")):
        tables["quotes"].append([qid+"-1", qid,"פרויקט עבר", "2026-11-01","1","1000","1000","ללא","1","7000","הזזה","טריפלקס","ללא",amount,amount,"1",typ,"1","תיעוד","מקור"])
        tables["controls"].append([qid,"פרויקט עבר","1","1",amount,amount,"0","","","","מקור"])
    load = Mock(side_effect=OSError("unavailable") if missing_prices else None,
                return_value=tables)
    monkeypatch.setattr(prices, "_load_audit_tables", load)
    ctx = {**base_context(), **context()}
    ctx.update(as_of_date_il=date, spreadsheet_id="fixture", source_version="1",
               source_coverage={"לידים":{"rows":10,"sha256":"f"}}, capacity_state="confirmed",
               marketing_paused=False, work_count=1, decisions=[])
    note = ("ייצור והתקנה לבתים פרטיים ובנייני מגורים עד 30 דירות; עבודה עם שותפי הפניה; "
            "מקדמה לפני רכש; יתרה במסירה; ללא התחייבות לפרויקט לפני מפרט")
    ctx["actions"] = [{"subject":"ספק כללי", "kind":"supplier", "status":"ספק כשיר",
                       "action":"בדיקת קיבולת", "disposition":"actionable", "owner":"תפעול", "due_date":None,
                       "history":note, "evidence":{"range":"'תור עבודה'!A2:H2", "source_reference":"מסמך כשירות ספק",
                          "note_sha256":hashlib.sha256(note.encode()).hexdigest(),"snapshot_sha256":ctx["snapshot_sha256"]}}]
    # Runtime must now stop at the subscription handoff; historic provider
    # adapter tests above remain isolated. No Railway inference can occur.
    provider=Mock(side_effect=AssertionError("Railway model invocation forbidden"))
    monkeypatch.setattr(ai_specialists,"_invoke_model",provider)
    from services.integrations import business_source,governing_spec
    from services.business_events import subscription_review as bridge
    from tests.test_subscription_review_bridge import receipt
    monkeypatch.setattr(business_source,"load_business_context",lambda:ctx)
    monkeypatch.setattr(governing_spec,"load_governing_spec",lambda:ctx["governing_spec"])
    # Keep the actual runtime and known isolated provider seam.
    with get_session() as session:
        session.query(BusinessEventModel).filter_by(source="scheduled_management",source_event_id="daily-plan:"+date).delete()
    event=runtime.ingest_event({"source":"scheduled_management","source_event_id":"daily-plan:"+date,
        "event_type":"source.snapshot","source_ref":"fixture","occurred_at":clock.isoformat(),
        "facts":{"review_scope":"portfolio","snapshot_sha256":ctx["snapshot_sha256"],"source_version":"1",
                 "spec_revision":ctx["governing_spec"]["revision"],"tab_digests":{"לידים":"f"}}})
    assert runtime.process_event(event["id"],context=ctx,clock=clock)["status"] == "analyzed"
    output=runtime.get_event(event["id"])["output"]
    research=output["public_opportunity_research"]
    assert output["ai_specialists"]["status"]==bridge.PENDING
    assert not any(r["ready_for_approval"] for r in research["candidates"])
    packet=next(p for p in bridge.pending_packets()["packets"] if p["event_id"]==event["id"])
    submitted=bridge.submit_review(packet["task_id"],receipt(packet),attested_by="authenticated_owner",confirmed=True)
    assert submitted["status"]==bridge.MODE and submitted["railway_inference_calls"]==0
    assert not submitted["platform_model_execution_independently_verified"]
    provider.assert_not_called()
    output=runtime.get_event(event["id"])["output"]
    research=output["public_opportunity_research"]
    assert research["projection_audit"]["passed"],research
    selected={r["revenue_axis"]:r for r in research["candidates"]}
    assert set(selected)=={"private_homes","residential_buildings","referral_partners"},research
    assert load.call_count==1
    for axis,row in selected.items():
        assert row["commercial_evidence"]["kind"]=="preliminary_source_screen"
        assert row["commercial_evidence"]["verified_actual_profit"] is False
        assert row["commercial_evidence"]["estimated_profit_ils"] is None
        assert not row["contact_route"]["can_send"]
        if missing_prices and axis != "referral_partners":
            assert row["phase1_decision"]=="HOLD"
            assert "comparable_historical_price_reference" in row["commercial_evidence"]["open_questions"]["finance"]
        else:
            assert row["phase1_decision"]=="READY_FOR_APPROVAL", (row["commercial_evidence"],output["ai_specialists"],research["phase1_council"]["decisions"])
            if axis=="residential_buildings":
                assert row["commercial_evidence"]["tender_eligibility_verified"] is False
                assert "תנאי סף" in row["approval_draft"] and "לא הגשת הצעה" in row["approval_draft"]
            if axis=="referral_partners":
                assert "תנאי שיתוף הפעולה" in row["approval_draft"]
            if axis!="referral_partners":
                assert row["commercial_evidence"]["portfolio_references"] and not row["commercial_evidence"]["historical_references"]
    assert set(research["phase1_council"]["round_two"])=={"sales","finance","operations","strategy","auditor"}
    assert all(f["responded_to"] for r in ("sales","finance","operations") for f in research["phase1_council"]["round_two"][r]["phase1_findings"])
    assert not research["sent_outreach"] and not research["crm_written"] and output["external_execution"] is False
    assert len(output["ceo_decision"]["public_opportunity_tasks"])==3
    assert runtime.process_event(event["id"],context=ctx,clock=clock)["status"]=="not_claimed"


@pytest.mark.parametrize("axis,scope,rfq,gap", [
    ("residential_buildings","חלונות אלומיניום, הגשת הצעות בלבד",True,"tender_inquiry_restricted"),
    ("referral_partners","משרד אדריכלים שיתוף פעולה, חובה לשלם דמי הצטרפות",False,"referral_upfront_commitment"),
])
def test_phase1_inquiry_does_not_bypass_explicit_tender_or_partner_restrictions(axis,scope,rfq,gap):
    from services.business_events.owner_decisions import phase1_collect_evidence
    candidate={"revenue_axis":axis,"scope_evidence":scope,"verified_public_rfq":rfq,
               "contact_route":{"permission_verified":True},"internal_review_ready":True,"source_url":URL}
    evidence=phase1_collect_evidence(candidate,{**context(),"capacity_state":"unknown"},None)
    assert gap in evidence["open_questions"]["sales"]
    assert evidence["open_questions"]["procurement"]
    assert evidence["estimated_profit_ils"] is None and evidence["binding_quote"] is False


def test_qa_budget_keeps_whole_candidates_and_fair_axes():
    from services.business_events.owner_decisions import phase1_approval_packet
    rows = [{"opportunity_id":f"{axis}-{i}","revenue_axis":axis,"phase1_decision":"QUALIFIED",
             "commercial_evidence":{"source_detail":"x"*2100},"approval_draft":"fixture",
             "contact_route":{"permission_verified":True}}
            for axis in ("private_homes","residential_buildings","referral_partners") for i in range(4)]
    source={**context(),"as_of_date_il":"2026-12-31"}
    packet=phase1_approval_packet({"candidates":rows},source)
    assert packet and len(packet["packet"]["candidates"])<len(rows)
    assert {r["revenue_axis"] for r in packet["packet"]["candidates"]}=={"private_homes","residential_buildings","referral_partners"}
    assert all(len(r["commercial_evidence"]["source_detail"])==2100 for r in packet["packet"]["candidates"])
    assert phase1_approval_packet({"candidates":rows},source)==packet


def test_five_workdays_pending_qa_continuation_reuse_rejection_and_material_change(monkeypatch):
    """Exercise the durable event/task receipts under a one-QA-per-day cap."""
    import copy
    import hashlib
    import json
    from services.business_events import runtime, ai_specialists
    from services.business_events.owner_decisions import (opportunity_identity, opportunity_decision,
        record_opportunity_decision, phase1_material_digest, phase1_reuse_and_prioritize, phase1_approval_packet, apply_phase1_qa)
    create_all_tables()
    monkeypatch.setenv("ASHBEL_BUSINESS_EVENTS_ENABLED","true")
    monkeypatch.setenv("BUSINESS_ID","phase1-five-days-test")
    with get_session() as session:
        session.query(BusinessEventModel).filter_by(business_id="phase1-five-days-test").delete()
    start=dt.date(2027,1,3)
    rows=[]
    axes=("private_homes","residential_buildings","referral_partners")
    for axis in axes:
        for i in range(3):
            candidate={"project_name":f"פרויקט {axis} {i}", "city":AREA[0],"revenue_axis":axis,
                       "source_url":f"https://example.test/{axis}/{i}", "scope_evidence":"מקור פומבי מאומת "+("מפרט ראשוני ומסמכים "*30),
                       "approval_draft":"בירור מפרט ותנאים בלבד", "project_stage":"שלב שלד", "phase1_decision":"QUALIFIED",
                       "ready_for_approval":False,"internal_review_ready":True,
                       "contact_route":{"permission_verified":True,"can_send":False},
                       "commercial_evidence":{"kind":"preliminary_source_screen","scope_of_decision":"request_information_only",
                           "source_details":"אסמכתת מחירון וקיבולת ספק "*65,"estimated_profit_ils":None,"verified_actual_profit":False}}
            candidate["opportunity_id"]=opportunity_identity(candidate)
            rows.append(candidate)
    calls=[]; seen=set(); updated=None; rejected=None; rejected_keys=set()
    first_event=None
    for i in range(5):
        day=(start+dt.timedelta(days=i)).isoformat()
        assert (start+dt.timedelta(days=i)).weekday() not in (4,5)
        ctx={**context(),"as_of_date_il":day,"snapshot_sha256":hashlib.sha256(day.encode()).hexdigest()}
        if i==1:
            assert record_opportunity_decision(first_event,rejected,"reject")["decision"]=="REJECT"
        current=[copy.deepcopy(r) for r in rows if opportunity_decision(r["opportunity_id"])!="REJECT"]
        for r in current:
            r["source_checked_at"]=day+"T08:00:00+02:00"
            r["source_sha256"]=hashlib.sha256((day+r["opportunity_id"]).encode()).hexdigest()
            r["commercial_evidence"].update(snapshot_sha256=ctx["snapshot_sha256"],pricing_snapshot_sha256="whole-"+day)
            if i>=3 and r["opportunity_id"]==updated:
                r["scope_evidence"]+="; שינוי ממשי בתכולת עבודות החלונות"
        research={"status":"screened_read_only","candidates":current,"canonical_snapshot_sha256":ctx["snapshot_sha256"],
                  "source_revision":"fixture","projection_audit":{"passed":True}}
        event=runtime.ingest_event({"source":"scheduled_management","source_event_id":"daily-plan:"+day,
            "event_type":"source.snapshot","source_ref":"fixture","occurred_at":day+"T07:30:00+02:00","facts":{}})
        eid=event["id"]
        reused=phase1_reuse_and_prioritize(research,ctx,eid)
        packet=phase1_approval_packet(research,ctx)
        if packet:
            selections=packet["packet"]["candidates"]
            keys={(r["opportunity_id"],r["phase1_qa_material_sha256"]) for r in selections}
            assert not keys & seen, "unchanged evidence received QA twice"
            assert len(keys)<=4 and len(keys)<len(rows)
            calls.append(keys); seen.update(keys)
            class Answer(str):
                provider="openai"
                provider_response_id="offline-"+day
                measured_usage={"input_tokens":1,"output_tokens":1}
                actual_model="fixture"
                stop_reason="completed"
            passed=i!=2
            monkeypatch.setattr(ai_specialists,"_invoke_model",lambda *a,**k:Answer(json.dumps({"passed":passed,"reason":"fixture","candidate_verdicts":[{"index":i,"passed":passed,"reason":"fixture"} for i in range(len(selections))]})))
            qa=ai_specialists._traced_qa({"id":eid,"source_ref":"fixture"},eid,
                 {"phase1_approval_packet":packet,"source_fingerprint":ctx["snapshot_sha256"]},{"sales":{"assessment":"fixture"}})
            ai={"status":"qa_verified_advice_only" if passed else "unverified","qa":qa,"source_fingerprint":ctx["snapshot_sha256"]}
            promoted=apply_phase1_qa(research,ctx,ai,eid)
            if not passed:
                assert not promoted
                rejected_keys.update(keys)
        else:
            assert i==4
        with get_session() as session:
            stored=session.get(BusinessEventModel,eid)
            stored.status="analyzed"
            stored.output={"source_fingerprint":ctx["snapshot_sha256"],"independent_auditor":{"passed":True},
                           "public_opportunity_research":research}
        if i==0:
            first_event=eid
            updated=next(r["opportunity_id"] for r in current if r["phase1_decision"]=="READY_FOR_APPROVAL")
            rejected=next(r["opportunity_id"] for r in current if r["phase1_decision"]=="QUALIFIED")
        if i>=1:
            assert len(reused)>0 and all(r["opportunity_id"]!=rejected for r in current)
        if i==4:
            assert all(r["phase1_decision"] in {"READY_FOR_APPROVAL","HOLD"} for r in current), ([len(c) for c in calls], [(r["revenue_axis"],r["phase1_decision"],r.get("phase1_qa_outcome"),r.get("phase1_missing_gates")) for r in current],len(seen))
            assert sum(bool(r.get("phase1_qa_reused")) for r in current)==len(current)-1
            assert len({r["opportunity_id"] for r in current if r["phase1_decision"]=="HOLD"})==len(rejected_keys)
    assert len(calls)==5 and len(seen)==len(rows)  # one owner rejection and one material update cancel out
    assert {r[0] for r in seen}=={r["opportunity_id"] for r in rows}-{rejected}
    assert sum(1 for k in seen if k[0]==updated)==2
    # No phase-1 QA packet remains on another identical readback. All prior
    # approvals/rejections are independently bound to persisted tasks.
    replay = copy.deepcopy(research)
    for row in replay["candidates"]:
        row["phase1_decision"]="QUALIFIED"
        row["ready_for_approval"]=False
    phase1_reuse_and_prioritize(replay,ctx,"new-read-only-event")
    assert phase1_approval_packet(replay,ctx) is None
    from services.storage.models.task import TaskModel
    victim=next(r for r in replay["candidates"] if r["phase1_decision"]=="READY_FOR_APPROVAL")
    with get_session() as session:
        task=session.get(TaskModel,victim["phase1_qa_task_id"])
        altered=dict(task.input_data)
        members=dict(altered["phase1_material_digests"])
        members[victim["opportunity_id"]]="wrong-material"
        task.input_data={**altered,"phase1_material_digests":members}
    invalid=copy.deepcopy(replay)
    for row in invalid["candidates"]:
        row["phase1_decision"]="QUALIFIED"
        row["ready_for_approval"]=False
    assert victim["opportunity_id"] not in phase1_reuse_and_prioritize(invalid,ctx,"invalid-receipt-event")
    assert any(r["opportunity_id"]==victim["opportunity_id"] and r["phase1_decision"]=="QUALIFIED" for r in invalid["candidates"])
