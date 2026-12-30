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
    def verify(signals, consulted, domains, deadline):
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
    assert unverified == {"status": "previous_sources_not_currently_verified"}
    empty = revalidate_previous_sources(["בית אריה"], today, "private_homes",
        deadline=time.monotonic() + 10, verify=Mock(side_effect=AssertionError("no source to read")))
    assert empty == {"status": "no_previous_source_evidence"}
