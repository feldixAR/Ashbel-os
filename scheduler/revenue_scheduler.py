"""One project-first backend scheduler, with durable occurrence claims.

Only the existing followup inbox poll and morning management preparation run
automatically. The ChatGPT project task is the single owner-facing meeting.
Legacy optional routines remain available through their existing authorized
paths, not as additional automatic jobs or as fallbacks on missing sources.
"""

import logging
import os
import threading
import datetime

log = logging.getLogger(__name__)

_scheduler = None
_started   = False
_lock      = threading.Lock()

_JOB_IDS = ("followup", "daily_plan")
# Freeze legacy automatic work without deleting implementations, data or
# historical claims. The canonical CRM and project conversation govern work.
_PAUSED_JOB_IDS = (
    "learning_cycle", "telegram_delivery", "daily_learning_report",
    "maintenance", "gmail_scan", "maps_scan", "lead_followup_proposals",
)


def _record_last_run(job_id: str) -> None:
    """Store last-run timestamp in MemoryStore for runtime visibility."""
    try:
        from memory.memory_store import MemoryStore
        MemoryStore.write(
            "scheduler", f"last_run_{job_id}",
            datetime.datetime.now(datetime.timezone.utc).isoformat(),
            updated_by="scheduler",
        )
    except Exception:
        pass


# ── Job implementations ───────────────────────────────────────────────────────

def _job_followup():
    """Use the existing governed inbox; never fall back to legacy outreach."""
    try:
        from services.business_events.runtime import enabled, poll_source_and_process
        if not enabled():
            return {"status": "blocked", "reason": "business_events_disabled"}
        from scheduler.job_claim import full_followup_due, recover_daily_plan_if_due
        # Same daily occurrence, single durable winner. Do not wait until
        # tomorrow after a proven pre-event policy block or missed cron.
        recover_daily_plan_if_due(_job_daily_plan, _daily_recovery_ready)
        return poll_source_and_process(request_only=not full_followup_due())
    except Exception as exc:
        log.warning("[Scheduler] followup blocked: %s", type(exc).__name__)
        return {"status": "failed", "reason": "followup_failed"}
    finally:
        _record_last_run("followup")


def _daily_recovery_ready():
    from services.integrations.business_source import enabled as source_enabled
    from services.business_events.runtime import enabled as events_enabled
    from services.integrations.governing_spec import load_governing_spec
    if not (source_enabled() and events_enabled()):
        return False
    spec = load_governing_spec()
    return spec.get('health') == 'read_ok' and bool(spec.get('revision'))


def _job_daily_plan():
    """Prepare the existing morning management event, not another meeting."""
    try:
        from services.integrations.business_source import enabled, load_business_context, context_plan
        from services.business_events.runtime import enabled as business_events_enabled
        if not enabled():
            return {"status": "blocked", "reason": "business_source_disabled"}
        if not business_events_enabled():
            return {"status": "blocked", "reason": "business_events_disabled"}
        from events.event_bus import event_bus
        import events.event_types as ET
        from services.integrations.governing_spec import load_governing_spec
        from scheduler.management_review import run_management_review
        # Policy precedes reading and interpreting CRM, not a stale prompt.
        spec = load_governing_spec()
        if spec.get("health") != "read_ok" or not spec.get("revision"):
            return {"status": "blocked", "reason": "governing_spec_unavailable", "preexecution_blocked": True}
        source_context = {**load_business_context(), "governing_spec": spec}
        result = run_management_review(source_context)
        if result.get("status") == "blocked":
            return result
        plan = context_plan(source_context)
        # Keep the existing governed management event; no full CRM/policy in
        # the bus payload and no fallback to legacy discovery or outreach.
        plan = {**plan, "business_context": {
            key: source_context.get(key) for key in
            ("health", "snapshot_sha256", "lead_count", "work_count", "source_freshness")
        }}
        event_bus.publish(ET.SCHEDULER_JOB_RAN, payload={
            "job": "daily_plan", "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "plan": plan, "management_outcome": result,
        })
        log.info("[Scheduler] management outcome=%s", result["status"])
        if result.get("background_review_verified") is True and result.get("qa_passed") is True:
            # Expose only the existing bounded receipt to the project meeting.
            # No customer data, raw CRM, prompts, credentials or new scheduler.
            import json
            allowed = ("event_id", "trace_id", "slot", "source_version", "spec_revision",
                       "lead_review", "executed_roles", "decision_code", "decision_refs",
                       "background_review_verified", "qa_passed", "review_scope",
                       "external_execution", "model_specialists_status", "writeback_status",
                       "status", "reason", "lifecycle_review")
            safe = {key: result[key] for key in allowed if key in result}
            log.info("daily_management_receipt %s", json.dumps(safe, ensure_ascii=True, sort_keys=True))
        return result
    except Exception as exc:
        log.error("[Scheduler] daily_plan_job failed: %s", type(exc).__name__)
        return {"status": "failed", "reason": "daily_plan_failed"}
    finally:
        _record_last_run("daily_plan")


def _job_daily_learning_report():
    """
    20:00 IL — Send daily learning KPI digest via Telegram.
    Calls services/notifications/telegram_service.send_daily_learning_report().
    Fails silently (missing env vars / API errors are logged, not raised).
    """
    try:
        from services.notifications.telegram_service import send_daily_learning_report
        result = send_daily_learning_report()
        if result["success"]:
            log.info(
                f"[Scheduler] daily_learning_report_job: sent "
                f"message_id={result['message_id']}"
            )
        else:
            log.warning(
                f"[Scheduler] daily_learning_report_job: not sent — "
                f"{result.get('error', 'unknown')}"
            )
    except Exception as e:
        log.error(f"[Scheduler] daily_learning_report_job crashed: {e}", exc_info=True)


def _job_learning_cycle():
    """Run the nightly learning & improvement cycle."""
    try:
        from engines.learning_engine import learning_engine
        from events.event_bus import event_bus
        import events.event_types as ET

        result = learning_engine.run_learning_cycle()
        summary = getattr(result, "cycle_summary", "learning cycle complete")
        event_bus.publish(
            ET.SCHEDULER_JOB_RAN,
            payload={"job": "learning_cycle", "summary": summary,
                     "ts": datetime.datetime.now(datetime.timezone.utc).isoformat()},
        )
        log.info(f"[Scheduler] learning_job: {summary}")
        _record_last_run("learning_cycle")
    except Exception as e:
        log.error(f"[Scheduler] learning_job crashed: {e}", exc_info=True)
        _record_last_run("learning_cycle")


def _job_telegram_delivery(force: bool = False) -> dict:
    """Owner-only daily lead brief; no outgoing sends without explicit opt-in."""
    import pytz

    from services.telegram_service import telegram_service

    # Do not calculate a lead plan or mark delivery in the database while
    # outgoing messaging is disabled. This must not trigger contact with leads.
    if telegram_service._outbound_blocked():
        log.info("[Scheduler] telegram_delivery_job: skipped — outbound disabled")
        return {"status": "skipped", "reason": "outbound_disabled"}

    pid = os.getpid()
    il_tz = pytz.timezone("Asia/Jerusalem")
    today_date = datetime.datetime.now(il_tz).date()
    today = today_date.isoformat()

    log.info("[Scheduler] telegram_delivery_job: job_started pid=%s date=%s", pid, today)
    try:
        from engines.outreach_engine import daily_outreach_summary
        summary = daily_outreach_summary()
        log.info("[Scheduler] telegram_delivery_job: plan_generated pid=%s leads=%s",
                 pid, len(summary.top_priorities))

        if not summary.top_priorities:
            return {"status": "skipped", "reason": "no_leads", "date": today}

        lead = summary.top_priorities[0]

        # Reuse the existing UNIQUE(lead_id, delivery_date) claim table.
        # A failed send becomes retryable rather than recorded as sent.
        if not force:
            from services.notifications.telegram_service import _acquire_dedup_lock
            if not _acquire_dedup_lock(lead.lead_id, today_date):
                return {"status": "skipped", "reason": "already_claimed_today",
                        "lead_id": lead.lead_id, "date": today}

        # Plain text, no Markdown parsing of potentially untrusted lead names.
        message = (
            "AshbelOS — תוכנית פעולה יומית\n"
            f"לקוח: {lead.lead_name}\n"
            f"סיבה: {lead.reason}\n"
            f"פעולה: {lead.deep_link}"
        )
        result = telegram_service.send(message, parse_mode=None)

        if not force:
            from services.notifications.telegram_service import _set_delivery_status
            if not _set_delivery_status(
                lead.lead_id, today_date,
                "sent" if result.success else "failed"
            ):
                log.error("[Scheduler] telegram_delivery_job: delivery state unconfirmed")
                return {"status": "failed", "error": "delivery_status_unconfirmed",
                        "lead_id": lead.lead_id}

        if result.success:
            from events.event_bus import event_bus
            import events.event_types as ET
            event_bus.publish(
                ET.SCHEDULER_JOB_RAN,
                payload={
                    "job": "telegram_delivery", "date": today,
                    "lead_name": lead.lead_name, "channel": lead.channel,
                    "message_id": result.message_id,
                },
            )
            log.info("[Scheduler] telegram_delivery_job: delivered pid=%s message_id=%s",
                     pid, result.message_id)
            return {"status": "success", "message_id": result.message_id,
                    "lead_name": lead.lead_name, "channel": lead.channel,
                    "date": today}

        log.warning("[Scheduler] telegram_delivery_job: not sent pid=%s error=%s",
                    pid, result.error)
        return {"status": "failed", "error": result.error, "lead_name": lead.lead_name}

    except Exception as exc:
        log.exception("[Scheduler] telegram_delivery_job crashed pid=%s", pid)
        return {"status": "error", "error": type(exc).__name__}
    finally:
        _record_last_run("telegram_delivery")


def _job_maintenance():
    """Weekly health report + CLAUDE.md improvements. Sunday 07:00 IL."""
    try:
        from agents.departments.executive.maintenance_agent import MaintenanceAgent
        agent = MaintenanceAgent()
        analysis = agent.analyze_sessions()
        agent.propose_improvements(analysis)
        report   = agent.build_health_report(analysis)
        agent._log_run(analysis)
        from services.telegram_service import telegram_service
        telegram_service.send(report)
        log.info("[Scheduler] maintenance_job: done")
        _record_last_run("maintenance")
    except Exception as e:
        log.error(f"[Scheduler] maintenance_job crashed: {e}", exc_info=True)
        _record_last_run("maintenance")


def _job_gmail_scan():
    """Scan Gmail inbox for new aluminum leads. Runs every 30 min."""
    try:
        from services.integrations.gmail_listener import scan_inbox
        result = scan_inbox(max_results=20)
        log.info("[Scheduler] gmail_scan mode=%s scanned=%s candidates=%s",
                 result.get("mode"), result.get("scanned"), result.get("candidate_count"))
        _record_last_run("gmail_scan")
    except Exception as e:
        log.error(f"[Scheduler] gmail_scan crashed: {e}", exc_info=True)
        _record_last_run("gmail_scan")


def _job_maps_scan():
    """Scrape Google Maps for leads in key cities. Runs daily 06:00 IL."""
    try:
        from services.integrations.lead_scraper import scrape, CATEGORIES
        cities = ["נס ציונה", "רחובות", "ראשון לציון", "תל אביב"]
        total_created = 0
        for city in cities:
            for cat in CATEGORIES[:2]:   # limit to 2 categories per run
                result = scrape(city, cat)
                total_created += result.get("created", 0)
        log.info(f"[Scheduler] maps_scan: total_created={total_created}")
    except Exception as e:
        log.error(f"[Scheduler] maps_scan crashed: {e}", exc_info=True)


def _job_lead_followup_proposals():
    """
    Phase 13 — Daily 09:00 IL: scan for leads overdue for follow-up and
    create Telegram-approval requests for outreach drafts.

    Targets leads that:
      - Are not closed/irrelevant
      - Have an outreach_draft but no meeting yet
      - Were last updated > 72 hours ago
    Generates a follow-up draft per lead via outreach_intelligence and
    creates an ApprovalModel for human review via Telegram.
    Publishes LEAD_FOLLOWUP_PROPOSED for each.
    """
    try:
        import datetime as _dt
        from services.storage.repositories.lead_repo import LeadRepository
        from skills.outreach_intelligence import draft_followup
        from events.event_bus import event_bus
        import events.event_types as ET

        repo   = LeadRepository()
        leads  = repo.list_all(limit=100)
        cutoff = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=72)

        proposed = 0
        closed_statuses = {"סגור זכה", "לא רלוונטי", "closed", "won", "lost"}

        for lead in leads:
            try:
                if getattr(lead, "status", "") in closed_statuses:
                    continue
                if not getattr(lead, "outreach_draft", None):
                    continue
                if str(getattr(lead, "meeting_suggested", "false")).lower() in ("true", "1"):
                    continue

                # Check last update time
                updated = getattr(lead, "updated_at", None) or getattr(lead, "created_at", None)
                if updated and updated.tzinfo is None:
                    updated = updated.replace(tzinfo=_dt.timezone.utc)
                if updated and updated > cutoff:
                    continue   # too recent

                lead_dict = {
                    "id":     lead.id,
                    "name":   lead.name,
                    "phone":  lead.phone,
                    "city":   getattr(lead, "city", ""),
                    "status": getattr(lead, "status", ""),
                    "score":  getattr(lead, "score", 0),
                    "notes":  getattr(lead, "notes", ""),
                    "outreach_action": getattr(lead, "outreach_action", ""),
                }
                draft = draft_followup(lead_dict)

                # Create approval record
                try:
                    from services.storage.models.approval import ApprovalModel
                    from services.storage.db import get_session
                    import json

                    with get_session() as s:
                        approval = ApprovalModel(
                            action="lead_followup",
                            details=json.dumps({
                                "lead_id":   lead.id,
                                "lead_name": lead.name,
                                "phone":     lead.phone,
                                "channel":   draft.channel,
                                "body":      draft.body,
                                "action_type": "followup",
                            }, ensure_ascii=False),
                            risk_level="low",
                            status="pending",
                            requested_by="scheduler",
                        )
                        s.add(approval)

                    event_bus.publish(
                        ET.LEAD_FOLLOWUP_PROPOSED,
                        payload={
                            "lead_id":   lead.id,
                            "lead_name": lead.name,
                            "channel":   draft.channel,
                        },
                    )
                    proposed += 1
                except Exception as e_inner:
                    log.warning(f"[Scheduler] followup_proposal approval failed lead={lead.id}: {e_inner}")

            except Exception as e_lead:
                log.warning(f"[Scheduler] followup_proposal lead={getattr(lead, 'id', '?')} failed: {e_lead}")

        if proposed:
            log.info(f"[Scheduler] lead_followup_proposals: proposed={proposed}")
        else:
            log.debug("[Scheduler] lead_followup_proposals: no overdue leads")

    except Exception as e:
        log.error(f"[Scheduler] lead_followup_proposals crashed: {e}", exc_info=True)


# ── Scheduler lifecycle ───────────────────────────────────────────────────────

def start():
    """Start the APScheduler background scheduler. Idempotent."""
    global _scheduler, _started
    with _lock:
        if _started:
            log.debug("[Scheduler] already running")
            return

        try:
            from apscheduler.schedulers.background import BackgroundScheduler
            import pytz

            il_tz = pytz.timezone("Asia/Jerusalem")
            sched = BackgroundScheduler(timezone=il_tz)
            from scheduler.job_claim import FOLLOWUP_MINUTES, run_scheduled_once

            def add_claimed_job(callback, **options):
                job_id = options["id"]
                sched.add_job(run_scheduled_once, args=[job_id, callback], **options)

            # One existing followup job: request check every two minutes;
            # full source sweep at the original four-hour boundary.
            add_claimed_job(
                _job_followup,
                trigger="interval",
                minutes=FOLLOWUP_MINUTES,
                start_date=datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc),
                id="followup",
                replace_existing=True,
                misfire_grace_time=90,
            )

            # Daily plan every morning at 07:30 IL
            add_claimed_job(
                _job_daily_plan,
                trigger="cron",
                hour=7, minute=30,
                id="daily_plan",
                replace_existing=True,
                misfire_grace_time=1800,
            )

            # Legacy jobs are intentionally not registered. Their functions
            # and past run records remain intact; ChatGPT is the sole meeting.
            sched.start()
            _scheduler = sched
            _started   = True

            # ── Registry log: all jobs + next_run_time ─────────────────────────
            jobs  = sched.get_jobs()
            lines = [
                f"{j.id} @ {j.next_run_time.strftime('%H:%M %Z') if j.next_run_time else 'pending'}"
                for j in jobs
            ]
            # A bounded startup receipt is visible even with production INFO
            # logging suppressed. It reports registry only, not business success.
            log.warning("[Scheduler] project_first_registry active=%s paused=%s",
                        ",".join(sorted(j.id for j in jobs)),
                        ",".join(sorted(_PAUSED_JOB_IDS)))
            log.info(f"[Scheduler] Registered Jobs: [{', '.join(lines)}]")

        except ImportError:
            log.warning("[Scheduler] apscheduler not installed — autonomous jobs disabled")
        except Exception as e:
            log.error(f"[Scheduler] failed to start: {e}", exc_info=True)


def stop():
    """Graceful shutdown."""
    global _scheduler, _started
    with _lock:
        if _scheduler and _started:
            try:
                _scheduler.shutdown(wait=False)
            except Exception:
                pass
            _started = False
            log.info("[Scheduler] stopped")


def status() -> dict:
    """Return scheduler status with job list, next-run times, and last-run history."""
    jobs_info = []
    if _scheduler and _started:
        for j in _scheduler.get_jobs():
            jobs_info.append({
                "id":       j.id,
                "next_run": j.next_run_time.isoformat() if j.next_run_time else None,
            })

    last_runs: dict = {}
    try:
        from memory.memory_store import MemoryStore
        for job_id in (*_JOB_IDS, *_PAUSED_JOB_IDS):
            v = MemoryStore.read("scheduler", f"last_run_{job_id}")
            if v:
                last_runs[job_id] = v
    except Exception:
        pass

    try:
        from scheduler.job_claim import recent_claims
        claims = recent_claims()
    except Exception:
        claims = []

    return {
        "recent_claims": claims,
        "profile": "project_first",
        "paused_jobs": list(_PAUSED_JOB_IDS),
        "running":   _started,
        "jobs":      jobs_info,
        "last_runs": last_runs,
    }

