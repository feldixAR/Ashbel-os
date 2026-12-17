"""Focused fixtures; no live credentials, customer writes, schedule or model calls."""
import unittest
from unittest.mock import Mock, patch

from scheduler.management_review import PROJECT_SUBJECT, project_request_id, run_management_review
from tests.test_management_review_gate import source, fake_runtime

RID = "a" * 32
MARKER = f"[ashbel-project-review:{RID}]"

def requested():
    ctx = source()
    ctx["actions"] = [{"subject": PROJECT_SUBJECT, "kind": "internal",
                       "disposition": "actionable", "action": "Existing work\n" + MARKER}]
    return ctx

class TestProjectReviewBridge(unittest.TestCase):
    def test_scoped_deal_review_does_not_classify_partner_as_customer(self):
        from services.integrations.business_source import _task_kind
        self.assertEqual(_task_kind({"נושא / לקוח": "שותף א ושותף ב · שיתוף פעולה",
                                     "קבוצה אחראית": "לקוחות והצעות • תגמול"}), "internal")
        self.assertEqual(_task_kind({"נושא / לקוח": "לקוח פעיל",
                                     "קבוצה אחראית": "לקוחות והצעות"}), "customer")
        self.assertEqual(_task_kind({"נושא / לקוח": "שיתוף פעולה ספק",
                                     "קבוצה אחראית": "רכש"}), "supplier")

    def test_marker_only_on_existing_open_internal_row(self):
        ctx = requested()
        self.assertEqual(project_request_id(ctx), RID)
        for key, value in (("subject", "Other"), ("kind", "customer"), ("disposition", "completed")):
            with self.subTest(key=key):
                changed = requested()
                changed["actions"][0][key] = value
                self.assertIsNone(project_request_id(changed))
        ctx["actions"].append(dict(ctx["actions"][0]))
        self.assertIsNone(project_request_id(ctx))

    def test_ambiguous_or_arbitrary_commands_block(self):
        for action in (MARKER + "\n" + MARKER, MARKER + " send", "[ashbel-project-review:abc]"):
            ctx = requested()
            ctx["actions"][0]["action"] = action
            with self.assertRaises(ValueError):
                project_request_id(ctx)
            runtime = fake_runtime()
            self.assertEqual(run_management_review(ctx, runtime=runtime, project_request=RID)["reason"],
                             "project_request_not_verified")
            runtime.ingest_event.assert_not_called()

    def test_missing_live_policy_or_version_blocks(self):
        for key, value in (("governing_spec", {}), ("source_freshness", "stale")):
            ctx = requested()
            ctx[key] = value
            runtime = fake_runtime()
            self.assertEqual(run_management_review(ctx, runtime=runtime, project_request=RID)["status"], "blocked")
            runtime.ingest_event.assert_not_called()

    def test_request_uses_existing_durable_event_no_daily_slot_collision(self):
        runtime = fake_runtime()
        runtime.get_source_event.return_value = None
        runtime.get_event.return_value["facts"]["project_request_id"] = RID
        outcome = run_management_review(requested(), runtime=runtime, project_request=RID)
        envelope = runtime.ingest_event.call_args.args[0]
        self.assertEqual(envelope["source"], "scheduled_management")
        self.assertEqual(envelope["source_event_id"], f"project-review:{RID}")
        self.assertEqual(envelope["facts"]["project_request_id"], RID)
        runtime.process_event.assert_called_once()
        self.assertEqual(outcome["status"], "review_required")
        self.assertEqual(outcome["writeback_status"], "not_attempted")

    def test_replay_after_source_changes_returns_prior_without_new_work(self):
        runtime = fake_runtime()
        runtime.get_source_event.return_value = {"id": "event-1", "status": "analyzed", "trace_id": "trace-1",
                                               "output": {"source_writeback": {"status": "verified"}}}
        ctx = requested()
        ctx["source_version"] = "changed"
        result = run_management_review(ctx, runtime=runtime, project_request=RID)
        self.assertEqual(result["status"], "already_recorded")
        self.assertEqual(result["trace_id"], "trace-1")
        runtime.ingest_event.assert_not_called()
        runtime.process_event.assert_not_called()

    def test_recovery_uses_same_event_only_when_source_still_matches(self):
        runtime = fake_runtime()
        runtime.get_source_event.return_value = {"id": "event-1", "status": "retry",
            "facts": {"snapshot_sha256": "fingerprint", "source_version": "10",
                      "spec_revision": "v1", "project_request_id": RID}}
        runtime.get_event.return_value["id"] = "event-1"
        result = run_management_review(requested(), runtime=runtime, project_request=RID)
        self.assertEqual(result["status"], "recovery_checked")
        runtime.process_event.assert_called_once()
        runtime.ingest_event.assert_not_called()

    def test_readback_wrong_request_cannot_pass(self):
        runtime = fake_runtime()
        runtime.get_source_event.return_value = None
        runtime.get_event.return_value["facts"]["project_request_id"] = "b" * 32
        result = run_management_review(requested(), runtime=runtime, project_request=RID)
        self.assertEqual(result["reason"], "management_evidence_mismatch")

    def test_cancelled_marker_blocks_compare_and_replace(self):
        from services.integrations.crm_writeback import _append_once, WORK_HEADERS
        rows = [list(WORK_HEADERS), [PROJECT_SUBJECT, "Existing work", "", "", "", "old note", "", ""],
                ["מעקבי לידים"]]
        replace = Mock()
        result = _append_once(lambda: rows, replace, 123, PROJECT_SUBJECT,
                              "'תור עבודה'!A2:H2", "marker", "summary", expected_project_request=RID)
        self.assertEqual(result["reason"], "project_request_changed")
        replace.assert_not_called()


    def test_scoped_project_marker_and_scope_conflict(self):
        from scheduler.management_review import project_request_details
        ctx = requested()
        ctx["actions"][0]["action"] = f"[ashbel-project-review:{RID}:deal-priorities]"
        self.assertEqual(project_request_details(ctx), {"request_id": RID, "review_scope": "deal_priorities"})
        runtime = fake_runtime()
        runtime.get_source_event.return_value = {"id": "event-1", "status": "analyzed",
                                                "facts": {"review_scope": "portfolio"}}
        result = run_management_review(ctx, runtime=runtime, project_request=RID)
        self.assertEqual(result["reason"], "project_request_scope_conflict")
        runtime.process_event.assert_not_called()

    def test_scoped_marker_does_not_authorize_provider_or_write_even_with_legacy_grants(self):
        from services.business_events.ai_specialists import run_for_owner_review
        from services.integrations.crm_writeback import _write_authorized
        e = {"source": "scheduled_management", "event_type": "source.snapshot",
             "source_event_id": f"project-review:{RID}",
             "facts": {"project_request_id": RID, "review_scope": "deal_priorities"}}
        with patch.dict("os.environ", {"ASHBEL_PROJECT_REVIEW_AI_REQUEST_ID": RID,
                                     "ASHBEL_PROJECT_REVIEW_WRITE_REQUEST_ID": RID}, clear=True):
            self.assertEqual(run_for_owner_review(e, {}, [], "trace")["reason"],
                             "project_chat_specialists_only")
            self.assertFalse(_write_authorized(e, True))

    def test_new_channel_does_not_authorize_model_spend(self):
        from services.business_events.ai_specialists import run_for_owner_review
        result = run_for_owner_review({"facts": {"project_request_id": RID}}, {}, [], "trace")
        self.assertEqual(result["reason"], "project_review_model_budget_not_authorized")

    def test_project_write_needs_exact_one_off_permission(self):
        from services.integrations.crm_writeback import _write_authorized, write_review_note
        e = {"source": "scheduled_management", "event_type": "source.snapshot",
             "source_event_id": f"project-review:{RID}", "facts": {"project_request_id": RID}}
        with patch.dict("os.environ", {"ASHBEL_CRM_WRITEBACK_ENABLED": "true",
                                     "ASHBEL_MANAGEMENT_WRITEBACK_ENABLED": "true"}, clear=True):
            self.assertFalse(_write_authorized(e, True))
            self.assertEqual(write_review_note(e, {}, {})["reason"], "project_review_write_not_authorized")
        with patch.dict("os.environ", {"ASHBEL_PROJECT_REVIEW_WRITE_REQUEST_ID": RID}, clear=True):
            self.assertTrue(_write_authorized(e, True))
            self.assertFalse(_write_authorized(e, False))
            self.assertFalse(_write_authorized({**e, "source_event_id": "daily-plan:2026-12-15"}, True))
            self.assertFalse(_write_authorized({**e, "facts": {"project_request_id": "b"*32}}, True))
            self.assertFalse(_write_authorized({**e, "facts": {}}, True))
            self.assertFalse(_write_authorized({"event_type": "customer.updated", "facts": {}}, False))
            self.assertEqual(write_review_note(e, {}, {})["reason"], "no_new_management_reconciliation")
            self.assertEqual(write_review_note(e, {}, {"management_reconciliation": {"work_item": {}}})["reason"],
                             "crm_writer_not_configured")

if __name__ == "__main__":
    unittest.main()
