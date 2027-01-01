"""Offline tests: no live API calls or external writes."""
from datetime import date
from unittest.mock import Mock
import pytest

from services.storage.db import create_all_tables
from services.business_events.research_receipt import research_once
from routing.provider_access import ProviderAccessBlocked


def test_receipt_reuses_scope_and_day_without_rebilling(monkeypatch):
    create_all_tables()
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS", "example.test")
    receipt = {"signals": [], "consulted_urls": {"https://example.test/a"},
               "search_calls": 1, "provider_trace": {"provider_response_id": "fixture"}}
    fetch = Mock(return_value=receipt)
    first = research_once(["פתח תקווה", "ראש העין"], date(2030, 1, 2), fetch)
    second = research_once(["ראש העין", "פתח תקווה"], date(2030, 1, 2), fetch)
    assert not first["reused"] and second["reused"]
    assert second["consulted_urls"] == first["consulted_urls"]
    assert second["search_calls"] == 0 and second["source_search_calls"] == 1
    assert second["searched_at"] == first["searched_at"]
    fetch.assert_called_once()
    third = research_once(["ראש העין", "פתח תקווה"], date(2030, 1, 3), fetch)
    assert not third["reused"] and fetch.call_count == 2


def test_uncertain_provider_attempt_is_not_retried(monkeypatch):
    create_all_tables()
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS", "example.test")
    fetch = Mock(side_effect=RuntimeError("fixture failure"))
    with pytest.raises(RuntimeError):
        research_once(["אריאל"], date(2030, 1, 2), fetch)
    with pytest.raises(ProviderAccessBlocked, match="already_attempted"):
        research_once(["אריאל"], date(2030, 1, 2), fetch)
    fetch.assert_called_once()


def test_distinct_axis_can_continue_same_day_and_prior_hints(monkeypatch):
    from services.business_events.research_receipt import recently_reviewed
    create_all_tables()
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS", "example.test")
    signal = {"project_name": "Fixture Building", "city": "אריאל",
              "project_stage": "construction", "kind": "residential_project",
              "source_url": "https://example.test/building", "published_date": "2030-01-04",
              "deadline": "", "observed_date": "2030-01-04", "evidence_text": "fixture"}
    receipt = {"signals": [signal], "consulted_urls": {signal["source_url"]},
               "search_calls": 1, "provider_trace": {"provider_response_id": "fixture"}}
    fetch = Mock(return_value=receipt)
    day = date(2030, 1, 4)
    research_once(["אריאל"], day, fetch)
    assert recently_reviewed(["אריאל"], day, axis="referral_partners")[0]["project_name"] == "Fixture Building"
    research_once(["אריאל"], day, fetch, axis="referral_partners")
    research_once(["אריאל"], day, fetch, axis="referral_partners")
    assert fetch.call_count == 2
    assert recently_reviewed(["אריאל"], date(2030, 1, 5))


def test_question_axis_only_when_explicit():
    from services.business_events.research_receipt import research_axis_for_question as axis
    assert axis("מצא שותפי הפניה") == "referral_partners"
    assert axis("מצא בנייני מגורים") == "residential_buildings"
    assert axis("מצא בתים פרטיים") == "private_homes"
    assert axis("בתים פרטיים ובנייני מגורים") == "all"


def test_admission_denial_is_durable_without_pretending_paid_attempt(monkeypatch):
    from services.business_events.research_receipt import fair_axis_order
    from datetime import timedelta
    create_all_tables()
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS", "budget-fixture.test")
    day = date(2030, 2, 4)
    areas = ["רעננה"]
    axes = ("private_homes", "residential_buildings", "referral_partners")
    fetch = Mock(side_effect=ProviderAccessBlocked("openai_pilot_lifetime_limit"))
    direct = Mock(return_value={"status": "no_previous_source_evidence"})
    for _ in range(2):
        with pytest.raises(ProviderAccessBlocked, match="openai_pilot_lifetime_limit") as err:
            research_once(areas, day, fetch, axis=axes[0], revalidate=direct)
        assert err.value.direct_revalidation_status == "no_previous_source_evidence"
    fetch.assert_called_once()
    direct.assert_called_once()
    assert fair_axis_order(areas, day + timedelta(days=1), axes)[0] == axes[0]


def test_budget_blocked_three_axes_direct_read_prior_sources_not_new_leads(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo
    import hashlib
    import json
    from services.business_events import openai_pilot, openai_responses
    def context(rows=()):
        return {"health": "read_ok", "source_freshness": "verified_same_version",
                "source_coverage": {"לידים": {"rows": 10}}, "snapshot_sha256": "a"*64,
                "governing_spec": {"health": "read_ok", "revision": "fixture"},
                "prospect_records": list(rows), "lead_review": {"identified_records": len(rows)}}
    create_all_tables()
    for name, value in {
        "ASHBEL_OPENAI_PILOT_ENABLED": "true", "ASHBEL_SPECIALIST_PROVIDER": "openai",
        "ASHBEL_OPENAI_SPECIALIST_MODEL": openai_pilot.MODEL,
        "ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS": "budget-direct.test",
    }.items():
        monkeypatch.setenv(name, value)
    today = datetime.now(ZoneInfo("Asia/Jerusalem")).date()
    old_day = today - timedelta(days=1)
    future = today + timedelta(days=6)
    city = "שערי תקווה"
    axes = {
        "private_homes": ("private_home", "בית בדיקה", "שלב שלד", "בית פרטי"),
        "residential_buildings": ("aluminum_rfq", "פרויקט בדיקה בניינים", "שלב שלד",
                                  "מכרז מגורים 22 דירות: חלונות אלומיניום ותריסים"),
        "referral_partners": ("referral_partner", "משרד בדיקה", "פיקוח בנייה", "ניהול פרויקט"),
    }
    for axis, (kind, name, stage, scope) in axes.items():
        url = "https://budget-direct.test/" + axis
        rfq = kind == "aluminum_rfq"
        sig = {"kind": kind, "project_name": name, "city": city, "project_stage": stage,
               "source_url": url, "published_date": old_day.isoformat(), "observed_date": old_day.isoformat(),
               "deadline": future.isoformat() if rfq else "",
               "evidence_text": f"{name} {city} {stage} {scope}" + (f" הגשת הצעות {future.isoformat()}" if rfq else ""),
               "contact_page_url": url + "/vendor" if rfq else "",
               "contact_route": "vendor_portal" if rfq else "",
               "contact_evidence": f"{name} פורטל ספקים" if rfq else ""}
        receipt = {"signals": [sig], "consulted_urls": {url},
                   "search_calls": 1, "provider_trace": {"provider_response_id": "prior-" + axis}}
        if rfq:
            receipt["consulted_urls"].add(sig["contact_page_url"])
        research_once([city], old_day, lambda r=receipt: r, axis=axis)
    guard = Mock(return_value={"status": "verified_guard_ledger", "research_admission_blocker": "guarded_amount_limit"})
    monkeypatch.setattr(openai_pilot, "budget_snapshot", guard)
    provider = Mock(side_effect=AssertionError("must not invoke provider"))
    monkeypatch.setattr(openai_responses, "research_public_opportunities", provider)
    def verify(signals, consulted, domains, deadline, *, reader=None):
        checks = {}
        assert domains == ["budget-direct.test"]
        for sig in signals:
            assert sig["observed_date"] == today.isoformat()
            assert sig["published_date"] == old_day.isoformat()
            assert sig["source_url"] in consulted
            digest = hashlib.sha256(json.dumps(sig, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            checks[digest] = {"status": "verified_current_page", "source_url": sig["source_url"],
                              "checked_at": datetime.now(timezone.utc).isoformat(),
                              "contact_route_verified": bool(sig["contact_page_url"]),
                              "contact_page_url": sig["contact_page_url"]}
        return checks
    verify_mock = Mock(side_effect=verify)
    monkeypatch.setattr(openai_responses, "_verify_public_sources", verify_mock)
    monkeypatch.setattr(openai_responses, "_public_page_reader", lambda *args: lambda url: None)
    result = openai_responses.screen_live_opportunities(context(), [city])
    assert result["status"] == "screened_read_only"
    assert set(result["research"]["directly_revalidated_axes"]) == set(axes)
    assert result["research"]["search_calls"] == 0
    assert not result["research"]["unmeasured_attempt_axes"]
    assert result["verified_new_leads"] == 0 and not result["crm_written"]
    assert not result["sent_outreach"] and not result["outreach_authorized"]
    assert len(result["candidates"]) == 3
    assert all(row["new_discovery"] is False and row["evidence_status"] == "source_verified_candidate"
               for row in result["candidates"])
    assert all(item["status"] == "revalidated_sources_new_discovery_blocked"
               and item["candidate_count"] == 1 and not item["new_discovery_completed"]
               for item in result["revenue_axis_coverage"].values())
    assert result["verified_open_rfqs"] == 1
    rfq = next(row for row in result["candidates"] if row["verified_public_rfq"])
    assert rfq["internal_task"]["outreach_authorized"] is False
    assert rfq["internal_task"]["execution"] == "internal_review_only"
    # Same-source review uses the same durable claim and canonical dedup.
    replay = openai_responses.screen_live_opportunities(context([{"id": "fixture-existing",
        "name": "פרויקט בדיקה בניינים", "city": city}]), [city])
    assert replay["verified_open_rfqs"] == 0 and len(replay["candidates"]) == 2
    assert replay["research"]["receipt_reused"]
    assert verify_mock.call_count == 3
    provider.assert_not_called()
    for axis, item in result["research"]["axis_receipts"].items():
        assert item["method"] == "direct_revalidation"
        assert not item["new_discovery_completed"] and item["provider_trace"] is None
        assert list(item["direct_source_lineage"].values())[0]["origin_provider_response_id"] == "prior-" + axis
    # A stale/changed or inaccessible page is not resurrected by its old receipt.
    from services.business_events.research_receipt import revalidate_previous_sources
    import time
    unverified = revalidate_previous_sources([city], today, "residential_buildings",
        deadline=time.monotonic() + 10, verify=lambda *args: {})
    assert unverified["status"] == "previous_sources_not_currently_verified"
    empty = revalidate_previous_sources(["בית אריה"], today, "private_homes",
        deadline=time.monotonic() + 10, verify=Mock(side_effect=AssertionError("no source to read")))
    assert empty == {"status": "no_previous_source_evidence"}


def test_cursor_reaches_fourth_and_skips_interrupted_attempt(monkeypatch):
    from datetime import timedelta, datetime, timezone
    from services.business_events.research_receipt import revalidate_previous_sources, _signal_digest
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    from services.business_events.research_receipt import _identity
    import time
    create_all_tables()
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS", "cursor.test")
    day = date(2030, 3, 10)
    area = ["ראש העין"]
    axis = "private_homes"
    raws = [{"kind": "private_home", "project_name": f"פרויקט בית {i}", "city": area[0],
             "project_stage": "שלב שלד", "source_url": f"https://cursor.test/{i}",
             "published_date": (day-timedelta(days=1)).isoformat(), "observed_date": (day-timedelta(days=1)).isoformat(),
             "deadline": "", "evidence_text": f"פרויקט בית {i} ראש העין שלב שלד בית פרטי",
             "contact_page_url": "", "contact_route": "", "contact_evidence": ""} for i in range(1,5)]
    research_once(area, day-timedelta(days=1), lambda: {"signals":raws, "consulted_urls":{s["source_url"] for s in raws},
        "search_calls":1,"provider_trace":{"provider_response_id":"prior"}},axis=axis)
    reads=[]
    def attempt(today, interrupt=False):
        def verify(signals, consulted, domains, deadline):
            s=signals[0]
            reads.append(s["source_url"])
            if interrupt:
                raise KeyboardInterrupt()
            if not s["source_url"].endswith("/4"):
                return {}
            return {_signal_digest(s): {"status":"verified_current_page","source_url":s["source_url"],
                "checked_at":datetime.combine(today,datetime.min.time(),timezone.utc).isoformat()}}
        return research_once(area,today,Mock(side_effect=ProviderAccessBlocked("openai_pilot_lifetime_limit")),
            axis=axis,revalidate=lambda:revalidate_previous_sources(area,today,axis,
                deadline=time.monotonic()+10,verify=verify))
    with pytest.raises(KeyboardInterrupt):
        attempt(day, interrupt=True)
    with get_session() as db:
        row=db.get(TaskModel,_identity(area,day,axis)[0])
        assert row.status=="running" and row.output_data["direct_revalidation"]["attempts"][0]["status"]=="attempted"
    with pytest.raises(ProviderAccessBlocked,match="already_attempted"):
        attempt(day)
    assert reads==["https://cursor.test/1"]
    result=attempt(day+timedelta(days=1))
    assert reads==[f"https://cursor.test/{i}" for i in range(1,5)]
    assert result["signals"][0]["source_url"].endswith("/4")
    assert result["method"]=="direct_revalidation"


def test_five_business_days_direct_discovery_no_paid_calls_and_canonical_progress(monkeypatch):
    """Real receipt store, existing qualification and current source proof.
    Controlled public pages only; no production requests or CRM writes.
    """
    from datetime import datetime,timedelta,timezone
    from services.business_events.research_receipt import revalidate_previous_sources, _signal_digest
    from engines.lead_acquisition_engine import review_public_opportunities
    import time
    create_all_tables()
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS","new-direct.test")
    area=["רעננה"]
    axes=("private_homes","residential_buildings","referral_partners")
    start=date(2030,4,1)
    base="https://new-direct.test/"
    kinds={
        "private_homes":("פרויקט בית בדיקה","בית פרטי בשלב שלד דרושים חלונות אלומיניום","פנייה עסקית"),
        "residential_buildings":("מכרז פרויקט בדיקה","מגורים 22 דירות שלב שלד בקשת הצעות חלונות אלומיניום ותריסים","פורטל ספקים"),
        "referral_partners":("משרד שותפות בדיקה","ניהול פרויקטים פיקוח בנייה","פנייה עסקית")}
    links=[(base+axis,"פרויקט פיקוח מכרז") for axis in axes]
    calls=[]
    def fixture_context(rows=()):
        return {"health":"read_ok","source_freshness":"verified_same_version",
                "source_coverage":{"לידים":{"rows":10}},"snapshot_sha256":"a"*64,
                "governing_spec":{"health":"read_ok","revision":"fixture"},
                "prospect_records":list(rows),"lead_review":{"identified_records":len(rows)}}
    seen_tasks={}
    discovery_axes=set()
    denied=Mock(side_effect=ProviderAccessBlocked("openai_pilot_lifetime_limit"))
    for offset in range(5):
        today=start+timedelta(days=offset)
        for axis in axes:
            def read(url):
                calls.append((today,axis,url))
                if url==base:
                    return {"headings":["פרויקטים"],"text":"פרויקטים","links":links}
                if url!=base+axis:
                    return None
                name,scope,route=kinds[axis]
                text=f"{name} רעננה {scope} פורסם {start.isoformat()} {route}"
                if axis=="residential_buildings":
                    text+=f" מועד אחרון להגשה {(start+timedelta(days=15)).isoformat()}"
                # Day 3 changes content without inventing new identity; day 4
                # one source becomes unavailable, and CRM already contains another.
                if offset==2:
                    text+=" עדכון תנאי סף"
                if offset==3 and axis=="private_homes":
                    return None
                return {"headings":[name],"text":text,"links":[]}
            def verify(signals, consulted, domains, deadline):
                return {_signal_digest(s): {"status":"verified_current_page","source_url":s["source_url"],
                    "checked_at":datetime.combine(today,datetime.min.time(),timezone.utc).isoformat(),
                    "contact_route_verified":bool(s["contact_page_url"]),"contact_page_url":s["contact_page_url"]}
                    for s in signals if read(s["source_url"]) is not None}
            try:
                receipt=research_once(area,today,denied,axis=axis,
                    revalidate=lambda:revalidate_previous_sources(area,today,axis,deadline=time.monotonic()+10,
                                                                 discover=True,reader=read,verify=verify))
            except ProviderAccessBlocked:
                continue
            if receipt["method"]=="direct_discovery":
                discovery_axes.add(axis)
            rows=[{"id":"existing","name":kinds["residential_buildings"][0],"city":area[0]}] if offset>=3 else []
            result=review_public_opportunities(fixture_context(rows),receipt["signals"],area,today=today,
                consulted_urls=receipt["consulted_urls"],axis=axis,source_checks=receipt["source_checks"])
            assert not result["sent_outreach"] and not result["crm_written"] and result["verified_new_leads"]==0
            if axis=="residential_buildings" and offset>=3:
                assert not result["candidates"]
                continue
            for c in result["candidates"]:
                task=c["internal_task"]
                assert task and task["decision"]=="HOLD" and task["missing_gates"] and not task["outreach_authorized"]
                assert task["id"]==seen_tasks.setdefault(axis,task["id"])
                assert c["score"]>=0
            # A same-day replay cannot touch provider, source or queue again.
            before=len(calls)
            replay=research_once(area,today,Mock(side_effect=AssertionError("no retry")),axis=axis)
            assert replay["reused"] and len(calls)==before
    assert discovery_axes==set(axes) and set(seen_tasks)==set(axes)


def test_direct_extraction_requires_current_explicit_demand_and_official_identity():
    from services.business_events.research_receipt import _extract_direct_signal
    day=date(2030,4,1)
    area=["רעננה"]
    name="פרויקט בדיקה מגורים"
    page={"headings":[name],"text":name+" רעננה מגורים 22 דירות שלב שלד פורסם 2030-04-01"}
    assert _extract_direct_signal(page,"https://example.test/p",area,day,"residential_buildings") is None
    page["text"]+=" בקשת הצעות חלונות אלומיניום מועד אחרון להגשה 2030-04-05 פורטל ספקים"
    signal=_extract_direct_signal(page,"https://example.test/p",area,day,"residential_buildings")
    assert signal["kind"]=="aluminum_rfq" and signal["deadline"]=="2030-04-05"
    assert _extract_direct_signal(page,"https://example.test/p",area,date(2030,4,5),"residential_buildings") is None
    p={"headings":["אודותינו"],"text":"חברת בדיקה להנדסה הינה חברה לניהול פרויקטים ברעננה פנייה עסקית"}
    partner=_extract_direct_signal(p,"https://example.test/about",area,day,"referral_partners")
    assert partner and partner["project_name"]=="חברת בדיקה להנדסה"


def test_partial_direct_receipt_continues_only_unvisited_public_links(monkeypatch):
    """Same-day partial admission denial is a cursor, never a paid retry."""
    import time
    from datetime import datetime,timedelta,timezone
    from services.business_events.research_receipt import revalidate_previous_sources,_signal_digest,_identity
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    create_all_tables()
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS", "continuation-fixture.test")
    root="https://continuation-fixture.test/"
    url=root+"project"
    areas=["פתח תקווה"]
    day=date(2032,1,1)
    axis="private_homes"
    # Controlled monotonic clock exhausts only first bounded read; never sleep
    # or contact a live domain. Second run receives a new bounded window.
    clock=[100.0]
    calls=[]
    def read(site):
        calls.append(site)
        clock[0]+=2
        if site==root:
            return {"headings":["פרויקטים"],"text":"פרויקטים","links":[(url,"פרויקט חדש")]}
        if site==url:
            name="פרויקט בית בדיקה"
            return {"headings":[name],"text":f"{name} פתח תקווה בית פרטי בשלב שלד דרושים חלונות אלומיניום. פורסם {day.isoformat()}. פנייה עסקית.","links":[]}
        return None
    def verify(signals, consulted, domains, deadline):
        return {_signal_digest(s): {"status":"verified_current_page","source_url":s["source_url"],
                    "checked_at": datetime.combine(day,datetime.min.time(),timezone.utc).isoformat()}
                    for s in signals}
    def continue_with(window):
        return revalidate_previous_sources(areas,day,axis,deadline=clock[0]+window,
            discover=True,reader=read,verify=verify)
    denied=Mock(side_effect=ProviderAccessBlocked("openai_pilot_lifetime_limit"))
    with monkeypatch.context() as mp:
        mp.setattr(time,"monotonic",lambda:clock[0])
        with pytest.raises(ProviderAccessBlocked) as blocked:
            research_once(areas,day,denied,axis=axis,revalidate=lambda:continue_with(2))
        assert blocked.value.direct_revalidation_status=="direct_scan_partial_no_qualified"
        assert blocked.value.remaining_url_count==2
        assert blocked.value.direct_attempt_count==1
        assert calls==[root]
        receipt=research_once(areas,day,denied,axis=axis,revalidate=lambda:continue_with(10))
        assert receipt["method"]=="direct_discovery" and not receipt["reused"]
        assert receipt["signals"][0]["source_url"]==url
        assert receipt["search_calls"]==0 and receipt["remaining_url_count"]==0
        assert calls.count(root)==1 and calls.count(url)==1
        assert len(receipt["direct_attempts"])==len({a["id"] for a in receipt["direct_attempts"]})
        before=list(calls)
        replay=research_once(areas,day,denied,axis=axis,revalidate=lambda:continue_with(10))
        assert replay["reused"] and calls==before
    denied.assert_called_once()
    ident,_=_identity(areas,day,axis)
    with get_session() as s:
        row=s.get(TaskModel,ident)
        assert row.status=="failed" and row.retry_count==1
        assert row.output_data["reason"]=="openai_pilot_lifetime_limit"
        assert row.output_data.get("continued_at")


def test_partial_direct_without_unvisited_urls_stays_terminal(monkeypatch):
    create_all_tables()
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS", "no-unvisited.test")
    areas=["אריאל"]
    day=date(2032,1,1)
    denied=Mock(side_effect=ProviderAccessBlocked("openai_pilot_lifetime_limit"))
    direct=Mock(return_value={"status":"direct_scan_partial_no_qualified","remaining_url_count":0,
                             "attempts":[{"id":"a"*64,"status":"unavailable"}]})
    for _ in range(3):
        with pytest.raises(ProviderAccessBlocked) as blocked:
            research_once(areas,day,denied,axis="private_homes",revalidate=direct)
        assert blocked.value.remaining_url_count==0
        assert blocked.value.direct_attempt_count==1
    denied.assert_called_once(); direct.assert_called_once()


def test_unpadded_israeli_date_retains_exact_current_tender_evidence():
    import datetime as dt,time
    from services.business_events.research_receipt import _extract_direct_signal
    from services.business_events.openai_responses import _verify_public_sources
    from engines.lead_acquisition_engine import review_public_opportunities
    from skills.public_demand import public_date_evidenced
    from zoneinfo import ZoneInfo
    today=dt.datetime.now(ZoneInfo("Asia/Jerusalem")).date()
    due=today+dt.timedelta(days=4)
    pub=f"{today.day}.{today.month}.{today.year}"; due_text=f"{due.day}.{due.month}.{due.year}"
    name="מכרז פרויקט מגורים בדיקה"
    url="https://example.test/approved"
    area=["פתח תקווה"]
    page={"headings":[name],"text":f"{name} פתח תקווה מגורים 22 דירות שלב שלד בקשת הצעות חלונות אלומיניום ותריסים. פורסם {pub}. הגשה עד {due_text}. פורטל ספקים מוזמנים להגיש הצעות.","links":[]}
    ctx={"health":"read_ok","source_freshness":"verified_same_version","source_coverage":{"לידים":{"rows":1}},
         "snapshot_sha256":"a"*64,"governing_spec":{"health":"read_ok","revision":"fixture"},"prospect_records":[],"lead_review":{"identified_records":0}}
    sig=_extract_direct_signal(page,url,area,today,"residential_buildings")
    assert sig and sig["deadline"]==due.isoformat()
    checks=_verify_public_sources([sig],{url},["example.test"],time.monotonic()+3,reader=lambda _:page)
    assert checks
    outcome=review_public_opportunities(ctx,[sig],area,today=today,consulted_urls={url},axis="residential_buildings",source_checks=checks)
    assert len(outcome["candidates"])==1 and not outcome["rejected"]
    assert not outcome["sent_outreach"] and not outcome["candidates"][0]["ready_for_approval"]
    assert public_date_evidenced("5.1.2027",dt.date(2027,1,5))
    assert not public_date_evidenced("15.1.2027 5.1.20270 5/1.2027",dt.date(2027,1,5))


def test_partial_direct_claim_is_single_winner_across_processes(tmp_path):
    """A continuation uses the existing receipt claim, including contention."""
    import os,sys,subprocess
    from pathlib import Path
    db=tmp_path/"receipt.db"
    runs=tmp_path/"direct-calls"
    env={**os.environ,"DATABASE_URL":"sqlite:///"+str(db),"ENV":"test",
         "ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS":"atomic-direct.test","RUNS":str(runs),
         "PYTHONPATH":str(Path(__file__).resolve().parents[1])}
    seed='''from datetime import date
from services.storage.db import create_all_tables
from services.business_events.research_receipt import research_once
from routing.provider_access import ProviderAccessBlocked
create_all_tables()
def denied(): raise ProviderAccessBlocked("openai_pilot_lifetime_limit")
try: research_once(["אריאל"],date(2033,1,1),denied,axis="private_homes",revalidate=lambda:{"status":"direct_scan_partial_no_qualified","remaining_url_count":1,"attempts":[{"id":"a"*64,"status":"no_qualified_direct_evidence"}]})
except ProviderAccessBlocked: pass
'''
    subprocess.run([sys.executable,"-c",seed],env=env,check=True,capture_output=True,text=True,timeout=20)
    worker='''from datetime import date
import os,time
from services.business_events.research_receipt import research_once
from routing.provider_access import ProviderAccessBlocked
def denied(): raise AssertionError("paid/admission callback forbidden")
def direct():
    with open(os.environ["RUNS"],"a") as f: f.write("direct\\n")
    time.sleep(.35)
    return {"status":"direct_scan_partial_no_qualified","remaining_url_count":0,"attempts":[{"id":"a"*64,"status":"no_qualified_direct_evidence"},{"id":"b"*64,"status":"unavailable"}]}
try: research_once(["אריאל"],date(2033,1,1),denied,axis="private_homes",revalidate=direct)
except ProviderAccessBlocked: pass
'''
    children=[subprocess.Popen([sys.executable,"-c",worker],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) for _ in range(4)]
    for child in children:
        out,err=child.communicate(timeout=25)
        assert child.returncode==0,err
    assert runs.read_text().splitlines()==["direct"]


def test_ordinary_screen_is_direct_even_if_ai_is_disabled_or_available(monkeypatch):
    """Direct source collection is independent of paid admission; no fallback."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from services.business_events import openai_responses,openai_pilot
    from tests.test_public_opportunities import context
    create_all_tables()
    today=datetime.now(ZoneInfo('Asia/Jerusalem')).date()
    for i,enabled in enumerate(('false','true')):
        monkeypatch.setenv('ASHBEL_OPENAI_PILOT_ENABLED',enabled)
        monkeypatch.setenv('ASHBEL_SPECIALIST_PROVIDER','openai')
        monkeypatch.setenv('ASHBEL_OPENAI_SPECIALIST_MODEL',openai_pilot.MODEL)
        domain=f'direct-first-{i}.test'
        monkeypatch.setenv('ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS',domain)
        monkeypatch.setattr(openai_pilot,'budget_snapshot',lambda:{'status':'verified_guard_ledger'})
        monkeypatch.setattr(openai_pilot,'authorize',lambda *_:None)
        provider=Mock(side_effect=AssertionError('ordinary provider discovery forbidden'))
        monkeypatch.setattr(openai_responses,'research_public_opportunities',provider)
        reader=Mock(return_value={'headings':['פרויקטים'],'text':'ידיעות כלליות ללא ביקוש','links':[]})
        monkeypatch.setattr(openai_responses,'_public_page_reader',lambda *args:reader)
        result=openai_responses.screen_live_opportunities(context(),['פתח תקווה'])
        assert 'verified_new_leads' in result and not result['verified_new_leads'] and reader.called
        assert result['research']['search_calls']==0
        assert all(a['status']=='direct_sources_checked_no_qualified' for a in result['revenue_axis_coverage'].values())
        assert not any(a['new_discovery_completed'] for a in result['revenue_axis_coverage'].values())
        provider.assert_not_called()


def test_positive_partial_resumes_unvisited_and_preserves_verified_candidate(monkeypatch):
    import time
    from datetime import datetime,timezone
    from services.business_events.research_receipt import revalidate_previous_sources,_signal_digest
    create_all_tables()
    monkeypatch.setenv('ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS','positive-continuation.test')
    root='https://positive-continuation.test/';new_url=root+'new';day=date(2035,1,1);areas=['פתח תקווה'];axis='private_homes'
    clock=[100.0];calls=[]
    def read(url):
        calls.append(url);clock[0]+=2
        if url not in {root,new_url}: return None
        name='פרויקט בית ראשון' if url==root else 'פרויקט בית שני'
        return {'headings':[name],'text':f'{name} פתח תקווה בית פרטי בשלב שלד דרושים חלונות אלומיניום. פורסם {day.isoformat()}. פנייה עסקית.',
                'links':[(new_url,'פרויקט חדש')] if url==root else []}
    def verify(signals,consulted,domains,deadline):
        return {_signal_digest(s):{'status':'verified_current_page','source_url':s['source_url'],
            'checked_at':datetime.combine(day,datetime.min.time(),timezone.utc).isoformat()} for s in signals}
    def run(window):
        return revalidate_previous_sources(areas,day,axis,deadline=clock[0]+window,discover=True,reader=read,verify=verify)
    provider=Mock(side_effect=AssertionError('provider must never be invoked'))
    with monkeypatch.context() as mp:
        mp.setattr(time,'monotonic',lambda:clock[0])
        first=research_once(areas,day,provider,axis=axis,revalidate=lambda:run(2),prefer_direct=True)
        assert first['direct_scan_partial'] and first['remaining_url_count']==2 and len(first['signals'])==1
        assert calls==[root]
        second=research_once(areas,day,provider,axis=axis,revalidate=lambda:run(10),prefer_direct=True)
        assert second['remaining_url_count']==0
        assert {s['source_url'] for s in second['signals']}=={root,new_url}
        assert second['source_checks'][_signal_digest(first['signals'][0])]==first['source_checks'][_signal_digest(first['signals'][0])]
        assert calls.count(root)==1 and calls.count(new_url)==1
        before=list(calls)
        assert research_once(areas,day,provider,axis=axis,revalidate=lambda:run(10),prefer_direct=True)['reused']
        assert calls==before
    provider.assert_not_called()


def test_direct_axis_not_reached_yet_precedes_a_partial_axis(monkeypatch):
    from services.business_events.research_receipt import fair_axis_order
    create_all_tables()
    monkeypatch.setenv('ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS','fair-direct.test')
    day=date(2035,1,1);areas=['פתח תקווה'];axes=('private_homes','residential_buildings','referral_partners')
    denied=Mock(side_effect=ProviderAccessBlocked('public_research_direct_only'))
    with pytest.raises(ProviderAccessBlocked):
        research_once(areas,day,denied,axis=axes[0],revalidate=lambda:{'status':'direct_scan_partial_no_qualified','remaining_url_count':1,'attempts':[{'id':'b'*64,'status':'no_qualified_direct_evidence'}]})
    assert fair_axis_order(areas,day,axes,same_day=True)==(axes[1],axes[2],axes[0])
