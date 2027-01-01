"""Website source quality: no claims from missing or SPA-shell markup."""
import unittest
from skills.website_growth import (
    site_audit, seo_intelligence, lead_capture_review, content_gap_detection,
    priority_planner, landing_page_suggestions,
)


class WebsiteEvidenceTests(unittest.TestCase):
    def test_url_only_never_means_missing_features_or_zero_score(self):
        a = site_audit("https://example.test")
        self.assertEqual(a.evidence_status, "missing_html")
        self.assertIsNone(a.raw_score)
        self.assertIsNone(lead_capture_review(a).score)
        self.assertEqual(content_gap_detection(a), [])
        self.assertEqual(seo_intelligence(a).missing_city_pages, [])
        self.assertIsNone(seo_intelligence(a).local_seo_score)
        self.assertEqual(priority_planner(a, [])[0].type, "evidence")
        self.assertIn("נדרש HTML", landing_page_suggestions(a)[0])

    def test_spa_head_metadata_is_not_rendered_site(self):
        html = ('<!doctype html><html><head><title>אשבל</title>'
                '<meta name="description" content="חלונות וויטרינות">'
                '<link rel="canonical" href="https://example.test/">'
                '</head><body><div id="root"></div><script type="module" src="/src/main.jsx">'
                '</script></body></html>')
        a = site_audit("https://example.test/", html)
        self.assertEqual(a.evidence_status, "static_app_shell_only")
        self.assertEqual(a.title, "אשבל")
        self.assertEqual(a.description, "חלונות וויטרינות")
        self.assertEqual(a.canonical_url, "https://example.test/")
        self.assertEqual(len(a.html_sha256), 64)
        self.assertIsNone(a.raw_score)
        self.assertIsNone(lead_capture_review(a).score)
        self.assertFalse(a.missing_h1)
        self.assertEqual(content_gap_detection(a), [])

    def test_supplied_page_has_structural_metrics_not_index_or_city_coverage(self):
        a = site_audit("https://example.test/", '<html><title>אשבל</title><h1>בית</h1><form></form></html>')
        self.assertEqual(a.evidence_status, "page_markup_only")
        self.assertGreater(a.raw_score, 0)
        self.assertTrue(a.has_contact_form)
        s = seo_intelligence(a, ["אריאל"])
        self.assertEqual(s.missing_city_pages, [])
        self.assertIsNone(s.local_seo_score)

    def test_oversized_markup_fails_closed(self):
        a = site_audit("https://example.test", "x" * 2_000_001)
        self.assertIsNone(a.raw_score)
        self.assertEqual(a.evidence_status, "missing_html")


def test_engine_distinguishes_no_html_from_page_markup():
    from engines.lead_acquisition_engine import run_website_analysis
    blocked = run_website_analysis("https://example.test")
    assert blocked.audit_score is None and blocked.lead_capture_score is None
    assert blocked.evidence["status"] == "missing_html"
    assert not blocked.evidence["indexing_verified"]
    given = run_website_analysis("https://example.test", "<html><title>Example</title><h1>Hi</h1></html>")
    assert given.audit_score is not None
    assert not given.evidence["live_fetch_verified"]
    assert not given.evidence["sitewide_coverage_verified"]
    assert not given.evidence["lead_delivery_verified"]


def test_seo_agent_keeps_actual_evidence_instead_of_swallowing_error():
    from types import SimpleNamespace
    from agents.departments.executive.seo_agent import SEOAgent
    agent = SEOAgent()
    blocked = agent.execute(SimpleNamespace(action="analyze_website", input_data={"params": {"url": "https://example.test"}}))
    assert not blocked.success
    assert blocked.output["analysis"]["status"] == "missing_html"
    valid = agent.execute(SimpleNamespace(action="analyze_website", input_data={"params": {
        "url": "https://example.test", "html": "<html><title>Example</title><h1>Hi</h1></html>"}}))
    assert valid.success
    assert valid.output["analysis"]["title"] == "Example"
    assert valid.output["audit_score"] > 0
    assert not valid.output["analysis"]["indexing_verified"]
