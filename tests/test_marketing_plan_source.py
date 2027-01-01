"""C5: existing work-plan status must drive the read-only strategy view."""
import unittest
from copy import deepcopy
from services.business_events.owner_decisions import overview


def fixture():
    plan = {"subject": "תקשורת שיווקית ואימייל עסקי", "action": "לאמת נכסים קיימים",
            "status": "שלב 1 פתוח, 2–3 חלקיים, 4–5 חסומים",
            "due": "24.12.2026 — יעד פנימי", "owner": "שיווק / מנכ״ל",
            "disposition": "actionable", "kind": "internal",
            "evidence": {"range": "'תור עבודה'!A12:H12", "snapshot_sha256": "fixture"}}
    metrics = {key: {"label": key, "value": "לא ידוע", "ref": "לוח בקרה!A1:C1"}
               for key in ("actual_profit", "monthly_profit_target", "contracts", "collected",
                           "cashflow", "revenue", "expected_collection", "target_gap")}
    metrics["monthly_profit_target"]["value"] = "100,000"
    return {"health": "read_ok", "source_freshness": "verified_same_version",
            "snapshot_sha256": "fixture", "dashboard_metrics": {"status": "source_recorded_only",
            "metrics": metrics}, "lead_review": {k: 1 for k in ("active_unclosed_records",
            "dated_due_today", "dated_overdue", "missing_next_action", "missing_followup_date")},
            "marketing_paused": True, "capacity_state": "unknown", "decisions": [], "actions": [plan]}, {
            "health": "read_ok", "revision": "fixture-v1", "text": "10ג. עומק מקצועי ותצוגת מחלקות"}


class MarketingPlanTests(unittest.TestCase):
    def test_existing_plan_and_hold_no_duplicate_draft(self):
        c, s = fixture()
        result = overview(c, s)
        self.assertIn("שלב 1 פתוח", result["marketing"])
        self.assertIn("לאמת נכסים קיימים", result["marketing"])
        self.assertIn("אין להפעיל קמפיין", result["experiment"])
        self.assertIn("אין טיוטה חדשה", result["draft"])
        self.assertFalse(result["marketing_plan"]["outreach_authorized"])
        self.assertEqual(result["metrics"]["target_gap"]["value"], "לא ידוע")
        self.assertEqual(result["metrics"]["monthly_profit_target"]["value"], "100,000")

    def test_source_change_is_reflected_and_no_old_plan_reused(self):
        c, s = fixture()
        c["actions"][0]["action"] = "להשלים מפת שותפים"
        c["actions"][0]["status"] = "שלב 1 הושלם; שלב 2 פתוח"
        result = overview(c, s)
        self.assertIn("להשלים מפת שותפים", result["marketing"])
        self.assertNotIn("לאמת נכסים קיימים", result["marketing"])

    def test_missing_duplicate_or_stale_plan_fails_closed(self):
        c, s = fixture()
        for actions in ([], c["actions"] * 2, deepcopy(c["actions"])):
            if len(actions) == 1:
                actions[0]["evidence"]["snapshot_sha256"] = "old"
            c["actions"] = actions
            result = overview(c, s)
            self.assertEqual(result["marketing_plan"]["status"], "unverified")
            self.assertIn("לא להקים תוכנית חלופית", result["experiment"])

    def test_unpaused_does_not_authorize_outreach_or_spend(self):
        c, s = fixture()
        c.update(marketing_paused=False, capacity_state="confirmed", lead_acquisition_allowed=True)
        plan = overview(c, s)["marketing_plan"]
        self.assertFalse(plan["outreach_authorized"])
        self.assertFalse(plan["spend_authorized"])


if __name__ == "__main__":
    unittest.main()


def test_owner_marketing_chat_returns_same_source_record_without_dispatch():
    from unittest.mock import patch
    from flask import Flask
    from api.routes import owner_chat
    context, spec = fixture()
    context["governing_spec"] = spec
    with Flask(__name__).app_context(), \
            patch.object(owner_chat, "_model_answer", return_value=None), \
            patch.object(owner_chat, "_execute_plan") as execute:
        response, status = owner_chat._respond_context("מה מצב השיווק?", {}, "fixture",
                                                        context, "ashbelos:owner-console")
        assert status == 200
        data = response.get_json()["data"]
        assert data["intent"] == "owner_source_marketing_only"
        assert data["marketing_plan"]["ref"] == "'תור עבודה'!A12:H12"
        assert "שלב 1 פתוח" in data["message"]
        assert data["source_revision"] == "fixture-v1"
        execute.assert_not_called()
