"""Offline regression for owner acceptance cases; no external calls or writes."""
from datetime import date, timedelta
from pathlib import Path

from api.routes.owner_chat import _resolve_prospecting_areas
from api.routes.owner_chat_intent import call_queue_reply
from engines.lead_acquisition_engine import screen_existing_prospects
from services.integrations.business_source import _scheduled_lead_followups, context_plan


def test_scope_defaults_current_and_never_caps_at_four(monkeypatch):
    cities = ["פתח תקווה", "ראש העין", "כפר סבא", "רעננה", "הוד השרון", "הרצליה", "נתניה"]
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_AREAS", ",".join(cities))
    assert set(_resolve_prospecting_areas("אתר הזדמנויות בשלושת הצירים", ["מרכז"])) == set(cities)
    assert set(_resolve_prospecting_areas("אתר בפתח תקווה, כפר סבא, רעננה, הרצליה ונתניה", ["רעננה"])) == {"פתח תקווה", "כפר סבא", "רעננה", "הרצליה", "נתניה"}
    assert _resolve_prospecting_areas("אתר לידים בנתניה", ["פתח תקווה"], {"last_request": "פתח תקווה"}) == ("נתניה",)
    assert _resolve_prospecting_areas("אתר במודיעין", ["מודיעין"]) == ("מודיעין",)


def test_native_scope_uses_city_not_broad_region():
    rows = [dict(id=str(i), name=f"fixture-{i}", city=city, area=area, status=status,
                 relevance="חם", stage="שלד", work_type="חלונות")
            for i, (city, area, status) in enumerate([
                ("פתח תקווה", "מרכז", "חדש"), ("הרצליה", "פתח תקווה והשרון", "מעקב"),
                ("פתח תקווה", "מרכז", "סגור"), ("ראש העין", "מרכז", "חדש")])]
    result = screen_existing_prospects(rows, ["פתח תקווה"])
    assert [r["city"] for r in result["candidates"]] == ["פתח תקווה"]
    assert result["outreach_authorized"] is False


def test_five_days_preserve_overdue_without_call_or_different_date():
    start = date(2026, 12, 28)
    lead = {"_row": 7, "שם הלקוח": "fixture", "מזהה ליד": "SYNTHETIC-7",
            "סטטוס": "מעקב", "פעולה הבאה": "לחייג ללקוח", "תאריך פעולה": "2026-12-29",
            "סיכום ומעקב": "fixture", "הרשאת פנייה": "לא מאושר"}
    for day in range(5):
        today = start + timedelta(days=day)
        items = _scheduled_lead_followups([lead], [], today, "fixture")
        plan = context_plan({"health": "read_ok", "decisions": [], "actions": [],
                            "lead_followups": items, "capacity_state": "confirmed"}, limit=3)
        assert items[0]["due_date"] == "2026-12-29"
        if day == 0:
            assert items[0]["disposition"] == "future"
            assert not plan["priority_items"]
        elif day == 1:
            assert plan["priority_items"][0]["contact_gate"] == "needs_review"
            assert plan["priority_items"][0]["kind"] == "internal"
            assert "ללא פנייה" in plan["priority_items"][0]["action"]
            assert call_queue_reply({"actions": [], "lead_followups": items})[1] == 0
        else:
            assert plan["overdue_review_count"] == 1
            assert plan["priority_items"][0]["overdue_review"] is True
            assert plan["priority_items"][0]["recorded_action"] == "לחייג ללקוח"
            assert "ללא פנייה" in plan["priority_items"][0]["action"]
            assert call_queue_reply({"actions": [], "lead_followups": items})[1] == 0
    assert lead["תאריך פעולה"] == "2026-12-29"


def test_project_natural_language_audit_resolves_exact_live_project():
    from tests.test_project_spec_audit import _tables
    from services.integrations.pricing_reference import audit_project_question
    r = audit_project_question("בדוק מפרט ועלויות של test. השווה הצעות על תכולה זהה, רווחיות ותזרים.", tables=_tables())
    assert r["status"] == "review_required"
    assert audit_project_question("בדוק מפרט של tes", tables=_tables())["status"] == "blocked"


def test_frontend_blocked_research_is_not_no_evidence():
    js = (Path(__file__).resolve().parents[1] / "ui/js/shell.js").read_text()
    assert "item.status==='research_blocked' ? 'המחקר נחסם" in js
    assert "evidence.project_audit_detail" in js

def test_same_id_searching_transition_counted_once_but_conflicts_block(monkeypatch):
    import json
    from types import SimpleNamespace as NS
    from unittest.mock import MagicMock
    import pytest
    from tests.test_public_opportunities import AREA, TODAY, SIGNAL
    from services.business_events.openai_responses import research_public_opportunities, ProviderResponseError
    for k, v in {"ASHBEL_AI_SPECIALISTS_ENABLED":"true","ASHBEL_SPECIALIST_PROVIDER":"openai",
                 "ASHBEL_OPENAI_SPECIALIST_MODEL":"fixture","OPENAI_API_KEY":"fixture",
                 "ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS":"example.test"}.items():
        monkeypatch.setenv(k,v)
    monkeypatch.delenv("ASHBEL_OPENAI_PILOT_ENABLED", raising=False)
    factory = MagicMock()
    def item(id_, status, action="search"):
        return NS(type="web_search_call", id=id_, status=status, action=NS(type=action,sources=[NS(url=SIGNAL["source_url"])]))
    def run(items):
        factory.return_value.__enter__.return_value.responses.create.return_value = NS(
            status="completed",id="fixture",model="fixture",usage=NS(),
            output_text=json.dumps({"signals":[SIGNAL]}),output=items)
        return research_public_opportunities(AREA,TODAY,client_factory=factory)
    r=run([item("ws1","searching"),item("ws1","completed"),item("ws2","completed")])
    assert r["search_calls"]==2 and r["completed_search_calls"]==2
    assert r["provider_trace"]["research_tool_receipt"]["duplicate_status_transitions"]==1
    r=run([item("ws1","searching"),item("ws2","searching"),item("ws1","completed"),item("ws2","completed")])
    assert r["search_calls"]==2 and r["completed_search_calls"]==2
    for invalid in ([item("ws1","completed"),item("ws2","completed"),item("ws3","searching"),item("ws4","searching")],
                    [item(None,"completed"),item(None,"completed"),item(None,"searching")],
                    [item("ws1","completed"),item("ws2","completed"),item("ws3","searching")],
                    [item("ws1","searching","open_page"),item("ws1","completed"),item("ws2","completed")],
                    [item("ws1","completed"),item("ws1","completed")]):
        with pytest.raises(ProviderResponseError,match="openai_research_tool_missing_or_excess"):
            run(invalid)

def test_large_qa_packet_keeps_full_draft_and_all_report_values():
    import hashlib, json
    from services.business_events.ai_specialists import _qa_prompt, _compact_qa_value
    def unpack(value):
        if isinstance(value, dict) and set(value)=={"columns","rows"}:
            return [dict(zip(value["columns"],[unpack(v) for v in row])) for row in value["rows"]]
        if isinstance(value,dict):return {k:unpack(v) for k,v in value.items()}
        if isinstance(value,list):return [unpack(v) for v in value]
        return value
    repeated={"opening_status":"linked_unapproved","recorded_source_ref":"fixture",
              "quote_scope_verified":False,"manufacturing_cost_verified":False,
              "complete_price_before_vat_agorot":None,"same_origin_width_mm":1500,
              "same_origin_height_mm":2400,"issues":["גובה שונה","זיגוג חסר","הרכבה לא אומתה"]}
    report={"project":"fixture","openings":[{**repeated,"part":str(i)} for i in range(15)],
            "quote_comparisons":[{"differences":[{**repeated,"part":str(i)} for i in range(15)],
                                  "missing_commercial_scope":["ייצור","התקנה","תשלום"]}]}
    draft="החלטה: HOLD, צריך מקור תקף.\n"+("ראיית מקור מלאה. "*230)
    source={"project_spec_review":report,"ceo_draft":draft,
            "ceo_draft_sha256":hashlib.sha256(draft.encode()).hexdigest(),
            "rules_excerpt":"הנחיות קיימות. "*140,
            "deliberation":{"prior_task_ids":{"sales":"fixture"},"questions":{}}}
    answers={r:{"status":"completed_advice_only","role":r,"assessment":"נדרש אימות",
                "next_action":"בדיקת ראיה","missing":["חסר מקור"],"evidence_refs":["fixture"],
                "revision_reason":"חסר","peer_reply":{"status":"unresolved","text":"חסר תשלום"},
                "task_id":r,"provider_response_id":"response_"+r,
                "transport_diagnostics":"x"*1800} for r in ("sales","engineering","pricing","procurement","operations","finance")}
    original=json.dumps({"source":source,"specialists":answers},ensure_ascii=False,separators=(",",":"))
    assert len(original)>24000
    packet, compact = _qa_prompt(source,answers)
    decoded=json.loads(packet)
    assert compact and len(packet)<=24000
    assert unpack(decoded["source"]["project_spec_review"])==report
    assert decoded["source"]["ceo_draft"]==draft
    assert decoded["source"]["ceo_draft_sha256"]==source["ceo_draft_sha256"]
    assert all(decoded["specialists"][r]["peer_reply"]==answers[r]["peer_reply"] for r in answers)
    assert unpack(_compact_qa_value(report))==report


def test_prospecting_payload_uses_exact_audited_shortlist_history_and_not_unrelated_records():
    from services.business_events.ai_specialists import _payload
    row={"id":"SYNTHETIC-001","name":"fixture lead","city":"פתח תקווה","status":"מעקב",
         "stage":"שלד","work_type":"חלונות","relevance":"חם",
         "range":"'לידים'!A9:AE9","source_history":"הלקוח דיווח על שלב שלד, טרם קיבל מפרט. טלפון 0501234567",
         "recorded_next_action":"לבדוק אם התקבל מפרט","recorded_followup":"2026-12-30",
         "recorded_last_contact":"2026-12-10","contact_permission":"לא מאושר",
         "source_verification_status":"לא מאומת"}
    event={"source_ref":"ashbelos:owner-console","facts":{"review_scope":"prospecting"}}
    ctx={"actions":[{"subject":"unrelated","disposition":"actionable","evidence":{"range":"fixture"}}],
         "snapshot_sha256":"fixture","prospect_records":[row],
         "verified_prospecting_selection":{"records_read":1,"eligible":1,"candidates":[row]},
         "governing_spec":{"health":"read_ok","revision":"fixture","text":"fixture"}}
    source=_payload(event,ctx)
    assert source["allowed_refs"]==[row["range"]]
    assert source["items"][0]["history_status"]=="recorded"
    assert "0501234567" not in source["items"][0]["history"]
    assert "טרם קיבל מפרט" in source["items"][0]["history"]
    assert source["items"][0]["action"]==row["recorded_next_action"]
    assert source["crm_prospecting"]["outreach_authorized"] is False
