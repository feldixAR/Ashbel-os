"""No live Telegram calls: regression for the production delivery permission gate."""
import datetime
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import Mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


def _modules():
    learning = import_module("services.notifications.telegram_service")
    core = import_module("services.telegram_service")
    return learning, core


def test_daily_digest_does_not_even_claim_when_outbound_disabled(monkeypatch):
    learning, core = _modules()
    monkeypatch.setattr(core.telegram_service, "_outbound_enabled", False)
    claim = Mock(side_effect=AssertionError("must not claim disabled delivery"))
    http = Mock(side_effect=AssertionError("must not make an HTTP call"))
    monkeypatch.setattr(learning, "_acquire_dedup_lock", claim)
    monkeypatch.setattr(core.httpx, "post", http)
    result = learning.send_daily_learning_report()
    assert result == {"success": False, "skipped": True,
                      "message_id": "", "error": "outbound_disabled"}
    claim.assert_not_called()
    http.assert_not_called()


def test_plain_text_sender_handles_telegram_reserved_punctuation(monkeypatch):
    learning, core = _modules()
    monkeypatch.setattr(core.telegram_service, "_outbound_enabled", True)
    monkeypatch.setattr(core.telegram_service, "_token", "TEST_TOKEN")
    monkeypatch.setattr(core.telegram_service, "_chat_id", "123")
    observed = []

    def no_network(url, json, timeout):
        observed.append(json)
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"ok": True, "result": {"message_id": 42}}
        return response

    monkeypatch.setattr(core.httpx, "post", no_network)
    text = "בדיקת (חלון) [1] ! _ * ~ + # ו- 100% (מתוך 3)"
    result = learning._send(text)
    assert result["success"] is True
    assert observed[0]["text"] == text
    assert "parse_mode" not in observed[0]


def test_database_claim_pending_failed_retry_and_sent_no_replay(monkeypatch):
    learning, _ = _modules()
    storage = import_module("services.storage.db")
    model = import_module("services.storage.models.notification").SentNotificationModel
    engine = create_engine("sqlite:///:memory:")
    model.__table__.create(engine)
    monkeypatch.setattr(storage, "SessionLocal", sessionmaker(bind=engine))
    day = datetime.date(2026, 12, 6)
    try:
        assert learning._acquire_dedup_lock("test-daily", day)
        assert not learning._acquire_dedup_lock("test-daily", day)
        with sessionmaker(bind=engine)() as session:
            record = session.query(model).filter_by(lead_id="test-daily").one()
            assert record.status == "pending"
        assert learning._set_delivery_status("test-daily", day, "failed")
        assert learning._acquire_dedup_lock("test-daily", day)
        assert learning._set_delivery_status("test-daily", day, "sent")
        assert not learning._acquire_dedup_lock("test-daily", day)
        with sessionmaker(bind=engine)() as session:
            record = session.query(model).filter_by(lead_id="test-daily").one()
            assert record.status == "sent"
    finally:
        engine.dispose()


def test_daily_report_updates_delivery_status_with_actual_outcome(monkeypatch):
    learning, core = _modules()
    monkeypatch.setattr(core.telegram_service, "_outbound_enabled", True)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "TEST_TOKEN")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    monkeypatch.setattr(learning, "_acquire_dedup_lock", Mock(return_value=True))
    monkeypatch.setattr(learning, "_collect_report_data",
                        lambda: {"revenue_24h": {}, "revenue_7d": {}})
    status = Mock(return_value=True)
    monkeypatch.setattr(learning, "_set_delivery_status", status)
    send = Mock(return_value={"success": False, "message_id": "", "error": "provider_error"})
    monkeypatch.setattr(learning, "_send", send)
    failure = learning.send_daily_learning_report()
    assert not failure["success"]
    assert status.call_args.args[-1] == "failed"
    send.return_value = {"success": True, "message_id": "10", "error": ""}
    success = learning.send_daily_learning_report()
    assert success["success"] and not success["skipped"]
    assert status.call_args.args[-1] == "sent"
    assert "\n" in send.call_args.args[0]
    assert "*" not in send.call_args.args[0]


def test_scheduled_lead_skips_before_scoring_any_customer(monkeypatch):
    _, core = _modules()
    monkeypatch.setattr(core.telegram_service, "_outbound_enabled", False)
    outreach = import_module("engines.outreach_engine")
    scorer = Mock(side_effect=AssertionError("disabled must not score leads"))
    monkeypatch.setattr(outreach, "daily_outreach_summary", scorer)
    from scheduler.revenue_scheduler import _job_telegram_delivery

    result = _job_telegram_delivery()
    assert result["status"] == "skipped"
    assert result["reason"] == "outbound_disabled"
    scorer.assert_not_called()


def test_scheduled_delivery_failure_is_not_marked_sent(monkeypatch):
    learning, core = _modules()
    monkeypatch.setattr(core.telegram_service, "_outbound_enabled", True)
    monkeypatch.setattr(core.telegram_service, "send",
                        Mock(return_value=core.TelegramResult(False, error="provider_error")))
    outreach = import_module("engines.outreach_engine")
    lead = SimpleNamespace(lead_id="synthetic-123", lead_name="בדיקה (לא לקוח)",
                           reason="test", deep_link="https://example.test/", channel="test")
    monkeypatch.setattr(outreach, "daily_outreach_summary",
                        lambda: SimpleNamespace(top_priorities=[lead]))
    monkeypatch.setattr(learning, "_acquire_dedup_lock", Mock(return_value=True))
    finish = Mock(return_value=True)
    monkeypatch.setattr(learning, "_set_delivery_status", finish)

    from scheduler.revenue_scheduler import _job_telegram_delivery
    result = _job_telegram_delivery()
    assert result["status"] == "failed"
    assert finish.call_args.args[-1] == "failed"
    core.telegram_service.send.assert_called_once()
    assert core.telegram_service.send.call_args.kwargs["parse_mode"] is None
