"""Isolated real lead reconciliation with fake Google edges, no production records."""
import copy
import json
import os
import sys
import types
import unittest
from unittest.mock import patch
import urllib.parse

from services.integrations import calendar, lead_writeback

BOOK = "fixture-crm-identifier-12345"
ID = "FIXTURE-LEAD-001"
EVENT = "fixture-event-001"
ROOT = f"https://docs.google.com/spreadsheets/d/{BOOK}/edit"
MARKER = f"ASIF-CALENDAR-LINK-{ID}-20261203"
LINE = f"מזהה CRM: {ID} | רשומה: {ROOT}#gid=123&range=A16:AR16 | {MARKER}"
LEAD = {"id": ID, "name": "משפחת בדיקה", "range": "'לידים'!A16:AE16"}
CTX = {"health": "read_ok", "snapshot_sha256": "fixture", "spreadsheet_id": BOOK,
       "prospect_records": [LEAD], "governing_spec": {"health": "read_ok", "revision": "fixture-v1.14"}}


class Reply:
    def __init__(self, value): self.value = copy.deepcopy(value)
    def __enter__(self): return self
    def __exit__(self, *_): return False
    def read(self): return json.dumps(self.value).encode()
    def json(self): return self.value
    def raise_for_status(self): pass


class LeadCalendarTest(unittest.TestCase):
    def setUp(self):
        self.row = [""] * 44
        self.row[1], self.row[2], self.row[7], self.row[11], self.row[12] = (
            "מעקב", "03/12/2026", LEAD["name"] + "\nא. קשר", "היסטוריה", ID)
        self.event = {"id": EVENT, "status": "confirmed", "etag": '"fixture-version"',
                      "summary": "מעקב בדיקה משפחת", "description": "הערה מקורית\n" + ROOT,
                      "start": {"dateTime": "2026-12-03T09:30:00+02:00"},
                      "end": {"dateTime": "2026-12-03T09:45:00+02:00"},
                      "colorId": "2", "attendees": [{"self": True}],
                      "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": 10}]}}
        self.calls = []
        self.duplicates = False
        self.missing = False
        self.incomplete = False
        owner = self

        class Session:
            def __init__(self, _): pass
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def get(self, url, **kwargs):
                assert BOOK in url
                if "/values/" not in url:
                    return Reply({"sheets": [{"properties": {"sheetId": 123, "title": "לידים"}}]})
                if "AQ1%3AAR1" in url:
                    return Reply({"values": [["מצב אירוע/סנכרון", "מזהה אירוע"]]})
                assert "A16%3AAR16" in url
                return Reply({"values": [owner.row]})
            def post(self, url, **kwargs):
                update = kwargs["json"]["requests"][0]["updateCells"]
                assert update["range"] == {"sheetId": 123, "startRowIndex": 15, "endRowIndex": 16,
                                           "startColumnIndex": 42, "endColumnIndex": 44}
                assert update["fields"] == "userEnteredValue"
                owner.calls.append("sheet_write")
                owner.row[42:44] = [v["userEnteredValue"]["stringValue"] for v in update["rows"][0]["values"]]
                return Reply({})

        mods = {n: types.ModuleType(n) for n in ("google", "google.oauth2", "google.oauth2.service_account",
                                                "google.auth", "google.auth.transport", "google.auth.transport.requests")}
        mods["google.oauth2.service_account"].Credentials = types.SimpleNamespace(
            from_service_account_info=lambda *a, **k: object())
        mods["google.auth.transport.requests"].AuthorizedSession = Session
        self.enterContext(patch.dict(sys.modules, mods))
        self.enterContext(patch.dict(os.environ, {"ASHBEL_CRM_WRITEBACK_ENABLED": "true",
            "ASHBEL_SOURCE_SPREADSHEET_ID": BOOK, "ASHBEL_CRM_WRITEBACK_SERVICE_ACCOUNT_JSON":
            json.dumps({"type": "service_account", "token_uri": "https://oauth2.googleapis.com/token"})}))
        self.enterContext(patch.object(calendar, "GOOGLE_CALENDAR_TOKEN", "fixture"))
        self.enterContext(patch.object(calendar, "_calendar_authorization", lambda: ("fixture-token", "primary")))
        self.enterContext(patch.object(calendar.urllib.request, "urlopen", self.urlopen))

    def urlopen(self, req, timeout):
        parsed = urllib.parse.urlsplit(req.full_url)
        if parsed.path.endswith("/events"):
            items = [] if self.missing else [self.event]
            if self.duplicates:
                items += [{**self.event, "id": "fixture-duplicate"}]
            return Reply({"items": items, **({"nextPageToken": "next"} if self.incomplete else {})})
        assert parsed.path.endswith("/" + EVENT)
        if req.get_method() == "PATCH":
            assert parsed.query == "sendUpdates=none"
            assert req.get_header("If-match") == self.event["etag"]
            data = json.loads(req.data)
            assert list(data) == ["description"]
            self.calls.append("calendar_patch")
            self.event.update(data)
        else:
            assert req.get_method() == "GET"
        return Reply(self.event)

    def run_sync(self, allow=True):
        return lead_writeback.reconcile_owner_lead_calendar(
            LEAD, CTX, source_ref="ashbelos:owner-console", allow_write=allow)

    def test_sync_and_duplicate_replay(self):
        original, event_before = self.row[:], copy.deepcopy(self.event)
        self.assertEqual(self.run_sync(False)["status"], "blocked")
        self.assertEqual(self.calls, [])
        result = self.run_sync()
        self.assertEqual(result["status"], "verified", result)
        self.assertEqual(self.calls, ["calendar_patch", "sheet_write"])
        self.assertEqual(self.row[:42], original[:42])
        self.assertEqual(self.row[43], EVENT)
        self.assertEqual(self.event["description"], event_before["description"] + "\n" + LINE)
        self.assertEqual({k: v for k,v in self.event.items() if k != "description"},
                         {k: v for k,v in event_before.items() if k != "description"})
        self.assertEqual(self.run_sync()["status"], "verified")
        self.assertEqual(self.run_sync(False)["status"], "verified")
        self.assertEqual(self.calls, ["calendar_patch", "sheet_write"])

    def test_existing_link_preserved_verbatim(self):
        self.event["description"] += "\n" + LINE
        self.row[42:44] = ["אומת 15.12.2026 — אירוע קיים 03.12 09:30 מקושר ללא כפל; לא תועדה תוצאה | " + MARKER, EVENT]
        old = self.row[:]
        self.assertEqual(self.run_sync()["status"], "verified")
        self.assertEqual(self.row, old)
        self.assertEqual(self.calls, [])

    def test_missing_duplicate_conflict_and_unavailable_block(self):
        self.missing = True
        self.assertEqual(self.run_sync()["reason"], "calendar_existing_event_missing")
        self.missing = False
        self.duplicates = True
        self.assertEqual(self.run_sync()["reason"], "calendar_existing_identity_ambiguous")
        self.duplicates = False
        self.event["attendees"].append({"email": "fixture@example.test"})
        self.assertEqual(self.run_sync()["reason"], "calendar_existing_event_conflict")
        self.event["attendees"].pop()
        self.incomplete = True
        self.assertEqual(self.run_sync()["status"], "blocked")
        self.incomplete = False
        with patch.object(calendar, "GOOGLE_CALENDAR_TOKEN", ""), patch.object(calendar, "_service_account_calendar_configured", return_value=False):
            self.assertEqual(self.run_sync()["reason"], "calendar_not_connected")
        self.assertEqual(self.calls, [])

    def test_conflicting_crm_and_disabled_write(self):
        self.row[42:44] = ["wrong", "another-event"]
        self.assertEqual(self.run_sync()["reason"], "crm_calendar_link_conflict")
        self.row[42:44] = ["", ""]
        with patch.dict(os.environ, {"ASHBEL_CRM_WRITEBACK_ENABLED": "false"}):
            self.assertEqual(self.run_sync()["reason"], "crm_writeback_disabled")
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
