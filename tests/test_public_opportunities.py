"""Bounded source-evidence sales review, no CRM writes or billable provider calls."""
import datetime as dt
import json
import unittest
from unittest.mock import patch, MagicMock
from types import SimpleNamespace as NS

from engines.lead_acquisition_engine import review_public_opportunities
from services.business_events.openai_responses import research_public_opportunities, ProviderResponseError
from routing.provider_access import ProviderAccessBlocked


TODAY = dt.date(2026, 12, 27)
AREA = ["פתח תקווה"]
SIGNAL = {
    "kind": "residential_project", "project_name": "פרויקט בדיקה",
    "city": AREA[0], "project_stage": "חפירת מרתף",
    "source_url": "https://example.test/project", "published_date": "2026-12-02",
    "observed_date": "2026-12-27", "deadline": "",
    "evidence_text": "פרויקט מגורים בפתח תקווה בשלב חפירת מרתף",
    "contact_page_url": "", "contact_route": "", "contact_evidence": "",
}


def context(rows=()):
    return {"health": "read_ok", "source_freshness": "verified_same_version",
            "source_coverage": {"לידים": {"rows": 10}}, "snapshot_sha256": "a" * 64,
            "governing_spec": {"health": "read_ok", "revision": "fixture"},
            "prospect_records": list(rows), "lead_review": {"identified_records": len(rows)}}


class PublicOpportunityTest(unittest.TestCase):
    def test_one_prospect_is_not_an_rfq_or_written(self):
        result = review_public_opportunities(context(), [SIGNAL], AREA, today=TODAY)
        self.assertEqual(result["status"], "screened_read_only")
        self.assertEqual(result["verified_new_leads"], 0)
        self.assertEqual(result["verified_open_rfqs"], 0)
        self.assertFalse(result["crm_written"])
        self.assertFalse(result["sent_outreach"])
        self.assertFalse(result["outreach_authorized"])
        candidate = result["candidates"][0]
        self.assertEqual(candidate["category"], "research_prospect")
        self.assertTrue(candidate["approval_required"])
        self.assertIn("האם עבודות האלומיניום", candidate["approval_draft"])

    def test_existing_name_and_duplicate_batch(self):
        row = {"id": "fixture", "name": "פרויקט-בדיקה"}
        r = review_public_opportunities(context([row]), [SIGNAL], AREA, today=TODAY)
        self.assertEqual(r["rejected"][0]["reason"], "possible_existing_crm_record")
        r = review_public_opportunities(context(), [SIGNAL, SIGNAL], AREA, today=TODAY)
        self.assertEqual(len(r["candidates"]), 1)
        self.assertEqual(r["rejected"][0]["reason"], "batch_duplicate")

    def test_shared_url_distinct_evidenced_lots_in_either_order(self):
        a = {**SIGNAL, "project_name": "יזם בדיקה מגרש 200",
             "evidence_text": "פרויקט מגורים בפתח תקווה בשלב חפירת מרתף מגרש 200"}
        b = {**SIGNAL, "project_name": "יזם בדיקה מגרש 3",
             "evidence_text": "פרויקט מגורים בפתח תקווה בשלב חפירת מרתף מגרש 3"}
        for batch in ([a, b, a], [b, a, b]):
            r = review_public_opportunities(context(), batch, AREA, today=TODAY)
            self.assertEqual({v["project_name"] for v in r["candidates"]},
                             {a["project_name"], b["project_name"]})
            self.assertEqual(r["rejected"], [{"signal_index": 2, "reason": "batch_duplicate"}])
            self.assertFalse(r["crm_written"])
            self.assertEqual(r["verified_new_leads"], 0)
        row = {"id": "existing", "name": b["project_name"], "city": b["city"],
               "source_url": b["source_url"]}
        for batch in ([a, b], [b, a]):
            r = review_public_opportunities(context([row]), batch, AREA, today=TODAY)
            self.assertEqual([v["project_name"] for v in r["candidates"]], [a["project_name"]])
            self.assertEqual(r["rejected"][0]["reason"], "possible_existing_crm_record")

    def test_shared_url_ambiguous_or_same_lot_stays_blocked(self):
        a = {**SIGNAL, "project_name": "יזם בדיקה מגרש 3",
             "evidence_text": SIGNAL["evidence_text"] + " מגרש 3"}
        alias = {**a, "project_name": "שם חלופי מגרש 3"}
        unknown = {**SIGNAL, "project_name": "פרויקט בלי זיהוי"}
        mismatch = {**a, "project_name": "יזם בדיקה מגרש 200"}
        for second in (alias, unknown):
            r = review_public_opportunities(context(), [a, second], AREA, today=TODAY)
            self.assertEqual(len(r["candidates"]), 1)
            self.assertEqual(r["rejected"][0]["reason"], "batch_duplicate")
        row = {"id": "existing", "name": "פרויקט בלי זיהוי", "city": a["city"],
               "source_url": a["source_url"]}
        r = review_public_opportunities(context([row]), [a], AREA, today=TODAY)
        self.assertEqual(r["rejected"][0]["reason"], "possible_existing_crm_record")
        r = review_public_opportunities(context(), [mismatch], AREA, today=TODAY)
        self.assertEqual(r["rejected"][0]["reason"], "project_lot_not_evidenced")

    def test_rfq_expired_and_explicit_open_candidate(self):
        rfq = {**SIGNAL, "kind": "aluminum_rfq", "deadline": "2027-01-05",
               "evidence_text": SIGNAL["evidence_text"] + " מכרז אלומיניום הגשת הצעות 05.01.2027"}
        result = review_public_opportunities(context(), [rfq], AREA, today=TODAY)
        self.assertEqual(result["candidates"][0]["category"], "rfq_needs_verification")
        self.assertEqual(result["verified_open_rfqs"], 0)
        closed = {**rfq, "deadline": "2026-12-26"}
        result = review_public_opportunities(context(), [closed], AREA, today=TODAY)
        self.assertEqual(result["rejected"][0]["reason"], "expired_or_same_day_deadline")

    def test_evidence_and_source_policy_fail_closed(self):
        variants = [{**SIGNAL, "evidence_text": "משרד בפתח תקווה בשלב חפירת מרתף"},
                    {**SIGNAL, "published_date": "2026-01-01"},
                    {**SIGNAL, "source_url": "http://example.test"},
                    {**SIGNAL, "evidence_text": SIGNAL["evidence_text"] + " fake@example.test"},
                    {**SIGNAL, "city": "רעננה"}]
        r = review_public_opportunities(context(), variants, AREA, today=TODAY)
        self.assertEqual(len(r["rejected"]), len(variants))
        self.assertEqual(r["candidates"], [])
        for changed in [{"source_freshness": "not_verified"}, {"governing_spec": {}},
                        {"lead_review": {"identified_records": 8}}]:
            r = review_public_opportunities({**context(), **changed}, [SIGNAL], AREA, today=TODAY)
            self.assertEqual(r["status"], "blocked")

    def test_provider_requires_authorized_injected_transport(self):
        with self.assertRaises(ProviderAccessBlocked):
            research_public_opportunities(AREA, TODAY)
        response = NS(status="completed", id="fixture_response", model="fixture_model", usage=NS(),
                      output_text=json.dumps({"signals": [SIGNAL]}),
                      output=[NS(type="web_search_call", status="completed",
                                 action=NS(sources=[NS(url=SIGNAL["source_url"])]))])
        factory = MagicMock()
        create = factory.return_value.__enter__.return_value.responses.create
        create.return_value = response
        opts = {"ASHBEL_AI_SPECIALISTS_ENABLED": "true", "ASHBEL_SPECIALIST_PROVIDER": "openai",
                "ASHBEL_OPENAI_SPECIALIST_MODEL": "fixture_model", "OPENAI_API_KEY": "fixture_only",
                "ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS": "example.test"}
        with patch.dict("os.environ", opts, clear=False):
            research = research_public_opportunities(AREA, TODAY, client_factory=factory)
        kwargs = create.call_args.kwargs
        self.assertEqual(kwargs["max_tool_calls"], 2)
        self.assertEqual(kwargs["tool_choice"], "required")
        self.assertFalse(kwargs["store"])
        self.assertEqual(kwargs["tools"], [{"type": "web_search", "filters": {"allowed_domains": ["example.test"]}}])
        r = review_public_opportunities(context(), research["signals"], AREA, today=TODAY,
                                        consulted_urls=research["consulted_urls"])
        self.assertEqual(r["candidates"][0]["evidence_status"], "provider_consulted_unverified")
        r = review_public_opportunities(context(), [SIGNAL], AREA, today=TODAY,
                                        consulted_urls={"https://example.test/other"})
        self.assertEqual(r["rejected"][0]["reason"], "source_not_consulted")

    def test_direct_screen_never_promotes_unverified_candidates_or_uses_paid_search(self):
        from services.business_events.openai_responses import screen_live_opportunities
        from services.business_events import research_receipt as ledger
        day=dt.datetime.now(dt.timezone.utc).astimezone(__import__("zoneinfo").ZoneInfo("Asia/Jerusalem")).date()
        signal={**SIGNAL,"published_date":day.isoformat(),"observed_date":day.isoformat()}
        def direct(areas,today,fetch,*,axis,prefer_direct,**kwargs):
            self.assertTrue(prefer_direct)
            return {"signals":[signal] if axis=="residential_buildings" else [],"consulted_urls":{SIGNAL["source_url"]},"search_calls":0,
                "method":"direct_discovery","provider_trace":None,"discovery_blocked_reason":"public_research_direct_evidence_preferred",
                "direct_revalidation_status":"verified_direct_sources","direct_source_lineage":{},"source_checks":{}}
        with patch.object(ledger,"fair_axis_order",side_effect=lambda _a,_d,targets,**kw:targets),patch.object(ledger,"research_once",side_effect=direct),patch("services.business_events.openai_responses.research_public_opportunities") as search:
            self.assertEqual(screen_live_opportunities({**context(),"health":"blocked"},AREA)["status"],"blocked")
            result=screen_live_opportunities(context(),AREA,allow_paid_discovery=True)
            search.assert_not_called()
        self.assertEqual(result["status"],"screened_read_only")
        self.assertEqual(result["verified_new_leads"],0)
        self.assertFalse(result["crm_written"]);self.assertFalse(result["sent_outreach"])

    def test_provider_annotations_require_completed_search_and_allowed_source(self):
        factory = MagicMock()
        create = factory.return_value.__enter__.return_value.responses.create
        receipt = NS(type="web_search_call", status="completed", action=NS(sources=[]))
        annotation = NS(type="url_citation", url=SIGNAL["source_url"])
        message = NS(type="message", content=[NS(annotations=[annotation])])
        response = NS(status="completed", id="fixture_response", model="fixture_model", usage=NS(),
                      output_text=json.dumps({"signals": [SIGNAL]}), output=[receipt, message])
        create.return_value = response
        opts = {"ASHBEL_AI_SPECIALISTS_ENABLED": "true", "ASHBEL_SPECIALIST_PROVIDER": "openai",
                "ASHBEL_OPENAI_SPECIALIST_MODEL": "fixture_model", "OPENAI_API_KEY": "fixture_only",
                "ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS": "example.test"}
        with patch.dict("os.environ", opts, clear=False):
            research = research_public_opportunities(AREA, TODAY, client_factory=factory)
            self.assertEqual(research["consulted_urls"], {SIGNAL["source_url"]})
            response.output = [message]
            with self.assertRaises(ProviderResponseError) as blocked:
                research_public_opportunities(AREA, TODAY, client_factory=factory)
            self.assertEqual(blocked.exception.reason, "openai_research_tool_missing_or_excess")
            self.assertEqual(blocked.exception.trace["provider_response_id"], response.id)
            response.output = [receipt, message]
            annotation.url = "https://outside.test/project"
            with self.assertRaises(ProviderResponseError) as blocked:
                research_public_opportunities(AREA, TODAY, client_factory=factory)
            self.assertEqual(blocked.exception.reason, "openai_research_no_allowed_source")

    def test_authenticated_route_source_evidence_no_paid_transport(self):
        try:
            from flask import Flask
        except ImportError:
            self.skipTest("Flask not installed")
        from api.routes.lead_ops import bp
        app = Flask(__name__)
        app.register_blueprint(bp, url_prefix="/api")
        test = app.test_client()
        from zoneinfo import ZoneInfo
        day = dt.datetime.now(ZoneInfo("Asia/Jerusalem")).date().isoformat()
        signal = {**SIGNAL, "published_date": day, "observed_date": day}
        with patch.dict("os.environ", {"OS_API_KEY": "fixture_api_key"}, clear=False), \
             patch("services.integrations.business_source.load_business_context", return_value=context()), \
             patch("services.integrations.governing_spec.load_governing_spec", return_value=context()["governing_spec"]), \
             patch("engines.lead_acquisition_engine.run_acquisition", side_effect=AssertionError("legacy write path")):
            payload = {"mode": "source_evidence", "signals": [signal], "areas": AREA}
            self.assertEqual(test.post("/api/lead_ops/discover", json=payload).status_code, 401)
            auth = {"X-API-Key": "fixture_api_key"}
            r = test.post("/api/lead_ops/discover", json=payload, headers=auth)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json["candidates"][0]["category"], "research_prospect")
            self.assertFalse(r.json["crm_written"])
            r = test.post("/api/lead_ops/discover",
                          json={"mode": "authorized_research", "areas": AREA}, headers=auth)
            self.assertEqual(r.status_code, 503)
            self.assertEqual(r.json["reason"], "public_research_direct_only")


def test_three_revenue_channels_remain_unverified_and_never_send():
    home = {**SIGNAL, "kind": "private_home", "project_name": "בית בדיקה",
            "source_url": "https://example.test/home",
            "evidence_text": "בית פרטי בפתח תקווה בשלב חפירת מרתף"}
    partner = {**SIGNAL, "kind": "referral_partner", "project_name": "פיקוח בדיקה",
               "source_url": "https://example.test/partner", "project_stage": "פיקוח בנייה",
               "evidence_text": "משרד פיקוח בנייה בפתח תקווה"}
    signals = [SIGNAL, home, partner]
    result = review_public_opportunities(context(), signals, AREA, today=TODAY,
                                        consulted_urls={s["source_url"] for s in signals})
    assert {c["category"] for c in result["candidates"]} == {
        "research_prospect", "private_home_prospect", "referral_partner_prospect"}
    assert result["verified_new_leads"] == 0
    assert result["verified_open_rfqs"] == 0
    assert result["sent_outreach"] is False
    assert result["crm_written"] is False
    assert all(c["approval_required"] for c in result["candidates"])
    assert {k: v["candidate_count"] for k,v in result["revenue_axis_coverage"].items()} == {
        "private_homes": 1, "residential_buildings": 1, "referral_partners": 1}
    assert "שיתוף פעולה" in next(c for c in result["candidates"]
                                if c["category"] == "referral_partner_prospect")["approval_draft"]
    invalid = {**partner, "evidence_text": "חנות בפתח תקווה בשלב פיקוח בנייה".replace("פיקוח בנייה", "פתיחה"),
               "project_stage": "פתיחה"}
    result = review_public_opportunities(context(), [invalid], AREA, today=TODAY)
    assert result["rejected"][0]["reason"] == "partner_scope_not_evidenced"


def test_axis_coverage_distinguishes_missing_evidence():
    result = review_public_opportunities(context(), [SIGNAL], AREA, today=TODAY)
    coverage = result["revenue_axis_coverage"]
    assert coverage["residential_buildings"]["candidate_count"] == 1
    assert coverage["private_homes"]["status"] == "no_qualified_evidence_in_batch"
    assert coverage["referral_partners"]["status"] == "no_qualified_evidence_in_batch"


def test_research_axis_filters_cross_axis_and_skips_exact_prior_receipt():
    from types import SimpleNamespace as NS
    from unittest.mock import MagicMock, patch
    partner = {**SIGNAL, "kind": "referral_partner", "project_name": "Fixture Partner",
               "source_url": "https://example.test/partner"}
    create_factory = MagicMock()
    create = create_factory.return_value.__enter__.return_value.responses.create
    create.return_value = NS(status="completed", id="fixture", model="fixture", usage=NS(),
        output_text=json.dumps({"signals": [SIGNAL, partner]}),
        output=[NS(type="web_search_call", status="completed",
                   action=NS(sources=[NS(url=SIGNAL["source_url"]), NS(url=partner["source_url"])]))])
    opts = {"ASHBEL_AI_SPECIALISTS_ENABLED":"true", "ASHBEL_SPECIALIST_PROVIDER":"openai",
            "ASHBEL_OPENAI_SPECIALIST_MODEL":"fixture", "OPENAI_API_KEY":"fixture-only",
            "ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS":"example.test"}
    with patch.dict("os.environ", opts, clear=False):
        result = research_public_opportunities(AREA, TODAY, client_factory=create_factory,
                                               axis="referral_partners", recent=[partner])
        assert result["signals"] == []
        assert result["previous_exact_repeats_skipped"] == 1
        assert "referral_partners" in create.call_args.kwargs["input"]
        changed = {**partner, "project_stage":"new stage"}
        create.return_value.output_text = json.dumps({"signals": [changed]})
        result = research_public_opportunities(AREA, TODAY, client_factory=create_factory,
                                               axis="referral_partners", recent=[partner])
        assert result["signals"] == [changed]


def test_contact_page_requires_consultation_and_never_claims_permission():
    signal = {**SIGNAL, "contact_page_url": "https://example.test/vendor",
              "contact_route": "vendor_portal",
              "contact_evidence": "פרויקט בדיקה – מאגר ספקים ורכש"}
    consulted = {signal["source_url"], signal["contact_page_url"]}
    result = review_public_opportunities(context(), [signal], AREA, today=TODAY, consulted_urls=consulted)
    route = result["candidates"][0]["contact_route"]
    assert route["channel"] == "vendor_portal"
    assert route["status"] == "provider_consulted_route_needs_verification"
    assert route["permission_verified"] is False and route["can_send"] is False
    result = review_public_opportunities(context(), [signal], AREA, today=TODAY, consulted_urls={signal["source_url"]})
    assert result["candidates"][0]["contact_route"]["status"] == "contact_route_unverified"
    result = review_public_opportunities(context(), [{**signal, "contact_evidence": "מאגר ספקים של עסק אחר"}], AREA,
                                         today=TODAY, consulted_urls=consulted)
    assert result["candidates"][0]["contact_route"]["status"] == "contact_route_unverified"


def test_partial_search_receipt_never_trusts_uncompleted_citations():
    factory = MagicMock()
    completed = NS(type="web_search_call", status="completed",
                   action=NS(type="open_page", url=SIGNAL["source_url"], sources=[]))
    failed = NS(type="web_search_call", status="incomplete",
                action=NS(sources=[NS(url="https://example.test/unsourced")]))
    message = NS(type="message", content=[NS(annotations=[NS(type="url_citation", url="https://example.test/unsourced")])])
    response = NS(status="completed", id="fixture", model="fixture", usage=NS(),
                  output_text=json.dumps({"signals": [SIGNAL]}), output=[completed, failed, message])
    factory.return_value.__enter__.return_value.responses.create.return_value = response
    with patch.dict("os.environ", {"ASHBEL_AI_SPECIALISTS_ENABLED": "true",
            "ASHBEL_SPECIALIST_PROVIDER": "openai", "ASHBEL_OPENAI_SPECIALIST_MODEL": "fixture",
            "OPENAI_API_KEY": "fixture", "ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS": "example.test"}):
        result = research_public_opportunities(AREA, TODAY, client_factory=factory)
    assert result["consulted_urls"] == {SIGNAL["source_url"]}
    assert result["partial_tool_receipt"] is True


def test_undated_partner_requires_independent_current_page():
    import hashlib
    partner = {**SIGNAL, "kind": "referral_partner", "project_name": "פיקוח בדיקה",
               "project_stage": "פיקוח", "published_date": "",
               "evidence_text": "פיקוח בדיקה פיקוח בנייה פרטית בפתח תקווה"}
    consulted = {partner["source_url"]}
    blocked = review_public_opportunities(context(), [partner], AREA, today=TODAY, consulted_urls=consulted)
    assert not blocked["candidates"]
    digest = hashlib.sha256(json.dumps(partner, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    passed = review_public_opportunities(context(), [partner], AREA, today=TODAY, consulted_urls=consulted,
        source_checks={digest: {"status": "verified_current_page", "source_url": partner["source_url"],
                                "checked_at": "2026-12-27T10:00:00+00:00"}})
    assert passed["candidates"][0]["evidence_status"] == "source_verified_candidate"
    assert passed["candidates"][0]["published_date"] is None
    assert passed["verified_new_leads"] == 0
    assert not passed["sent_outreach"]


def test_axis_failure_never_masquerades_as_evidence_screened(monkeypatch):
    from services.business_events.openai_responses import screen_live_opportunities
    from services.business_events import research_receipt as ledger
    day=dt.datetime.now(dt.timezone.utc).astimezone(__import__("zoneinfo").ZoneInfo("Asia/Jerusalem")).date()
    signal={**SIGNAL,"published_date":day.isoformat(),"observed_date":day.isoformat()}
    axes=[]
    def collect(areas,today,fetch,*,axis,prefer_direct,**kwargs):
        assert prefer_direct;axes.append(axis)
        if axis=="referral_partners":raise ProviderAccessBlocked("fixture_partner_blocked")
        return {"signals":[signal] if axis=="residential_buildings" else [],"consulted_urls":{SIGNAL["source_url"]},"search_calls":0,
                "method":"direct_discovery","provider_trace":None,"discovery_blocked_reason":"public_research_direct_evidence_preferred","direct_source_lineage":{},"source_checks":{}}
    monkeypatch.setattr(ledger,"fair_axis_order",lambda _a,_d,targets,**kw:targets)
    monkeypatch.setattr(ledger,"research_once",collect)
    with patch("services.business_events.openai_responses.research_public_opportunities") as paid:
        r=screen_live_opportunities(context(),AREA,allow_paid_discovery=True);paid.assert_not_called()
    assert set(axes)=={"private_homes","residential_buildings","referral_partners"}
    assert r["revenue_axis_coverage"]["referral_partners"]["status"]=="research_blocked"
    assert r["revenue_axis_coverage"]["residential_buildings"]["candidate_count"]==1
    assert not r["sent_outreach"]


def test_direct_source_verification_uses_exact_page_without_redirects(monkeypatch):
    import sys
    import time
    import socket
    from services.business_events.openai_responses import _verify_public_sources
    signal = {**SIGNAL, "project_name": "פרויקט בדיקה",
              "evidence_text": "פרויקט בדיקה פרויקט מגורים בפתח תקווה בשלב חפירת מרתף"}
    body = ("<html><body>" + signal["evidence_text"] + " 02.12.2026</body></html>").encode()
    session = MagicMock()
    response = session.return_value.__enter__.return_value.get.return_value.__enter__.return_value
    response.status_code = 200
    response.headers = {"Content-Type": "text/html"}
    response.encoding = "utf-8"
    response.iter_content.return_value = [body]
    monkeypatch.setitem(sys.modules, "requests", NS(Session=session, RequestException=RuntimeError))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 443))])
    checks = _verify_public_sources([signal], {signal["source_url"]}, ["example.test"], time.monotonic() + 10)
    assert len(checks) == 1 and next(iter(checks.values()))["status"] == "verified_current_page"
    assert session.return_value.__enter__.return_value.get.call_args.kwargs["allow_redirects"] is False
    assert not _verify_public_sources([{**signal, "evidence_text": "invented"}],
                                     {signal["source_url"]}, ["example.test"], time.monotonic() + 10)


class ResearchFailureReceiptTest(unittest.TestCase):
    def setUp(self):
        self.factory = MagicMock()
        self.create = self.factory.return_value.__enter__.return_value.responses.create
        self.opts = {"ASHBEL_AI_SPECIALISTS_ENABLED": "true", "ASHBEL_SPECIALIST_PROVIDER": "openai",
                     "ASHBEL_OPENAI_SPECIALIST_MODEL": "fixture", "OPENAI_API_KEY": "fixture",
                     "ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS": "example.test"}
        self.good = NS(type="web_search_call", status="completed",
                       action=NS(type="search", query="unsafe contents not to retain",
                                 sources=[NS(url=SIGNAL["source_url"])]))
        self.message = NS(type="message", content=[NS(annotations=[
            NS(type="url_citation", url=SIGNAL["source_url"])])])
        self.response = NS(status="completed", id="fixture_response", model="fixture",
                           usage=NS(input_tokens=30, output_tokens=10, total_tokens=40),
                           output_text=json.dumps({"signals": [SIGNAL]}), output=[])
        self.create.return_value = self.response

    def test_tool_missing_or_excess_keeps_reserve_and_distinct_receipt(self):
        with patch.dict("os.environ", self.opts, clear=False), \
             patch("services.business_events.openai_responses._settle") as settle:
            for items, expected in (([self.message], "missing"),
                                    ([self.good] * 3 + [self.message], "excess")):
                self.response.output = items
                with self.assertRaises(ProviderResponseError) as blocked:
                    research_public_opportunities(AREA, TODAY, client_factory=self.factory)
                self.assertEqual(blocked.exception.reason, "openai_research_tool_missing_or_excess")
                trace = blocked.exception.trace
                tools = trace["research_tool_receipt"]
                self.assertEqual(tools["count_status"], expected)
                count = 0 if expected == "missing" else 3
                self.assertEqual(tools["search_calls"], count)
                self.assertEqual(tools["completed_search_calls"], count)
                self.assertEqual(tools["action_status_counts"].get("search:completed", 0), count)
                self.assertEqual(trace["provider_response_id"], self.response.id)
                self.assertEqual(trace["measured_usage"]["total_tokens"], 40)
                self.assertNotIn("unsafe contents", json.dumps(trace))
                self.assertNotIn(SIGNAL["source_url"], json.dumps(trace))
                settle.assert_not_called()
            self.response.output = [self.good, self.message]
            receipt = research_public_opportunities(AREA, TODAY, client_factory=self.factory)
            self.assertEqual(receipt["provider_trace"]["research_tool_receipt"]["count_status"], "within_limit")
            settle.assert_called_once()

    def test_nested_json_tool_items_are_valid_bounded_receipts(self):
        self.response.output = [
            {"type": "web_search_call", "status": "completed",
             "action": {"type": "search", "sources": [{"url": SIGNAL["source_url"]}]}},
            {"type": "web_search_call", "status": "completed",
             "action": {"type": "open_page", "url": "https://example.test/other"}},
            {"type": "message", "content": [{"annotations": [
                {"type": "url_citation", "url": "https://example.test/third"},
                {"type": "url_citation", "url": "https://outside.test/unallowed"},
            ]}]},
        ]
        with patch.dict("os.environ", self.opts, clear=False):
            receipt = research_public_opportunities(AREA, TODAY, client_factory=self.factory)
        self.assertEqual(receipt["search_calls"], 2)
        self.assertEqual(receipt["consulted_urls"], {SIGNAL["source_url"],
            "https://example.test/other", "https://example.test/third"})
        self.assertEqual(receipt["provider_trace"]["research_tool_receipt"]["action_status_counts"],
                         {"search:completed": 1, "open_page:completed": 1})

    def test_incomplete_response_keeps_action_and_status_counts(self):
        self.response.status = "incomplete"
        self.response.incomplete_details = NS(reason="max_output_tokens")
        self.response.output = [self.good, NS(type="web_search_call", status="failed",
            action=NS(type="open_page", url=SIGNAL["source_url"]))]
        with patch.dict("os.environ", self.opts, clear=False), \
             patch("services.business_events.openai_responses._settle") as settle:
            with self.assertRaises(ProviderResponseError) as blocked:
                research_public_opportunities(AREA, TODAY, client_factory=self.factory)
            self.assertEqual(blocked.exception.reason, "openai_research_response_incomplete")
            tools = blocked.exception.trace["research_tool_receipt"]
            self.assertEqual(tools["response_status"], "incomplete")
            self.assertEqual(tools["incomplete_reason"], "max_output_tokens")
            self.assertEqual(tools["action_status_counts"], {"search:completed": 1, "open_page:failed": 1})
            settle.assert_not_called()

    def test_all_axes_blocked_keeps_axis_coverage_and_error_receipts(self):
        from services.business_events.openai_responses import screen_live_opportunities
        from services.business_events import research_receipt as ledger
        axes=[]
        def blocked(areas,today,fetch,*,axis,prefer_direct,**kwargs):
            self.assertTrue(prefer_direct);axes.append(axis)
            exc=ProviderAccessBlocked("direct_sources_unavailable");exc.direct_attempt_count=12;exc.remaining_url_count=0;raise exc
        with patch.object(ledger,"fair_axis_order",side_effect=lambda _a,_d,targets,**kw:targets),patch.object(ledger,"research_once",side_effect=blocked),patch("services.business_events.openai_responses.research_public_opportunities") as paid:
            result=screen_live_opportunities(context(),AREA,allow_paid_discovery=True)
            self.assertEqual(result["status"],"blocked");self.assertEqual(len(axes),3)
            for axis in axes:
                self.assertEqual(result["revenue_axis_coverage"][axis]["status"],"research_blocked")
                self.assertEqual(result["research"]["axis_failure_receipts"][axis]["direct_attempt_count"],12)
            self.assertEqual(result["candidates"],[]);self.assertEqual(result["verified_new_leads"],0)
            self.assertFalse(result["crm_written"]);self.assertFalse(result["sent_outreach"])
            axes.clear();single=screen_live_opportunities(context(),AREA,axis="referral_partners",allow_paid_discovery=True)
            self.assertEqual(axes,["referral_partners"])
            self.assertEqual(single["revenue_axis_coverage"]["residential_buildings"]["status"],"not_searched_in_this_batch")
            paid.assert_not_called()

    def test_durable_failed_scope_replays_metadata_never_fetches_again(self):
        import sys
        from contextlib import contextmanager
        from services.business_events.research_receipt import research_once
        rows = {}
        @contextmanager
        def get_session():
            yield NS(get=lambda model, ident: rows.get(ident), add=lambda row: rows.update({row.id: row}))
        modules = {"services.storage.db": NS(get_session=get_session),
                   "services.storage.models.task": NS(TaskModel=NS),
                   "sqlalchemy.exc": NS(IntegrityError=type("IntegrityError", (Exception,), {}))}
        trace = {"provider_response_id": "fixture", "research_tool_receipt":
                 {"search_calls": 3, "count_status": "excess"}}
        fetch = MagicMock(side_effect=ProviderResponseError(trace, "openai_research_tool_missing_or_excess"))
        with patch.dict(sys.modules, modules), patch.dict("os.environ", self.opts):
            with self.assertRaises(ProviderResponseError) as error:
                research_once(AREA, TODAY, fetch, axis="referral_partners")
            self.assertEqual(error.exception.trace, trace)
            self.assertEqual(len(rows), 1)
            row = next(iter(rows.values()))
            self.assertEqual(row.status, "failed")
            self.assertEqual(row.output_data["provider_trace"], trace)
            with self.assertRaises(ProviderResponseError) as reused:
                research_once(AREA, TODAY, fetch, axis="referral_partners")
            self.assertEqual(reused.exception.trace, trace)
            self.assertTrue(reused.exception.receipt_reused)
            fetch.assert_called_once()
            # Older uncertain in-flight receipts remain closed, never reset.
            row.status = "running"
            with self.assertRaises(ProviderAccessBlocked) as old:
                research_once(AREA, TODAY, fetch, axis="referral_partners")
            self.assertEqual(str(old.exception), "public_research_already_attempted_current_scope")
            fetch.assert_called_once()

    def test_next_permitted_cycle_reuses_valid_sources_for_both_blocked_axes(self):
        """Old failure receipts remain closed; a new permitted scope can qualify
        a consulted public source once, then reuse it without another search."""
        import sys
        from contextlib import contextmanager
        from services.business_events.research_receipt import research_once, recently_reviewed
        rows = {}
        @contextmanager
        def get_session():
            yield NS(get=lambda model, ident: rows.get(ident), add=lambda row: rows.update({row.id: row}))
        modules = {"services.storage.db": NS(get_session=get_session),
                   "services.storage.models.task": NS(TaskModel=NS),
                   "sqlalchemy.exc": NS(IntegrityError=type("IntegrityError", (Exception,), {}))}
        next_day = TODAY + dt.timedelta(days=1)
        partner = {**SIGNAL, "kind": "referral_partner", "project_name": "פיקוח בדיקה",
                   "project_stage": "פיקוח בנייה", "source_url": "https://example.test/partner",
                   "evidence_text": "פיקוח בדיקה פיקוח בנייה פרטית בפתח תקווה"}
        with patch.dict(sys.modules, modules), patch.dict("os.environ", self.opts), \
             patch("services.business_events.openai_responses._settle"):
            for axis, signal in (("residential_buildings", SIGNAL), ("referral_partners", partner)):
                trace = {"provider_response_id": "old_" + axis, "research_tool_receipt": {"count_status": "excess"}}
                fail = MagicMock(side_effect=ProviderResponseError(trace, "openai_research_tool_missing_or_excess"))
                with self.assertRaises(ProviderResponseError):
                    research_once(AREA, TODAY, fail, axis=axis)
                with self.assertRaises(ProviderResponseError) as replay:
                    research_once(AREA, TODAY, fail, axis=axis)
                self.assertTrue(replay.exception.receipt_reused)
                fail.assert_called_once()
                with self.assertRaises(ProviderAccessBlocked):
                    research_once(AREA, next_day, fail, axis=axis, can_fetch=lambda: False)
                fail.assert_called_once()
                signal = {**signal, "observed_date": next_day.isoformat()}
                self.response.output_text = json.dumps({"signals": [signal]})
                self.response.output = [
                    NS(type="web_search_call", id="fixture_tool_" + axis, status="completed",
                       action=NS(type="search", sources=[NS(url=signal["source_url"])]))]
                self.create.reset_mock()
                fetch = MagicMock(side_effect=lambda: research_public_opportunities(
                    AREA, next_day, client_factory=self.factory, axis=axis,
                    recent=recently_reviewed(AREA, next_day, axis=axis)))
                receipt = research_once(AREA, next_day, fetch, axis=axis, can_fetch=lambda: True)
                self.assertEqual(receipt["consulted_urls"], {signal["source_url"]})
                self.assertEqual(receipt["search_calls"], 1)
                self.assertEqual(self.create.call_args.kwargs["max_tool_calls"], 2)
                reused = research_once(AREA, next_day, fetch, axis=axis, can_fetch=lambda: False)
                self.assertTrue(reused["reused"])
                self.assertEqual(reused["search_calls"], 0)
                self.assertEqual(reused["source_search_calls"], 1)
                fetch.assert_called_once()
                self.create.assert_called_once()
                result = review_public_opportunities(context(), reused["signals"], AREA, today=next_day,
                                                    consulted_urls=reused["consulted_urls"])
                self.assertEqual(len(result["candidates"]), 1, result)
                self.assertEqual(result["candidates"][0]["revenue_axis"], axis)
                self.assertEqual(result["verified_new_leads"], 0)
                self.assertFalse(result["crm_written"])
                self.assertFalse(result["sent_outreach"])
            self.assertEqual(sorted(r.status for r in rows.values()), ["done", "done", "failed", "failed"])

    def test_receipt_privacy_filter_keeps_dates_but_rejects_contact_details(self):
        from services.business_events.research_receipt import _public_signal
        self.assertTrue(_public_signal(SIGNAL))
        self.assertFalse(_public_signal({**SIGNAL, "evidence_text": "בדיקה 050-123-4567"}))
        self.assertFalse(_public_signal({**SIGNAL, "evidence_text": "בדיקה fixture@example.test"}))
