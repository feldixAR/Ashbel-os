"""Isolated source-backed management goal checks (no live writes or paid calls)."""
import unittest
from copy import deepcopy

from services.business_events.owner_decisions import goal_progress
from services.integrations.business_source import _dashboard_metrics


def fixture():
    # Redacted canonical dashboard shape and recorded values, not accounting evidence.
    rows = [
        ["בקרה"], ["נכון ל־02.12.2026"], ["מדד", "ערך", "משמעות / בסיס אימות"],
        ["רשומות ייחודיות ב־CRM", "859", "מזהי מקור"],
        ["הצעות שנמסרו — היסטורית", "4", "מסירה לפי דיווח"],
        ["שווי הצעות שנמסרו עם סכום מתועד", "355,168", "לא הכנסה"],
        ["עסקאות חתומות ושוויין", "לא אומת", "חסר חוזה"],
        ["הכנסות העסק", "לא ידוע", "אין אסמכתה"],
        ["רווח גולמי צפוי", "חסר נתונים", "חסר מחיר"],
        ["רווח תפעולי בפועל", "לא ידוע", "אין אסמכתה"],
        ["גבייה שהתקבלה", "לא ידוע", "אין קבלה"],
        ["גבייה צפויה", "לא ידוע", "אין תנאי תשלום"],
        ["תזרים וחשיפה", "חסר נתונים", "אין תחזית"],
        ["זמן בעלים בפועל לשבוע", "לא נמדד", "לא דיווח עבודה"],
        ["יעד רווח חודשי", "100,000", "יעד ניהולי"],
        ["פער מספרי מהיעד", "לא ניתן לחישוב", "רווח חסר"],
    ]
    context = {"health": "read_ok", "snapshot_sha256": "isolated-sha",
               "source_freshness": "verified_same_version", "source_version": "test-only",
               "as_of_date_il": "2026-12-27", "capacity_state": "unknown",
               "marketing_paused": True,
               "dashboard_metrics": _dashboard_metrics(rows, "isolated-sha")}
    spec = {"health": "read_ok", "revision": "v1.14-test", "text":
            "שגרת עבודה להשגת היעד העסקי 31.12.2026 15.2.2027 10.5.2027 100,000"}
    priority = {"owner": "מכירות", "action": "בדיקת מעקב פנימית", "due": "מועד מקור",
                "status": "פתוח", "disposition": "actionable",
                "evidence": {"range": "'תור עבודה'!A3:H3", "snapshot_sha256": "isolated-sha"}}
    return context, spec, priority


class TestGoalProgress(unittest.TestCase):
    def test_realistic_recorded_values_are_not_finance(self):
        c, s, p = fixture()
        out = goal_progress(c, s, [p])
        self.assertEqual(out["status"], "baseline_evidence_required")
        w = out["weekly_review"]
        self.assertEqual(w["week_start"], "2026-12-27")
        self.assertEqual(w["week_end"], "2026-12-31")
        self.assertEqual(w["metrics"]["records"]["recorded_value"], "859")
        self.assertEqual(w["metrics"]["historical_proposals_value"]["recorded_value"], "355,168")
        self.assertEqual(w["metrics"]["historical_proposals_value"]["state"], "source_recorded_only")
        self.assertEqual(w["metrics"]["owner_time"]["state"], "missing")
        self.assertIsNone(out["monthly_profit_actual_ils"])
        self.assertIsNone(out["profit_gap_ils"])
        self.assertIsNone(w["conversion_rate"])
        self.assertIsNone(w["activity_quota"])
        self.assertFalse(out["external_execution"])
        self.assertFalse(out["source_write"])

    def test_priority_is_bounded_deduplicated_and_internal(self):
        c, s, p = fixture()
        blocked = {**p, "blocked_reasons": ["capacity"]}
        stale = deepcopy(p)
        stale["evidence"]["snapshot_sha256"] = "stale"
        out = goal_progress(c, s, [p, p, blocked, stale])
        self.assertEqual(len(out["daily_priorities"]), 1)
        item = out["daily_priorities"][0]
        self.assertEqual(item["owner"], "מכירות")
        self.assertEqual(item["internal_due"], "2026-12-27")
        self.assertEqual(item["recorded_due"], "מועד מקור")
        self.assertEqual(item["execution"], "not_verified")
        self.assertFalse(item["outreach_authorized"])
        self.assertEqual(out, goal_progress(c, s, [p, p, blocked, stale]))

    def test_missing_policy_or_source_blocks(self):
        c, s, p = fixture()
        self.assertEqual(goal_progress(c, {**s, "text": ""}, [p])["status"], "blocked")
        self.assertEqual(goal_progress({**c, "source_version": None}, s, [p])["status"], "blocked")
        c["dashboard_metrics"]["snapshot_sha256"] = "stale"
        self.assertEqual(goal_progress(c, s, [p])["status"], "blocked")

    def test_number_in_dashboard_is_still_not_verified_actual(self):
        c, s, p = fixture()
        c["dashboard_metrics"]["metrics"]["actual_profit"]["value"] = "50000"
        out = goal_progress(c, s, [p])
        self.assertEqual(out["weekly_review"]["metrics"]["actual_profit"]["recorded_value"], "50000")
        self.assertIsNone(out["weekly_review"]["metrics"]["actual_profit"]["verified_actual"])
        self.assertIsNone(out["profit_gap_ils"])
