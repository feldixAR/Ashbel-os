"""No-network tests: adopt real owner calendar reminders before creating a duplicate."""
import datetime
import io
import json
import urllib.error
import urllib.parse

from services.integrations import calendar


CRM = "1Ky38uQqsT1un6HwiDauuiKmgOg398dj7Z2hRkc2PVrU"
EXISTING_ID = "dsgsq382q3hevueuq2pm7bacvo"
CAL_ID = "feldix@gmail.com"


def item():
    return calendar.CalendarEvent(
        title="אסיף | מנדל קרסיק · כפר חב״ד",
        date="2026-12-15", time="10:00", duration_min=30,
        notes="עדכון מעקב פנימי מה־CRM",
        task_id="ASIF:work_queue:מנדל קרסיק · כפר חב״ד",
    )


def candidate(event_id=EXISTING_ID):
    return {
        "id": event_id,
        "status": "confirmed",
        "summary": "מעקב מנדל קרסיק — שלד ותיאום פגישת אלומיניום",
        "description": "מעקב פנימי לפי CRM; אין הזמנת לקוח. https://docs.google.com/spreadsheets/d/" + CRM + "/edit",
        "start": {"dateTime": "2026-12-15T09:00:00+02:00", "timeZone": "Asia/Jerusalem"},
        "end": {"dateTime": "2026-12-15T09:30:00+02:00", "timeZone": "Asia/Jerusalem"},
        "attendees": [],
        "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": 10}]},
        "colorId": "2",
    }


class Reply:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self):
        return json.dumps(self.body).encode()


def setup(monkeypatch, matches=None):
    monkeypatch.setattr(calendar, "GOOGLE_CALENDAR_TOKEN", "")
    monkeypatch.setenv("ASHBEL_CALENDAR_SYNC_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_CALENDAR_OWNER_ID", CAL_ID)
    monkeypatch.setenv("ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON", '{"type":"service_account"}')
    monkeypatch.setattr(calendar, "_calendar_authorization",
                        lambda: ("TEST_TOKEN", CAL_ID))
    current = {}
    calls = []
    matches = [candidate()] if matches is None else matches

    def fake_urlopen(request, timeout):
        method = request.get_method()
        url = request.full_url
        calls.append((method, url, request.data))
        path, _, qs = url.partition("?")
        if method == "GET" and path.endswith("/events"):
            params = urllib.parse.parse_qs(qs)
            if "privateExtendedProperty" in params:
                marked = [current] if current else []
                return Reply({"items": marked})
            if "q" in params:
                return Reply({"items": matches})
        if method == "GET" and path.endswith("/events/" + EXISTING_ID):
            if current:
                return Reply(current)
            raise urllib.error.HTTPError(url, 404, "not found", None, None)
        if method == "GET" and "/events/asif" in path:
            raise urllib.error.HTTPError(url, 404, "not found", None, None)
        if method == "PATCH" and path.endswith("/events/" + EXISTING_ID):
            current.update(next((x for x in matches if x.get("id") == EXISTING_ID), candidate()))
            current.update(json.loads(request.data.decode()))
            return Reply(current)
        if method == "POST":
            raise AssertionError("must adopt existing event, never create a second")
        raise AssertionError("unexpected request: %s %s" % (method, url))

    monkeypatch.setattr(calendar.urllib.request, "urlopen", fake_urlopen)
    return calls, current


def test_adopts_existing_mandl_crm_reminder_and_preserves_time(monkeypatch):
    calls, current = setup(monkeypatch)
    receipt = calendar.calendar_service.create_event(item())
    assert receipt.success and receipt.event_id == EXISTING_ID
    assert current["start"]["dateTime"] == "2026-12-15T09:00:00+02:00"
    assert current["colorId"] == "2"
    assert current["extendedProperties"]["private"]["asif_crm_task_id"] == item().task_id
    assert "מעקב פנימי לפי CRM" in current["description"]
    assert "עדכון מעקב פנימי" in current["description"]
    assert len([c for c in calls if c[0] == "PATCH"]) == 1
    assert not [c for c in calls if c[0] == "POST"]
    repeated = calendar.calendar_service.create_event(item())
    assert repeated.success and repeated.event_id == EXISTING_ID
    assert len([c for c in calls if c[0] == "PATCH"]) == 1


def test_ambiguous_same_task_calendar_events_refuse_duplicate_or_patch(monkeypatch):
    calls, _ = setup(monkeypatch, [candidate(), candidate("other-event-id")])
    receipt = calendar.calendar_service.create_event(item())
    assert not receipt.success
    assert receipt.error == "calendar_existing_identity_ambiguous"
    assert not [c for c in calls if c[0] in {"PATCH", "POST"}]


def test_incorrectly_marked_owner_reminder_cannot_be_adopted(monkeypatch):
    original = candidate()
    original["extendedProperties"] = {
        "private": {"asif_crm_task_id": "ASIF:work_queue:unrelated"}
    }
    calls, _ = setup(monkeypatch, [original])
    receipt = calendar.calendar_service.create_event(item())
    assert not receipt.success
    assert receipt.error == "calendar_existing_identity_conflict"
    assert not [c for c in calls if c[0] in {"PATCH", "POST"}]


def test_multiple_private_identity_matches_block_adoption():
    event = item()
    calls = []
    def get(url):
        calls.append(url)
        return {"items": [candidate(), candidate("other")]}
    found, reason = calendar._find_existing_owner_calendar_event(
        get, "https://www.googleapis.com/calendar/v3/calendars/test/events", event
    )
    assert found is None and reason == "calendar_existing_identity_ambiguous"
    assert len(calls) == 1


def test_existing_self_attendee_is_not_external_and_never_replaced(monkeypatch):
    original = candidate()
    original["attendees"] = [{"self": True, "responseStatus": "accepted"}]
    calls, current = setup(monkeypatch, [original])
    result = calendar.calendar_service.create_event(item())
    assert result.success and result.event_id == EXISTING_ID
    assert current["attendees"] == original["attendees"]
    assert not [c for c in calls if c[0] == "POST"]
    patch = next(c for c in calls if c[0] == "PATCH")
    assert "attendees" not in json.loads(patch[2])


def test_legacy_match_with_external_guest_blocks_instead_of_duplicate(monkeypatch):
    original = candidate()
    original["attendees"] = [{"self": True}, {"email": "guest@example.test"}]
    calls, _ = setup(monkeypatch, [original])
    result = calendar.calendar_service.create_event(item())
    assert not result.success and result.error == "calendar_existing_external_attendees"
    assert not [c for c in calls if c[0] in {"PATCH", "POST"}]


def test_incomplete_calendar_search_blocks_without_creating():
    found, reason = calendar._find_existing_owner_calendar_event(
        lambda _: {"items": [candidate()], "nextPageToken": "unread"},
        "https://www.googleapis.com/calendar/v3/calendars/test/events", item())
    assert found is None and reason == "calendar_existing_identity_ambiguous"



def test_existing_stable_work_item_preserves_owner_time_and_complete_history(monkeypatch):
    event = item()
    stable_id = calendar.CalendarService._stable_event_id(event.task_id)
    original = candidate(stable_id)
    original["extendedProperties"] = {
        "private": {"asif_crm_task_id": event.task_id, "other_key": "keep"}
    }
    original["description"] += "\n" + "היסטוריה שאסור למחוק " * 200
    original["start"]["dateTime"] = "2026-12-15T09:30:00+02:00"
    original["end"]["dateTime"] = "2026-12-15T09:45:00+02:00"
    expected = json.loads(json.dumps(original))
    calls = []
    monkeypatch.setattr(calendar, "GOOGLE_CALENDAR_TOKEN", "TEST_TOKEN")
    monkeypatch.setattr(calendar, "_calendar_authorization", lambda: ("TEST_TOKEN", CAL_ID))

    def fake_urlopen(request, timeout):
        assert request.full_url.endswith("/events/" + stable_id)
        method = request.get_method()
        calls.append(method)
        if method == "PATCH":
            patch = json.loads(request.data.decode())
            assert set(patch) == {"description"}
            original.update(patch)
        else:
            assert method == "GET"
        return Reply(original)

    monkeypatch.setattr(calendar.urllib.request, "urlopen", fake_urlopen)
    first = calendar.calendar_service.create_event(event)
    assert first.success and first.event_id == stable_id
    assert original["description"] == expected["description"] + "\n\n" + event.notes
    for key in expected.keys() - {"description"}:
        assert original[key] == expected[key]
    assert calls == ["GET", "PATCH", "GET"]
    assert calendar.calendar_service.create_event(event).success
    assert calls == ["GET", "PATCH", "GET", "GET", "GET"]
