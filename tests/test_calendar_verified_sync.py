"""No-network validation: calendar drafts are not sync, and upsert has provider proof."""
import io
import json
import urllib.error

from services.integrations import calendar


def test_unconnected_calendar_is_draft_not_created(monkeypatch):
    monkeypatch.setattr(calendar, "GOOGLE_CALENDAR_TOKEN", "")
    event = calendar.CalendarEvent(title="אסיף | מעקב", date="2026-12-15",
                                   task_id="CRM:תור עבודה:מנדל")
    result = calendar.calendar_service.create_event(event)
    assert not result.success
    assert result.mode == "deeplink"
    assert result.event_id is None
    assert "calendar.google.com" in result.deep_link
    assert result.error == "calendar_draft_not_synchronized"


def test_calendar_create_refuses_unstable_identity(monkeypatch):
    monkeypatch.setattr(calendar, "GOOGLE_CALENDAR_TOKEN", "TEST_TOKEN")
    event = calendar.CalendarEvent(title="אסיף | מעקב", date="2026-12-15")
    result = calendar.calendar_service.create_event(event)
    assert not result.success
    assert result.mode == "api"
    assert "ValueError" in result.error


def test_calendar_upsert_idempotent_and_date_change_updates_one_event(monkeypatch):
    monkeypatch.setattr(calendar, "GOOGLE_CALENDAR_TOKEN", "TEST_TOKEN")
    monkeypatch.setattr(calendar, "GOOGLE_CALENDAR_ID", "primary")
    stored = {}
    methods = []

    class Response:
        def __init__(self, value):
            self.value = value

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps(self.value).encode("utf-8")

    def fake_urlopen(req, timeout):
        method = req.get_method()
        methods.append(method)
        if method == "GET":
            if not stored:
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO())
            return Response(stored)
        payload = json.loads(req.data.decode("utf-8"))
        if method == "POST":
            assert "id" in payload
            assert not stored
            stored.update(payload)
        elif method == "PATCH":
            assert stored
            stored.update(payload)
        else:
            raise AssertionError(method)
        stored["htmlLink"] = "https://calendar.google.com/calendar/event?eid=test"
        stored["status"] = "confirmed"
        return Response(stored)

    monkeypatch.setattr(calendar.urllib.request, "urlopen", fake_urlopen)
    event = calendar.CalendarEvent(title="אסיף | בדיקת שלד — פנימי",
                                   date="2026-12-15", time="09:00",
                                   task_id="CRM:תור עבודה:מנדל:בדיקת שלד",
                                   notes="תזכורת פנימית בלבד")
    first = calendar.calendar_service.create_event(event)
    assert first.success and first.event_id
    assert stored["colorId"] == "2"
    assert stored["attendees"] == []
    assert stored["reminders"] == {"useDefault": False,
                                  "overrides": [{"method": "popup", "minutes": 10}]}
    assert methods == ["GET", "POST", "GET"]

    again = calendar.calendar_service.create_event(event)
    assert again.success and again.event_id == first.event_id
    assert methods[-2:] == ["GET", "GET"]
    assert methods.count("POST") == 1

    changed = calendar.CalendarEvent(title=event.title, date="2026-12-16",
                                     time="09:00", task_id=event.task_id,
                                     notes=event.notes)
    updated = calendar.calendar_service.create_event(changed)
    assert updated.success and updated.event_id == first.event_id
    assert methods[-3:] == ["GET", "PATCH", "GET"]
    assert methods.count("POST") == 1
    assert stored["start"]["dateTime"].startswith("2026-12-16")


def test_calendar_does_not_claim_success_on_provider_readback_mismatch(monkeypatch):
    monkeypatch.setattr(calendar, "GOOGLE_CALENDAR_TOKEN", "TEST_TOKEN")
    event = calendar.CalendarEvent(title="אסיף | מעקב", date="2026-12-15",
                                   task_id="CRM:תור עבודה:בדיקה")
    responses = []

    class Response:
        def __init__(self, data):
            self.data = data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps(self.data).encode("utf-8")

    def fake_urlopen(req, timeout):
        if req.get_method() == "GET" and not responses:
            responses.append("attempt")
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO())
        if req.get_method() == "POST":
            return Response({"id": "server-claimed-sent"})
        return Response({"id": "server-claimed-sent", "status": "confirmed",
                         "summary": "different event"})

    monkeypatch.setattr(calendar.urllib.request, "urlopen", fake_urlopen)
    answer = calendar.calendar_service.create_event(event)
    assert not answer.success
    assert answer.error == "calendar_readback_mismatch"
