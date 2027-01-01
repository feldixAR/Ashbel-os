"""Database-backed claims shared by all workers and retained across restarts.

At most one worker may invoke a job for an occurrence. A crashed worker leaves
its claim for operator investigation; automatic replay could duplicate an
external side effect. ``returned`` means only that the callback returned: jobs
may handle their own errors and this wrapper does not invent success.
"""
import datetime
import logging
import json
import re

log = logging.getLogger(__name__)
FOLLOWUP_MINUTES = 2
_INTERVAL_SECONDS = {'followup': FOLLOWUP_MINUTES * 60, 'gmail_scan': 30 * 60}


def full_followup_due(now=None):
    """Retain the original four-hour sweep; intervening ticks check requests only."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if now.tzinfo is None:
        raise ValueError('scheduled time must include a timezone')
    return int(now.timestamp()) % (4 * 3600) < FOLLOWUP_MINUTES * 60


def occurrence_slot(job_id, now=None):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if now.tzinfo is None:
        raise ValueError('scheduled time must include a timezone')
    if job_id in _INTERVAL_SECONDS:
        seconds = _INTERVAL_SECONDS[job_id]
        return ('2m:' if job_id == 'followup' else '') + str(int(now.timestamp()) // seconds)
    from zoneinfo import ZoneInfo
    # Daily/weekly cron jobs run once on their local scheduled calendar date.
    return now.astimezone(ZoneInfo('Asia/Jerusalem')).date().isoformat()


def run_scheduled_once(job_id, callback, now=None):
    from sqlalchemy.exc import IntegrityError
    from services.storage.db import get_session
    from services.storage.models.scheduler_run import SchedulerRunModel

    slot = occurrence_slot(job_id, now)
    try:
        with get_session() as session:
            session.add(SchedulerRunModel(job_id=job_id, slot=slot, status='claimed'))
            session.flush()
    except IntegrityError:
        log.info('[Scheduler] occurrence already claimed job=%s slot=%s', job_id, slot)
        return {'status': 'skipped', 'reason': 'already_claimed', 'job_id': job_id, 'slot': slot}
    except Exception:
        # Never run an unclaimed job when the coordination database is unavailable.
        log.exception('[Scheduler] claim unavailable job=%s slot=%s', job_id, slot)
        return {'status': 'blocked', 'reason': 'claim_unavailable', 'job_id': job_id, 'slot': slot}

    return _invoke_claimed(job_id, slot, callback)


_PREEXEC_ERROR = 'preexecution:governing_spec_unavailable'
# One historical occurrence predates typed reasons. The production receipt
# 2027-01-01 05:30:00.569Z confirms the policy read failed before CRM/event.
# Never treat other historical blocked claims as recoverable.
_LEGACY_SLOT = '2027-01-01'
_LEGACY_WINDOW = (
    datetime.datetime(2027, 1, 1, 5, 30, 0, tzinfo=datetime.timezone.utc),
    datetime.datetime(2027, 1, 1, 5, 30, 2, tzinfo=datetime.timezone.utc),
)


def _safe_prior(row, slot):
    if row is None:
        return {'status': 'missed', 'reason': 'same_day_missing_claim'}
    if row.status != 'blocked' or not row.finished_at:
        return None
    reason = row.error
    if reason != _PREEXEC_ERROR:
        if reason is not None or slot != _LEGACY_SLOT:
            return None
        try:
            finished = datetime.datetime.fromisoformat(row.finished_at)
            if finished.tzinfo is None or not _LEGACY_WINDOW[0] <= finished <= _LEGACY_WINDOW[1]:
                return None
        except (ValueError, TypeError):
            return None
        reason = 'legacy_governing_spec_unavailable_verified_log_2027-01-01T05:30:00.569Z'
    return {'status': 'blocked', 'reason': reason,
            'finished_at': row.finished_at}


def _daily_event_exists(session, slot):
    from services.storage.models.business_event import BusinessEventModel
    # Any matching event is sufficient to deny recovery, including pending,
    # failed, partially executed and another tenant's receipt.
    return session.query(BusinessEventModel.id).filter_by(
        source='scheduled_management', source_event_id=f'daily-plan:{slot}').first() is not None


def _recovery_slot(now):
    from zoneinfo import ZoneInfo
    local = now.astimezone(ZoneInfo('Asia/Jerusalem'))
    # Leave sufficient time to avoid the business event crossing midnight.
    if datetime.time(7,30) <= local.time() < datetime.time(23,55):
        return local.date().isoformat()
    return None


def recover_daily_plan_if_due(callback, ready, now=None):
    """Use the existing daily occurrence once after a proven pre-event block.

    Called by the existing followup heartbeat, never another scheduled job.
    A crash/unknown/started event/completed claim is deliberately not replayed.
    Readiness checks are read-only and happen before the atomic claim.
    """
    from sqlalchemy import exists
    from sqlalchemy.exc import IntegrityError
    from services.storage.db import get_session
    from services.storage.models.scheduler_run import SchedulerRunModel as Claim
    from services.storage.models.business_event import BusinessEventModel as Event
    clock = now or datetime.datetime.now(datetime.timezone.utc)
    slot = _recovery_slot(clock)
    if not slot:
        return {'status': 'skipped', 'reason': 'outside_recovery_window'}
    try:
        with get_session() as session:
            row = session.get(Claim, ('daily_plan', slot))
            prior = _safe_prior(row, slot)
            if not prior or _daily_event_exists(session, slot):
                return {'status': 'skipped', 'reason': 'recovery_not_eligible'}
        if not ready():
            return {'status': 'blocked', 'reason': 'recovery_prerequisite_unavailable'}
        if now is None and _recovery_slot(datetime.datetime.now(datetime.timezone.utc)) != slot:
            return {'status': 'skipped', 'reason': 'outside_recovery_window'}
        history = json.dumps({'recovery_from': prior}, sort_keys=True)
        with get_session() as session:
            if _daily_event_exists(session, slot):
                return {'status': 'skipped', 'reason': 'daily_event_exists'}
            if prior['status'] == 'missed':
                session.add(Claim(job_id='daily_plan', slot=slot, status='claimed',
                                  error=history))
                session.flush()
            else:
                # Compare the exact prior row and absence of an event in the
                # same UPDATE. A concurrent worker can only observe one winner.
                event_exists = exists().where(Event.source == 'scheduled_management',
                                              Event.source_event_id == f'daily-plan:{slot}')
                old_error = None if prior['reason'].startswith('legacy_') else _PREEXEC_ERROR
                changed = session.query(Claim).filter(
                    Claim.job_id == 'daily_plan', Claim.slot == slot,
                    Claim.status == 'blocked', Claim.error == old_error,
                    Claim.finished_at == prior['finished_at'], ~event_exists).update(
                    {Claim.status: 'claimed', Claim.finished_at: None, Claim.error: history},
                    synchronize_session=False)
                if changed != 1:
                    return {'status': 'skipped', 'reason': 'recovery_already_claimed'}
    except IntegrityError:
        return {'status': 'skipped', 'reason': 'recovery_already_claimed'}
    except Exception:
        log.warning('[Scheduler] daily_recovery_preflight_unavailable')
        return {'status': 'blocked', 'reason': 'recovery_claim_unavailable'}
    log.warning('[Scheduler] daily_recovery_claim slot=%s prior=%s', slot, history)
    return _invoke_claimed('daily_plan', slot, callback, recovery_from=prior)


def _invoke_claimed(job_id, slot, callback, *, recovery_from=None):
    from services.storage.db import get_session
    from services.storage.models.scheduler_run import SchedulerRunModel
    status, error = 'returned', None
    try:
        result = callback()
        # Explicit negative outcomes from a job are not successful returns.
        # Keep "returned" for legacy callbacks; never infer business success.
        if isinstance(result, dict):
            outcome = result.get("status")
            if outcome in ("blocked", "review_required", "failed", "error", "skipped", "internal_verified"):
                status = "failed" if outcome == "error" else outcome
            if (job_id == 'daily_plan' and outcome == 'blocked'
                    and result.get('preexecution_blocked') is True
                    and result.get('reason') == 'governing_spec_unavailable'
                    and not result.get('event_id')):
                error = _PREEXEC_ERROR
        return result
    except Exception as exc:
        status, error = 'failed', type(exc).__name__
        raise
    finally:
        try:
            with get_session() as session:
                row = session.get(SchedulerRunModel, (job_id, slot))
                row.status = status
                row.error = (json.dumps({'recovery_from': recovery_from, 'outcome_error': error},
                                        sort_keys=True) if recovery_from else error)
                row.finished_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
            if job_id in ('followup', 'daily_plan'):
                # Bounded receipt only, after the durable claim transaction commits.
                log.warning('[Scheduler] occurrence_receipt job=%s slot=%s status=%s', job_id, slot, status)
                if recovery_from:
                    log.warning('[Scheduler] daily_recovery_outcome slot=%s status=%s', slot, status)
            if job_id == 'daily_plan':
                log_daily_aggregate(slot)
        except Exception:
            log.exception('[Scheduler] claim result unavailable job=%s slot=%s', job_id, slot)


def log_daily_aggregate(slot, *, project_event_id=None):
    """Privacy-safe receipt from the persisted event, not model/CRM data."""
    try:
        from scheduler.management_review import read_daily_management_result
        from zoneinfo import ZoneInfo
        stamp = datetime.datetime.fromisoformat(slot).replace(tzinfo=ZoneInfo('Asia/Jerusalem'))
        result = (read_daily_management_result(clock=stamp, project_event_id=project_event_id)
                  if project_event_id else read_daily_management_result(clock=stamp))
        # Fixed codes only: arbitrary provider/customer text is never logged.
        statuses = {'not_recorded', 'not_verified', 'receipt_unavailable', 'analyzed',
                    'pending', 'blocked', 'failed', 'review_required', 'screened_read_only',
                    'research_blocked', 'not_searched_in_this_batch', 'searched',
                    'checked_no_candidates', 'checked', 'partial', 'unavailable',
                    'structured_source_scanned', 'direct_revalidated', 'no_qualified_evidence',
                    'provider_checked', 'qa_verified_advice_only', 'unverified',
                    'direct_scan_partial_no_qualified', 'direct_sources_checked_no_qualified',
                    'direct_sources_discovered', 'revalidated_sources_new_discovery_blocked',
                    'focused_no_new_material_evidence', 'focused_receipt_reused_no_new_scan',
                    'not_applicable', 'processing', 'retry', 'dead_letter'}
        reasons = {'governing_spec_unavailable', 'business_execution_not_verified',
                   'openai_pilot_lifetime_limit', 'public_research_direct_evidence_preferred',
                   'openai_pilot_durable_budget_unavailable', 'openai_pilot_budget_ledger_unverified',
                   'openai_plan_access_pending', 'openai_pilot_model_not_allowed',
                   'public_research_unavailable', 'focused_receipt_reused_no_new_scan',
                   'no_current_verified_evidence', 'direct_sources_no_qualified_evidence',
                   'direct_sources_unavailable', 'no_previous_source_evidence',
                   'source_access_unavailable', 'no_new_qualified_candidates',
                   'public_research_time_budget_exhausted', 'direct_sources_checked_no_qualified',
                   'direct_scan_partial_no_qualified', 'non_workday', 'prospecting_request_expired',
                   'public_research_areas_not_configured', 'public_research_requested_area_outside_configured_scope',
                   'public_research_source_focus_direct_only', 'public_research_direct_only', 'public_research_receipt_unavailable', 'public_task_projection_unverified',
                   'management_audit_rejected', 'public_research_disabled'}
        def code(v, allowed):
            return v if isinstance(v,str) and v in allowed else ('unclassified' if v else None)
        def count(v):
            return v if type(v) is int and 0 <= v <= 10**7 else None
        event_id = result.get('event_id')
        if not isinstance(event_id,str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', event_id):
            event_id = None
        axes = {}
        for axis in ('private_homes','residential_buildings','referral_partners'):
            a = (result.get('axes') or {}).get(axis) or {}
            candidates = result.get('candidates') or []
            axes[axis] = {'status':code(a.get('status'),statuses),
                          'reason':code(a.get('reason'),reasons),
                          'candidate_count':count(a.get('candidate_count')),
                          'direct_attempt_count':count(a.get('direct_attempt_count')),
                          'remaining_url_count':count(a.get('remaining_url_count')),
                          'observed_tool_calls':count(a.get('observed_tool_calls')),
                          'direct_scan_partial':a.get('direct_scan_partial') if type(a.get('direct_scan_partial')) is bool else None,
                          'receipt_reused':a.get('receipt_reused') if type(a.get('receipt_reused')) is bool else None,
                          'ready_count':sum(r.get('revenue_axis')==axis and r.get('ready_for_approval') is True
                                            for r in candidates if isinstance(r,dict))
                                        if 'candidates' in result else None}
        payload = {'slot':slot,'scope':'project_prospecting' if project_event_id else 'daily_plan','event_id':event_id,'status':code(result.get('status'),statuses),
                   'research_status':code(result.get('research_status'),statuses),
                   'research_reason':code(result.get('research_reason'),reasons),
                   'verified_new_leads':count(result.get('verified_new_leads')),
                   'verified_open_rfqs':count(result.get('verified_open_rfqs')),
                   'qa_passed':result.get('qa_passed') is True,'axes':axes,
                   'business_acceptance':False}
        from services.business_events.openai_pilot import public_guard_diagnostic
        for when in ("before","after"):
            field=f"pilot_guard_{when}_research"
            guard=public_guard_diagnostic(result.get(field))
            if guard is not None:
                payload[field]=guard
        if not project_event_id or event_id is not None:
            log.warning('[Scheduler] %s %s', 'project_business_aggregate' if project_event_id else 'daily_business_aggregate',
                        json.dumps(payload,sort_keys=True))
    except Exception:
        log.warning('[Scheduler] daily_business_aggregate_unavailable slot=%s',slot)


def recent_claims(limit=20):
    from services.storage.db import get_session
    from services.storage.models.scheduler_run import SchedulerRunModel
    with get_session() as session:
        rows = (session.query(SchedulerRunModel)
                .order_by(SchedulerRunModel.created_at.desc()).limit(limit).all())
        return [{'job_id': row.job_id, 'slot': row.slot, 'status': row.status,
                 'finished_at': row.finished_at} for row in rows]
