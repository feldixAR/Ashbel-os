"""Project-first scheduler: isolated registry and deny-by-default tests."""
import datetime
import sys
import types
import unittest
from unittest.mock import Mock, patch

from scheduler import revenue_scheduler as rs


def module(name, **attributes):
    result = types.ModuleType(name)
    result.__dict__.update(attributes)
    return result


class FakeScheduler:
    def __init__(self, **kwargs):
        self.jobs = []

    def add_job(self, func, args, **options):
        self.jobs.append(types.SimpleNamespace(id=options["id"], func=func,
                                               args=args, options=options, next_run_time=None))

    def start(self):
        pass

    def get_jobs(self):
        return self.jobs


class TestProjectFirstScheduler(unittest.TestCase):
    def test_registry_only_keeps_the_existing_governed_jobs(self):
        claim = Mock()
        modules = {
            "apscheduler": module("apscheduler"),
            "apscheduler.schedulers": module("apscheduler.schedulers"),
            "apscheduler.schedulers.background": module("apscheduler.schedulers.background", BackgroundScheduler=FakeScheduler),
            "scheduler.job_claim": module("scheduler.job_claim", FOLLOWUP_MINUTES=2, run_scheduled_once=claim, recent_claims=lambda: []),
        }
        with patch.dict(sys.modules, modules), patch.object(rs, "_started", False), patch.object(rs, "_scheduler", None):
            rs.start()
            registry = {job.id: job for job in rs._scheduler.get_jobs()}
            self.assertEqual(set(registry), {"followup", "daily_plan"})
            self.assertTrue(all(job.func is claim and job.args[0] == job.id for job in registry.values()))
            self.assertEqual(registry["followup"].options["minutes"], 2)
            self.assertEqual((registry["daily_plan"].options["hour"], registry["daily_plan"].options["minute"]), (7, 30))
            self.assertEqual(set(rs.status()["paused_jobs"]), {
                "learning_cycle", "telegram_delivery", "daily_learning_report",
                "maintenance", "gmail_scan", "maps_scan", "lead_followup_proposals"})
            first = rs._scheduler
            rs.start()
            self.assertIs(rs._scheduler, first)
            # The existing optional implementations were not deleted.
            self.assertTrue(callable(rs._job_gmail_scan))
            self.assertTrue(callable(rs._job_telegram_delivery))

    def test_followup_denies_legacy_fallback_when_governed_inbox_disabled(self):
        legacy = Mock(side_effect=AssertionError("legacy goal access forbidden"))
        poll = Mock(side_effect=AssertionError("disabled inbox must not poll"))
        modules = {
            "services.business_events.runtime": module("services.business_events.runtime", enabled=lambda: False, poll_source_and_process=poll),
            "services.storage.repositories.goal_repo": module("services.storage.repositories.goal_repo", GoalRepository=legacy),
            "engines.outreach_engine": module("engines.outreach_engine", outreach_engine=Mock()),
        }
        with patch.dict(sys.modules, modules):
            self.assertEqual(rs._job_followup(), {"status": "blocked", "reason": "business_events_disabled"})
        legacy.assert_not_called()
        poll.assert_not_called()

    def test_followup_uses_existing_inbox_when_enabled(self):
        poll = Mock(return_value={"source_health": "read_ok", "results": []})
        with patch.dict(sys.modules, {
            "services.business_events.runtime": module("services.business_events.runtime", enabled=lambda: True, poll_source_and_process=poll),
            "scheduler.job_claim": module("scheduler.job_claim", full_followup_due=lambda: False, recover_daily_plan_if_due=Mock()),
        }):
            self.assertEqual(rs._job_followup(), poll.return_value)
        poll.assert_called_once_with(request_only=True)

    def test_daily_plan_logs_only_bounded_verified_receipt(self):
        review = Mock(return_value={"status": "review_required", "event_id": "event", "trace_id": "trace",
            "background_review_verified": True, "qa_passed": True, "lead_review": {"identified_records": 9},
            "executed_roles": ["sales"], "secret_raw_customer_data": "never-log", "external_execution": False,
            "lifecycle_review": {"rows_scanned": 9, "financial_recognition": False, "samples": []}})
        bus = Mock()
        modules = {
            "services.integrations.business_source": module("services.integrations.business_source", enabled=lambda: True, load_business_context=lambda: {}, context_plan=lambda context: {}),
            "services.business_events.runtime": module("services.business_events.runtime", enabled=lambda: True),
            "events": module("events"),
            "events.event_bus": module("events.event_bus", event_bus=bus),
            "events.event_types": module("events.event_types", SCHEDULER_JOB_RAN="scheduler_job_ran"),
            "services.integrations.governing_spec": module("services.integrations.governing_spec", load_governing_spec=lambda: {"health": "read_ok", "revision": "v1"}),
            "scheduler.management_review": module("scheduler.management_review", run_management_review=review),
        }
        with patch.dict(sys.modules, modules), patch.object(rs, "_record_last_run"), self.assertLogs(rs.log, level="INFO") as captured:
            self.assertEqual(rs._job_daily_plan(), review.return_value)
        joined = "\n".join(captured.output)
        self.assertIn("daily_management_receipt", joined)
        self.assertIn('"lifecycle_review"', joined)
        self.assertIn("event", joined)
        self.assertNotIn("never-log", joined)
        bus.publish.assert_called_once()
        review.return_value["qa_passed"] = False
        with patch.dict(sys.modules, modules), patch.object(rs, "_record_last_run"), self.assertLogs(rs.log, level="INFO") as captured:
            rs._job_daily_plan()
        self.assertNotIn("daily_management_receipt", "\n".join(captured.output))

    def test_daily_plan_denies_legacy_fallback_if_sources_disabled(self):
        legacy = Mock(side_effect=AssertionError("legacy planning forbidden"))
        source = Mock(side_effect=AssertionError("disabled source read forbidden"))
        bus = Mock()
        modules = {
            "services.integrations.business_source": module("services.integrations.business_source", enabled=lambda: False, load_business_context=source, context_plan=Mock()),
            "services.business_events.runtime": module("services.business_events.runtime", enabled=lambda: True),
            "events.event_bus": module("events.event_bus", event_bus=bus),
            "events.event_types": module("events.event_types", SCHEDULER_JOB_RAN="scheduler_job_ran"),
            "engines.outreach_engine": module("engines.outreach_engine", outreach_engine=legacy),
            "engines.revenue_engine": module("engines.revenue_engine", revenue_snapshot=legacy),
        }
        with patch.dict(sys.modules, modules), patch.object(rs, "_record_last_run"), patch.dict("os.environ", {"ASHBEL_DISCOVERY_ENABLED": "true"}):
            self.assertEqual(rs._job_daily_plan(), {"status": "blocked", "reason": "business_source_disabled"})
        bus.publish.assert_not_called()
        source.assert_not_called()
        legacy.assert_not_called()

    def test_daily_plan_denies_disabled_inbox_without_crm_read(self):
        read = Mock(side_effect=AssertionError("disabled inbox must not read CRM"))
        bus = Mock()
        modules = {
            "services.integrations.business_source": module("services.integrations.business_source", enabled=lambda: True, load_business_context=read, context_plan=Mock()),
            "services.business_events.runtime": module("services.business_events.runtime", enabled=lambda: False),
            "events.event_bus": module("events.event_bus", event_bus=bus),
            "events.event_types": module("events.event_types", SCHEDULER_JOB_RAN="scheduler_job_ran"),
        }
        with patch.dict(sys.modules, modules), patch.object(rs, "_record_last_run"):
            self.assertEqual(rs._job_daily_plan(), {"status": "blocked", "reason": "business_events_disabled"})
        read.assert_not_called()
        bus.publish.assert_not_called()

if __name__ == "__main__":
    unittest.main()
