"""No-network regression tests for the scheduled management evidence gate."""
import unittest
from unittest.mock import Mock
from scheduler.management_review import run_management_review


def source():
    return {"health": "read_ok", "snapshot_sha256": "fingerprint",
            "spreadsheet_id": "synthetic", "lead_count": 20, "work_count": 3,
            "fetched_at": "2026-12-14T22:00:00+00:00",
            "governing_spec": {"health": "read_ok", "revision": "v1"},
            "source_freshness": "verified_same_version", "source_version": "10",
            "source_coverage": {name: {"sha256": "digest", "range_count": 2}
                                for name in ("לידים", "תור עבודה", "לוח בקרה")}}


def fake_runtime():
    runtime = Mock()
    runtime.previous_management_snapshot.return_value = None
    runtime.ingest_event.return_value = {"id": "event-1", "duplicate": False}
    runtime.get_event.return_value = {
        "status": "analyzed", "trace_id": "trace-1", "facts": {
            "spec_revision": "v1", "source_version": "10",
            "tab_digests": {name: "digest" for name in ("לידים", "תור עבודה", "לוח בקרה")}},
        "output": {"source_fingerprint": "fingerprint",
                   "independent_auditor": {"passed": True},
                   "source_writeback": {"status": "not_attempted"}},
    }
    return runtime


class TestManagementReviewGate(unittest.TestCase):
    def test_unavailable_policy_blocks_before_any_event(self):
        runtime = fake_runtime()
        ctx = source()
        ctx["governing_spec"] = {"health": "unavailable"}
        self.assertEqual(run_management_review(ctx, runtime=runtime)["status"], "blocked")
        runtime.ingest_event.assert_not_called()

    def test_unavailable_source_blocks_before_any_event(self):
        runtime = fake_runtime()
        ctx = source()
        ctx["health"] = "unavailable"
        self.assertEqual(run_management_review(ctx, runtime=runtime)["status"], "blocked")
        runtime.ingest_event.assert_not_called()

    def test_partial_source_blocks_before_event(self):
        runtime = fake_runtime()
        ctx = source()
        del ctx["source_coverage"]["לוח בקרה"]
        self.assertEqual(run_management_review(ctx, runtime=runtime)["reason"],
                         "full_source_version_unverified")
        runtime.ingest_event.assert_not_called()

    def test_comparison_uses_previous_persisted_source(self):
        runtime = fake_runtime()
        runtime.previous_management_snapshot.return_value = {
            "event_id": "prior", "tab_digests": {"לידים": "old",
                "תור עבודה": "digest", "לוח בקרה": "digest"}}
        result = run_management_review(source(), runtime=runtime)
        self.assertEqual(result["source_comparison"]["changed_tabs"], ["לידים"])
        self.assertEqual(result["source_comparison"]["external_activity"], "not_inferred")

    def test_analysis_is_not_completion(self):
        runtime = fake_runtime()
        result = run_management_review(source(), runtime=runtime)
        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["writeback_status"], "not_attempted")
        event = runtime.ingest_event.call_args.args[0]
        self.assertEqual(event["source_event_id"], "daily-plan:2026-12-15")
        self.assertEqual(event["source"], "scheduled_management")
        self.assertEqual(event["source_ref"], "synthetic")
        runtime.process_event.assert_called_once()
        runtime.get_event.assert_called_once_with("event-1")

    def test_daily_plan_exposes_bounded_independent_review_receipt(self):
        runtime = fake_runtime()
        record = runtime.get_event.return_value
        counts = {key: 1 for key in ("identified_records", "active_unclosed_records",
            "missing_next_action", "missing_followup_date", "dated_due_today", "dated_overdue")}
        record["facts"].update(snapshot_sha256="fingerprint", lead_review=counts)
        record["output"].update(departments={"sales": {}, "finance": {}}, external_execution=False,
            ceo_decision={"code": "prioritize", "priority_items": [{"evidence": {"range": "'תור עבודה'!A5:H5"},
                "kind": "customer", "disposition": "actionable", "customer_name": "private"}]})
        result = run_management_review(source(), runtime=runtime)
        self.assertTrue(result["background_review_verified"])
        self.assertTrue(result["qa_passed"])
        self.assertEqual(result["executed_roles"], ["finance", "sales"])
        self.assertEqual(result["lead_review"], counts)
        self.assertNotIn("customer_name", str(result))
        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["writeback_status"], "not_attempted")
        record["output"]["external_execution"] = True
        unsafe = run_management_review(source(), runtime=runtime)
        self.assertNotIn("background_review_verified", unsafe)

    def test_verified_internal_write_does_not_claim_business_acceptance(self):
        runtime = fake_runtime()
        runtime.get_event.return_value["output"]["source_writeback"] = {
            "status": "verified", "cell": "'תור עבודה'!F13"}
        from services.integrations.crm_writeback import MANAGEMENT_SUBJECT
        ctx = source()
        ctx["lead_review"] = {"identified_records": 20}
        runtime.get_event.return_value["output"]["ceo_decision"] = {
            "management_reconciliation": {
                "lead_review": ctx["lead_review"],
                "work_item": {"subject": MANAGEMENT_SUBJECT,
                              "evidence": {"range": "'תור עבודה'!A13:H13"}}}}
        result = run_management_review(ctx, runtime=runtime)
        self.assertEqual(result["status"], "internal_verified")
        self.assertFalse(result["business_acceptance"])

    def test_same_day_uses_same_id_next_day_different_id(self):
        runtime = fake_runtime()
        ctx = source()
        run_management_review(ctx, runtime=runtime)
        ctx["fetched_at"] = "2026-12-15T07:30:00+02:00"
        run_management_review(ctx, runtime=runtime)
        ctx["fetched_at"] = "2026-12-16T07:30:00+02:00"
        run_management_review(ctx, runtime=runtime)
        keys = [c.args[0]["source_event_id"] for c in runtime.ingest_event.call_args_list]
        self.assertEqual(keys, ["daily-plan:2026-12-15", "daily-plan:2026-12-15",
                                "daily-plan:2026-12-16"])

    def test_changed_snapshot_same_day_does_not_reprocess(self):
        runtime = fake_runtime()
        runtime.ingest_event.side_effect = ValueError("source_event_conflict")
        result = run_management_review(source(), runtime=runtime)
        self.assertEqual(result["reason"], "daily_event_conflict")
        runtime.process_event.assert_not_called()

    def test_readback_missing_or_unverified_cannot_pass(self):
        for stored in (None, {"status": "retry"}, {"status": "analyzed", "trace_id": "id"}):
            with self.subTest(stored=stored):
                runtime = fake_runtime()
                runtime.get_event.return_value = stored
                self.assertEqual(run_management_review(source(), runtime=runtime)["status"], "blocked")

    def test_readback_wrong_revision_or_failed_audit_blocks(self):
        for field, value in (("facts", {"spec_revision": "v0"}), ("output", {
                "source_fingerprint": "fingerprint", "independent_auditor": {"passed": False}})):
            with self.subTest(field=field):
                runtime = fake_runtime()
                runtime.get_event.return_value[field] = value
                self.assertEqual(run_management_review(source(), runtime=runtime)["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
