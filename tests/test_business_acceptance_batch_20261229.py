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
            assert plan["priority_items"][0]["action"] == "לחייג ללקוח"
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
    for invalid in ([item("ws1","completed"),item("ws2","completed"),item("ws3","searching")],
                    [item("ws1","searching","open_page"),item("ws1","completed"),item("ws2","completed")],
                    [item("ws1","completed"),item("ws1","completed")]):
        with pytest.raises(ProviderResponseError,match="openai_research_tool_missing_or_excess"):
            run(invalid)
