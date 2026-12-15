"""Complete, bounded, version-checked source read tests, no live credentials."""
import unittest
from services.integrations.sheet_snapshot import (
    read_plan, assemble_snapshot, assemble_content_verified_snapshot)
from services.integrations.business_source import interpret_snapshot, context_plan, LEAD_HEADERS, WORK_HEADERS


def metadata():
    return {"sheets": [{"properties": {"title": name, "sheetId": ix,
                      "gridProperties": {"rowCount": rows, "columnCount": cols}}}
                       for ix, (name, rows, cols) in enumerate((
                           ("לידים", 1201, 44), ("תור עבודה", 250, 8),
                           ("לוח בקרה", 300, 26)))]}


def fixture():
    _, ranges = read_plan(metadata())
    replies = [{"range": r["range"], "values": []} for r in ranges]
    replies[0]["values"] = [list(LEAD_HEADERS) + [f"field{i}" for i in range(39)],
                           ["ראשון", "id1", "חדש", "בדיקה", ""]]
    # Exact row position beyond the old 1000-row ceiling; row 1201 in grid.
    final_lead = next(i for i, r in enumerate(ranges) if r["tab"] == "לידים" and r["start"] == 1201)
    replies[final_lead]["values"] = [["אחרון", "id2", "חדש", "בדיקה", ""]]
    work = next(i for i, r in enumerate(ranges) if r["tab"] == "תור עבודה")
    replies[work]["values"] = [list(WORK_HEADERS), ["משימה", "בדיקה", "", "פתוח", "בעלים", "קיים", "", ""],
                               ["מעקבי לידים"]]
    dash = next(i for i, r in enumerate(ranges) if r["tab"] == "לוח בקרה")
    replies[dash]["values"] = [[] for _ in range(100)]
    replies[dash]["values"][99] = ["ערך לוח בקרה"]
    return replies


VERSION = {"version": "12", "modifiedTime": "2026-12-15T05:00:00Z"}


class TestFullSource(unittest.TestCase):
    def test_grid_coverage_includes_extra_columns_and_leads_beyond_1000(self):
        result = assemble_snapshot(metadata(), fixture(), VERSION, VERSION)
        context = interpret_snapshot(result, "synthetic", "2026-12-15T07:00:00+00:00")
        self.assertEqual(context["lead_count"], 2)
        self.assertEqual(context["source_version"], "12")
        self.assertEqual(context["source_freshness"], "verified_same_version")
        self.assertEqual(context["source_coverage"]["לידים"]["populated_last_row"], 1201)
        self.assertEqual(context["source_coverage"]["לוח בקרה"]["populated_last_row"], 100)
        self.assertTrue(any("AR1201" in r for r in context["source_ranges"]))

    def test_missing_chunk_and_version_change_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "incomplete_source_ranges"):
            assemble_snapshot(metadata(), fixture()[:-1], VERSION, VERSION)
        with self.assertRaisesRegex(ValueError, "source_version_unverified"):
            assemble_snapshot(metadata(), fixture(), VERSION, {**VERSION, "version": "13"})

    def test_unexpected_range_fails(self):
        values = fixture()
        values[0]["range"] = "wrong!A1:B2"
        with self.assertRaisesRegex(ValueError, "source_range_mismatch"):
            assemble_snapshot(metadata(), values, VERSION, VERSION)

    def test_dashboard_change_changes_snapshot(self):
        original = assemble_snapshot(metadata(), fixture(), VERSION, VERSION)
        _, plan = read_plan(metadata())
        values = fixture()
        dash = next(i for i, r in enumerate(plan) if r["tab"] == "לוח בקרה")
        values[dash]["values"][99] = ["changed"]
        changed = assemble_snapshot(metadata(), values, VERSION, VERSION)
        self.assertNotEqual(original["snapshot_sha256"], changed["snapshot_sha256"])
        self.assertEqual(original["verified_coverage"]["לידים"]["sha256"],
                         changed["verified_coverage"]["לידים"]["sha256"])

    def test_legacy_incomplete_followup_is_not_a_ranked_work_record(self):
        context = {"health": "read_ok", "actions": [], "decisions": [],
                   "capacity_state": "confirmed", "lead_followups": [
                       {"subject": "legacy", "disposition": "actionable",
                        "due_date": "2026-12-15", "phone": "synthetic"}]}
        self.assertEqual(context_plan(context)["priority_items"], [])

    def test_fallback_is_full_content_verified_and_does_not_invent_modified_time(self):
        data = fixture()
        result = assemble_content_verified_snapshot(metadata(), data, metadata(), fixture())
        self.assertEqual(result["source_version_kind"], "verified_content_hash")
        self.assertTrue(result["source_version"].startswith("sha256:"))
        self.assertIsNone(result["source_updated_at"])
        context = interpret_snapshot(result, "synthetic", "2026-12-15T07:00:00+00:00")
        self.assertEqual(context["lead_count"], 2)
        changed = fixture()
        changed[0]["values"][1][0] = "changed"
        with self.assertRaisesRegex(ValueError, "source_content_changed"):
            assemble_content_verified_snapshot(metadata(), data, metadata(), changed)


    def test_dashboard_metrics_are_from_same_verified_snapshot_not_local_estimates(self):
        _, ranges = read_plan(metadata())
        values = fixture()
        dash = next(i for i, r in enumerate(ranges) if r["tab"] == "לוח בקרה")
        from services.integrations.business_source import _DASHBOARD_METRICS
        rows = [[], [], ["מדד", "ערך", "משמעות / בסיס אימות"]]
        for label, key in _DASHBOARD_METRICS.items():
            value = "123,456" if key == "historical_proposals_value" else "לא ידוע"
            rows.append([label, value, "נתון רשום בלבד"])
        values[dash]["values"][:len(rows)] = rows
        payload = assemble_snapshot(metadata(), values, VERSION, VERSION)
        context = interpret_snapshot(payload, "synthetic", "2026-12-15T07:00:00+00:00")
        report = context["dashboard_metrics"]
        self.assertEqual(report["status"], "source_recorded_only")
        self.assertEqual(report["snapshot_sha256"], context["snapshot_sha256"])
        self.assertEqual(report["metrics"]["historical_proposals_value"]["value"], "123,456")
        self.assertEqual(report["metrics"]["actual_profit"]["value"], "לא ידוע")
        self.assertIsNone(context["financial_truth"]["collected_commission_ils"])
        self.assertEqual(context["lead_review"]["identified_records"], 2)
        payload["dashboard_metrics_rows"].append(rows[3])
        self.assertEqual(interpret_snapshot(payload, "synthetic", "2026-12-15T07:00:00+00:00")
                         ["dashboard_metrics"]["status"], "not_verified")

    def test_grid_budget_blocks_unbounded_reads(self):
        meta = metadata()
        meta["sheets"][0]["properties"]["gridProperties"]["rowCount"] = 100000
        with self.assertRaisesRegex(ValueError, "invalid_source_grid"):
            read_plan(meta)


if __name__ == "__main__":
    unittest.main()
