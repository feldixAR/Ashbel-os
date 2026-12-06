"""
services/notifications/telegram_service.py — Batch 10.1: Daily Learning Push.

send_daily_learning_report():
  Pulls data from the learning engine directly (no HTTP roundtrip),
  formats a safe plain-text Hebrew digest, and sends only via the
  existing outbound-permission-gated TelegramService.

Environment variables required:
    TELEGRAM_BOT_TOKEN  — bot token from @BotFather
    TELEGRAM_CHAT_ID    — operator chat/channel ID
    OS_API_KEY          — verified present but not used for direct calls

Resilience:
    Missing env vars → warning logged, no crash.
    Learning engine errors → fallback "no data" message sent.
    Telegram API errors → logged, not raised.
"""

from __future__ import annotations

import datetime
import logging
import os

try:
    import pytz
except ImportError:
    pytz = None
from sqlalchemy.exc import IntegrityError

log = logging.getLogger(__name__)
_IL_TZ       = (pytz.timezone("Asia/Jerusalem") if pytz else __import__("datetime").timezone(__import__("datetime").timedelta(hours=3)))
_AVG_DEAL    = 15_000   # ILS — Ashbal Aluminum baseline

# Sentinel key used in sent_notifications to deduplicate the learning report.
# Must not collide with any real lead_id — prefixed to guarantee uniqueness.
_DEDUP_KEY   = "__daily_learning_report__"


# ── Public entry point ─────────────────────────────────────────────────────────

def send_daily_learning_report() -> dict:
    """Send a daily owner digest only when outbound is explicitly enabled.

    Claim is pending before sending and becomes sent only after provider success.
    Failure is recorded and may be claimed again without lying about delivery.
    """
    from services.telegram_service import telegram_service

    # Check permission BEFORE touching the database or assembling a message.
    # The sender itself also checks the gate, preventing bypasses.
    if telegram_service._outbound_blocked():
        return {"success": False, "skipped": True,
                "message_id": "", "error": "outbound_disabled"}

    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        log.warning("[DailyLearning] Missing Telegram owner configuration")
        return {"success": False, "skipped": True,
                "message_id": "", "error": "missing_env_vars"}

    today_il = datetime.datetime.now(_IL_TZ).date()
    if not _acquire_dedup_lock(_DEDUP_KEY, today_il):
        return {"success": True, "skipped": True,
                "message_id": "", "error": ""}

    try:
        data = _collect_report_data()
        result = _send(_format_message(data))
    except Exception as exc:
        log.exception("[DailyLearning] Report generation/delivery failed")
        result = {"success": False, "message_id": "",
                  "error": type(exc).__name__}

    # A provider error must never be recorded as a successfully sent message.
    if not _set_delivery_status(_DEDUP_KEY, today_il,
                                "sent" if result["success"] else "failed"):
        log.error("[DailyLearning] Could not persist provider delivery result")
        result["success"] = False
        result["error"] = "delivery_status_unconfirmed"
    result["skipped"] = False
    return result

# ── Dedup lock ─────────────────────────────────────────────────────────────────

def _acquire_dedup_lock(job_key: str, delivery_date) -> bool:
    """Claim one delivery per day using the existing database unique key.

    Failed attempts can be reclaimed by exactly one worker. Pending and sent
    deliveries cannot be taken concurrently or replayed.
    """
    from services.storage.db import SessionLocal
    from services.storage.models.notification import SentNotificationModel

    db = SessionLocal()
    try:
        db.add(SentNotificationModel(
            lead_id=job_key, delivery_date=delivery_date, status="pending",
        ))
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        updated = (
            db.query(SentNotificationModel)
            .filter_by(lead_id=job_key, delivery_date=delivery_date,
                       status="failed")
            .update({"status": "pending"}, synchronize_session=False)
        )
        db.commit()
        return updated == 1
    finally:
        db.close()


def _set_delivery_status(job_key: str, delivery_date, status: str) -> bool:
    """Persist the real provider outcome; never mark sent before delivery."""
    if status not in {"sent", "failed"}:
        raise ValueError("Invalid notification delivery status")
    from services.storage.db import SessionLocal
    from services.storage.models.notification import SentNotificationModel

    db = SessionLocal()
    try:
        updated = (
            db.query(SentNotificationModel)
            .filter_by(lead_id=job_key, delivery_date=delivery_date,
                       status="pending")
            .update({"status": status}, synchronize_session=False)
        )
        db.commit()
        return updated == 1
    except Exception:
        db.rollback()
        log.exception("[DailyLearning] Delivery status write failed")
        return False
    finally:
        db.close()

# ── Data collector ─────────────────────────────────────────────────────────────

def _collect_report_data() -> dict:
    """
    Call the learning engine directly to get KPIs.
    Returns a safe dict even if the engine fails.
    """
    result = {
        "top_channel":      None,
        "top_audience":     None,
        "revenue_24h":      {"closed_won": 0, "revenue_ils": 0},
        "revenue_7d":       {"closed_won": 0, "revenue_ils": 0},
        "all_metrics_count": 0,
        "error":            None,
    }

    try:
        from services.growth.learning_engine import revenue_window
        from services.storage.db import get_session
        from services.storage.models.analytics import PerformanceMetric

        # Revenue windows (live query)
        result["revenue_24h"] = revenue_window(hours=24)
        result["revenue_7d"]  = revenue_window(hours=24 * 7)

        # Top performers from PerformanceMetric snapshot
        with get_session() as session:
            rows = (
                session.query(PerformanceMetric)
                .filter(PerformanceMetric.sample_size >= 3)
                .order_by(PerformanceMetric.conversion_rate.desc())
                .all()
            )
            all_metrics = [r.to_dict() for r in rows]

        result["all_metrics_count"] = len(all_metrics)

        channels  = [m for m in all_metrics if m["dim_type"] == "channel"]
        audiences = [m for m in all_metrics if m["dim_type"] == "audience"]

        result["top_channel"]  = channels[0]  if channels  else None
        result["top_audience"] = audiences[0] if audiences else None

    except Exception as e:
        log.error(f"[DailyLearning] data collection failed: {e}", exc_info=True)
        result["error"] = str(e)

    return result


# ── Message formatter ──────────────────────────────────────────────────────────

def _format_message(data: dict) -> str:
    """Plain text only: arbitrary customer/business characters cannot break Telegram."""
    now_il = datetime.datetime.now(_IL_TZ)
    time_str = now_il.strftime("%d/%m/%Y %H:%M")

    channel = data.get("top_channel")
    if channel:
        conv_pct = round(channel["conversion_rate"] * 100, 1)
        ch_line = f"{channel['dim_value'].capitalize()} — המרה {conv_pct}% ({channel['total_won']} עסקאות)"
    else:
        ch_line = "אין מספיק נתונים עדיין"

    audience = data.get("top_audience")
    if audience:
        conv_pct = round(audience["conversion_rate"] * 100, 1)
        aud_line = f"{_heb_audience(audience['dim_value'])} — {audience['total_won']} עסקאות ({conv_pct}% המרה)"
    else:
        aud_line = "אין מספיק נתונים עדיין"

    r24 = data.get("revenue_24h", {})
    r7d = data.get("revenue_7d", {})
    rev_24h = f"₪{r24.get('revenue_ils', 0):,} ({r24.get('closed_won', 0)} עסקאות)"
    rev_7d = f"₪{r7d.get('revenue_ils', 0):,} ({r7d.get('closed_won', 0)} עסקאות)"
    error = data.get("error")
    note = f"\\n⚠️ שגיאת נתונים: {str(error)[:80]}" if error else ""
    return (
        f"📊 AshbelOS — סיכום למידה יומי\\n"
        f"🏆 ערוץ מוביל: {ch_line}\\n"
        f"👥 קהל מוביל: {aud_line}\\n"
        f"💰 הכנסות 24 שעות: {rev_24h}\\n"
        f"💰 הכנסות 7 ימים: {rev_7d}\\n"
        f"⏰ עודכן: {time_str} IL{note}"
    )

# ── Sender ─────────────────────────────────────────────────────────────────────

def _send(text: str) -> dict:
    """Always use the central permission gate; send literal plain text."""
    from services.telegram_service import telegram_service

    result = telegram_service.send(text, parse_mode=None)
    if result.success:
        log.info("[DailyLearning] Telegram sent message_id=%s", result.message_id)
    else:
        log.warning("[DailyLearning] Telegram not sent: %s", result.error)
    return {"success": result.success, "message_id": result.message_id,
            "error": result.error}

# ── Audience label helper ──────────────────────────────────────────────────────

_AUD_HEB = {
    "contractors":        "קבלנים",
    "architects":         "אדריכלים",
    "interior_designers": "מעצבי פנים",
    "general":            "לקוחות כלליים",
}

def _heb_audience(key: str) -> str:
    return _AUD_HEB.get(key, key)
