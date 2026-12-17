"""Database-backed claims shared by all workers and retained across restarts.

At most one worker may invoke a job for an occurrence. A crashed worker leaves
its claim for operator investigation; automatic replay could duplicate an
external side effect. ``returned`` means only that the callback returned: jobs
may handle their own errors and this wrapper does not invent success.
"""
import datetime
import logging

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

    status, error = 'returned', None
    try:
        result = callback()
        # Explicit negative outcomes from a job are not successful returns.
        # Keep "returned" for legacy callbacks; never infer business success.
        if isinstance(result, dict):
            outcome = result.get("status")
            if outcome in ("blocked", "review_required", "failed", "error", "skipped", "internal_verified"):
                status = "failed" if outcome == "error" else outcome
        return result
    except Exception as exc:
        status, error = 'failed', type(exc).__name__
        raise
    finally:
        try:
            with get_session() as session:
                row = session.get(SchedulerRunModel, (job_id, slot))
                row.status = status
                row.error = error
                row.finished_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
            if job_id in ('followup', 'daily_plan'):
                # Bounded receipt only, after the durable claim transaction commits.
                log.warning('[Scheduler] occurrence_receipt job=%s slot=%s status=%s', job_id, slot, status)
        except Exception:
            log.exception('[Scheduler] claim result unavailable job=%s slot=%s', job_id, slot)


def recent_claims(limit=20):
    from services.storage.db import get_session
    from services.storage.models.scheduler_run import SchedulerRunModel
    with get_session() as session:
        rows = (session.query(SchedulerRunModel)
                .order_by(SchedulerRunModel.created_at.desc()).limit(limit).all())
        return [{'job_id': row.job_id, 'slot': row.slot, 'status': row.status,
                 'finished_at': row.finished_at} for row in rows]
