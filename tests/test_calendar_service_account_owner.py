"""No-network calendar permission and CRM owner-task identity checks."""
import datetime
import json
from unittest.mock import Mock

import pytest

from services.integrations import calendar


def test_calendar_service_account_requires_explicit_owner_calendar(monkeypatch):
    monkeypatch.setattr(calendar, "GOOGLE_CALENDAR_TOKEN", "")
    monkeypatch.setenv("ASHBEL_CALENDAR_SYNC_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON", '{"type":"service_account"}')
    monkeypatch.delenv("ASHBEL_CALENDAR_OWNER_ID", raising=False)
    assert not calendar._service_account_calendar_configured()
    assert calendar.calendar_service.create_event(
        calendar.CalendarEvent(title="אסיף פנימי", date="2026-12-15", task_id="test-task")
    ).error == "calendar_draft_not_synchronized"
    monkeypatch.setenv("ASHBEL_CALENDAR_OWNER_ID", "primary")
    assert not calendar._service_account_calendar_configured()


def test_calendar_service_account_rejects_untrusted_token_uri(monkeypatch):
    monkeypatch.setattr(calendar, "GOOGLE_CALENDAR_TOKEN", "")
    monkeypatch.setenv("ASHBEL_CALENDAR_SYNC_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_CALENDAR_OWNER_ID", "owner@example.test")
    monkeypatch.setenv("ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON", json.dumps(
        {"type": "service_account", "token_uri": "https://example.invalid/fake"}
    ))
    with pytest.raises(ValueError, match="credentials_invalid"):
        calendar._calendar_authorization()


def owner_task(date="2026-12-15", status="future", person="עמית"):
    return {
        "subject": "מנדל קרסיק — מעקב שלד",
        "owner": person, "due_date": date, "disposition": status,
        "action": "לבדוק התקדמות שלד בתאריך פנימי, ללא אישור פגישה",
        "evidence": {"range": "'תור עבודה'!A5:H5"},
    }


def test_calendar_only_reconciles_dated_owner_work_items(monkeypatch):
    monkeypatch.setattr(calendar, "GOOGLE_CALENDAR_TOKEN", "TEST_TOKEN")
    sent = []
    def fake(event):
        sent.append(event)
        return calendar.EventResult(
            success=True, mode="api", event_id="asif-calendar-id"
        )
    monkeypatch.setattr(calendar.calendar_service, "create_event", fake)
    today = datetime.date(2026, 12, 6)

    first = calendar.sync_owner_work_item(owner_task(), today=today)
    second = calendar.sync_owner_work_item(owner_task(), today=today)
    assert first == second == {"status": "verified", "event_id": "asif-calendar-id"}
    assert len(sent) == 2
    assert sent[0].task_id == sent[1].task_id
    assert sent[0].time == "10:00" and sent[0].duration_min == 30
    assert "פנימי" in sent[0].notes
    assert not sent[0].attendee_phone
    assert "תור עבודה" in sent[0].notes

    assert calendar.sync_owner_work_item(
        owner_task(person="מערכת"), today=today
    )["reason"] == "not_owner_action"
    assert calendar.sync_owner_work_item(
        owner_task(date="2026-12-05"), today=today
    )["reason"] == "overdue_requires_owner_review"
    assert calendar.sync_owner_work_item(
        owner_task(date=""), today=today
    )["reason"] == "missing_dated_task"
    assert calendar.sync_owner_work_item(
        owner_task(status="completed"), today=today
    )["reason"] == "completed_task_requires_event_reconciliation"
    assert len(sent) == 2


def test_calendar_provider_failure_never_masquerades_as_synced(monkeypatch):
    monkeypatch.setattr(calendar, "GOOGLE_CALENDAR_TOKEN", "TEST_TOKEN")
    monkeypatch.setattr(calendar.calendar_service, "create_event",
                        Mock(return_value=calendar.EventResult(
                            success=False, mode="api", error="calendar_readback_mismatch"
                        )))
    result = calendar.sync_owner_work_item(
        owner_task(), today=datetime.date(2026, 12, 6)
    )
    assert result == {"status": "not_verified",
                      "reason": "calendar_readback_mismatch"}
