"""
calendar.py — Google Calendar Integration Layer (Batch 5)

Two modes:
    1. Google Calendar deep link — opens calendar with pre-filled event (no API)
    2. Google Calendar API — real event creation (requires GOOGLE_CALENDAR_TOKEN)
"""

import logging
import urllib.parse
import hashlib
import json
import urllib.request
import urllib.error
import os
from zoneinfo import ZoneInfo
from dataclasses import dataclass, field
from typing import Optional
import datetime

log = logging.getLogger(__name__)

GOOGLE_CALENDAR_TOKEN = os.getenv("GOOGLE_CALENDAR_TOKEN", "")
GOOGLE_CALENDAR_ID    = os.getenv("GOOGLE_CALENDAR_ID", "primary")

def _service_account_calendar_configured() -> bool:
    """Opt-in: same CRM service account, an explicit owner calendar only.

    The owner must share the existing Google Calendar with this account. Never
    guess an ID or write into a service-account implicit primary calendar.
    """
    target = os.getenv("ASHBEL_CALENDAR_OWNER_ID", "").strip()
    return (
        os.getenv("ASHBEL_CALENDAR_SYNC_ENABLED", "").strip().lower() == "true"
        and bool(target) and target != "primary"
        and bool(os.getenv("ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON"))
    )


def _calendar_authorization() -> tuple[str, str]:
    """Resolve the existing authorized identity without exposing bearer secrets."""
    if GOOGLE_CALENDAR_TOKEN:
        return GOOGLE_CALENDAR_TOKEN, GOOGLE_CALENDAR_ID
    if not _service_account_calendar_configured():
        raise ValueError("calendar_owner_permission_not_configured")

    raw = os.getenv("ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON", "")
    info = json.loads(raw)
    if (info.get("type") != "service_account"
            or info.get("token_uri") != "https://oauth2.googleapis.com/token"):
        raise ValueError("calendar_credentials_invalid")
    from google.oauth2.service_account import Credentials
    from google.auth.transport.requests import Request
    credentials = Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/calendar.events"])
    credentials.refresh(Request())
    if not credentials.token:
        raise ValueError("calendar_authorization_failed")
    return credentials.token, os.getenv("ASHBEL_CALENDAR_OWNER_ID", "").strip()



def read_owner_day(day, *, opener=None):
    """Read the already authorized calendar for the Israel day; no create/update."""
    try:
        date = datetime.date.fromisoformat(day)
        zone = ZoneInfo("Asia/Jerusalem")
        start = datetime.datetime.combine(date, datetime.time.min, tzinfo=zone)
        end = start + datetime.timedelta(days=1)
        bearer, calendar_id = _calendar_authorization()
        base = "https://www.googleapis.com/calendar/v3/calendars/" + urllib.parse.quote(calendar_id, safe="") + "/events"
        open_url = opener or urllib.request.urlopen
        query = {"timeMin":start.isoformat(),"timeMax":end.isoformat(),"singleEvents":"true",
                 "orderBy":"startTime","showDeleted":"false","fields":"nextPageToken,items(id,summary,start,end,status)",
                 "maxResults":"250"}
        events = []
        seen = set()
        pages = set()
        while True:
            req = urllib.request.Request(base+"?"+urllib.parse.urlencode(query),
                                         headers={"Authorization":"Bearer "+bearer,"Accept":"application/json"})
            with open_url(req,timeout=8) as response:
                if response.status != 200:
                    raise ValueError("calendar_read_unavailable")
                raw = response.read(500001)
                if len(raw)>500000:
                    raise ValueError("calendar_read_too_large")
                data=json.loads(raw)
            if not isinstance(data.get("items"),list):
                raise ValueError("calendar_response_unverified")
            for item in data["items"]:
                ident=item.get("id")
                if not ident or ident in seen:
                    raise ValueError("calendar_identity_unverified")
                seen.add(ident)
                if item.get("status")=="cancelled":
                    continue
                first=(item.get("start") or {}).get("dateTime") or (item.get("start") or {}).get("date")
                last=(item.get("end") or {}).get("dateTime") or (item.get("end") or {}).get("date")
                if not first or not last:
                    raise ValueError("calendar_date_unverified")
                events.append({"event_id":ident,"title":str(item.get("summary") or "אירוע ללא כותרת")[:180],
                               "start":first,"end":last,"all_day":"date" in item.get("start",{})})
            page=data.get("nextPageToken")
            if not page:
                break
            if page in pages or len(pages)>=4:
                raise ValueError("calendar_coverage_partial")
            pages.add(page)
            query["pageToken"]=page
        return {"status":"read_ok","date":day,"events":events,"calendar_written":False}
    except urllib.error.HTTPError as exc:
        return {"status":"permission_not_verified" if exc.code in (401,403,404) else "unavailable",
                "date":day,"events":[],"calendar_written":False}
    except Exception:
        return {"status":"unavailable","date":day,"events":[],"calendar_written":False}


@dataclass
class CalendarEvent:
    title:       str
    date:        str                    # ISO: 2026-03-25
    time:        str         = "10:00"  # HH:MM
    duration_min: int        = 60
    attendee_name: str       = ""
    attendee_phone: str      = ""
    notes:       str         = ""
    lead_id:     Optional[str] = None
    task_id:     Optional[str] = None  # stable CRM action identity; never a new event ID on date change


@dataclass
class EventResult:
    success:    bool
    mode:       str             # "api" | "deeplink" | "draft"
    event_id:   Optional[str]  = None
    event_url:  Optional[str]  = None
    deep_link:  Optional[str]  = None
    error:      Optional[str]  = None


def _has_external_attendees(event: dict) -> bool:
    """Google can return the calendar's own attendee on an internal event."""
    return any(not isinstance(attendee, dict) or attendee.get("self") is not True
               for attendee in (event.get("attendees") or []))


def _find_existing_owner_calendar_event(get, base: str,
                                        event: CalendarEvent):
    """Find an already-linked task by private marker, then adopt one legacy event.

    A unique historical event must have the same date, a name contained in the
    title, the canonical CRM document link in its description, and no guests.
    In case of ambiguity BLOCK instead of duplicating or overwriting it.
    """
    private_query = urllib.parse.urlencode({
        "privateExtendedProperty": "asif_crm_task_id=" + event.task_id,
        "maxResults": "20", "showDeleted": "false",
    })
    marked_result = get(base + "?" + private_query)
    marked = marked_result.get("items", [])
    if marked_result.get("nextPageToken"):
        return None, "calendar_existing_identity_ambiguous"
    if len(marked) > 1:
        return None, "calendar_existing_identity_ambiguous"
    if len(marked) == 1:
        return marked[0], None

    name = event.task_id.removeprefix("ASIF:work_queue:").split(" · ")[0].strip()
    if len(name) < 5:
        return None, None
    local_day = datetime.date.fromisoformat(event.date)
    local_start = datetime.datetime.combine(
        local_day, datetime.time.min, ZoneInfo("Asia/Jerusalem"))
    local_end = local_start + datetime.timedelta(days=1)
    query = urllib.parse.urlencode({
        "q": name, "timeMin": local_start.isoformat(),
        "timeMax": local_end.isoformat(), "maxResults": "50",
        "singleEvents": "true", "showDeleted": "false",
    })
    candidate_result = get(base + "?" + query)
    if candidate_result.get("nextPageToken"):
        return None, "calendar_existing_identity_ambiguous"
    candidates = candidate_result.get("items", [])
    # Existing manually created but CRM-linked reminders are not new tasks.
    crm_document = "1Ky38uQqsT1un6HwiDauuiKmgOg398dj7Z2hRkc2PVrU"
    matching = []
    for candidate in candidates:
        if (candidate.get("status") == "cancelled"
                or name not in candidate.get("summary", "")
                or crm_document not in candidate.get("description", "")):
            continue
        start = candidate.get("start") or {}
        if str(start.get("dateTime") or start.get("date") or "")[:10] != event.date:
            continue
        if _has_external_attendees(candidate):
            return None, "calendar_existing_external_attendees"
        prior = (candidate.get("extendedProperties") or {}).get("private") or {}
        if prior.get("asif_crm_task_id") not in (None, event.task_id):
            return None, "calendar_existing_identity_conflict"
        matching.append(candidate)
    if len(matching) > 1:
        return None, "calendar_existing_identity_ambiguous"
    return (matching[0] if matching else None), None


class CalendarService:

    def create_event(self, event: CalendarEvent) -> EventResult:
        if GOOGLE_CALENDAR_TOKEN or _service_account_calendar_configured():
            return self._create_via_api(event)
        return self._create_via_deeplink(event)

    def build_deep_link(self, event: CalendarEvent) -> str:
        """Google Calendar deep link — opens browser with pre-filled event."""
        try:
            date     = datetime.date.fromisoformat(event.date)
            h, m     = map(int, event.time.split(":"))
            start_dt = datetime.datetime(date.year, date.month, date.day, h, m)
            end_dt   = start_dt + datetime.timedelta(minutes=event.duration_min)
            fmt      = "%Y%m%dT%H%M%S"
            dates    = f"{start_dt.strftime(fmt)}/{end_dt.strftime(fmt)}"
        except Exception:
            dates = ""

        details = event.notes or ""
        if event.attendee_phone:
            details += f"\nטלפון: {event.attendee_phone}"

        params = {
            "action":  "TEMPLATE",
            "text":    event.title,
            "details": details.strip(),
            "dates":   dates,
        }
        qs = urllib.parse.urlencode(params)
        return f"https://calendar.google.com/calendar/render?{qs}"

    def prepare_draft(self, event: CalendarEvent) -> dict:
        deep_link = self.build_deep_link(event)
        return {
            "action_type":     "calendar_draft",
            "meeting_title":   event.title,
            "contact_name":    event.attendee_name,
            "meeting_date":    event.date,
            "meeting_time":    event.time,
            "duration_min":    event.duration_min,
            "notes":           event.notes,
            "deep_link":       deep_link,
            "lead_id":         event.lead_id,
            "channel":         "calendar",
            "needs_approval":  True,
            "next_step":       "approve_and_open",
            "api_ready":       bool(GOOGLE_CALENDAR_TOKEN),
            "event_created":   False,
        }

    @staticmethod
    def _stable_event_id(task_id: str) -> str:
        """Google Calendar-compatible base32hex-subset ID bound to CRM task identity."""
        if not isinstance(task_id, str) or not 8 <= len(task_id.strip()) <= 300:
            raise ValueError("missing_stable_crm_task_id")
        return "asif" + hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:40]

    def _create_via_api(self, event: CalendarEvent) -> EventResult:
        """Upsert one event per existing CRM task; verify the provider readback.

        Never create a second event when a task date or title changes. Reuse the
        existing primary calendar, no attendees, one popup, Eucalyptus color.
        This is NOT activated unless the account has a valid Calendar token.
        """
        try:
            event_id = self._stable_event_id(event.task_id)
            date = datetime.date.fromisoformat(event.date)
            h, m = map(int, event.time.split(":"))
            start_dt = datetime.datetime(date.year, date.month, date.day, h, m,
                                         tzinfo=ZoneInfo("Asia/Jerusalem"))
            end_dt = start_dt + datetime.timedelta(minutes=event.duration_min)
            if not (0 <= h <= 23 and 0 <= m <= 59 and 5 <= event.duration_min <= 240):
                raise ValueError("calendar_time_invalid")
        except (ValueError, TypeError) as exc:
            return EventResult(success=False, mode="api", error=type(exc).__name__)

        body = {
            "id": event_id,
            "summary": event.title,
            "description": event.notes,
            "start": {"dateTime": start_dt.isoformat(),
                      "timeZone": "Asia/Jerusalem"},
            "end": {"dateTime": end_dt.isoformat(),
                    "timeZone": "Asia/Jerusalem"},
            "colorId": "2",
            "attendees": [],
            "reminders": {"useDefault": False,
                          "overrides": [{"method": "popup", "minutes": 10}]},
            "extendedProperties": {"private": {"asif_crm_task_id": event.task_id}},
        }
        try:
            bearer, calendar_id = _calendar_authorization()
        except (ValueError, TypeError, KeyError, OSError):
            return EventResult(success=False, mode="api",
                               error="calendar_owner_permission_unverified")
        base = ("https://www.googleapis.com/calendar/v3/calendars/"
                + urllib.parse.quote(calendar_id, safe="") + "/events")
        target = base + "/" + urllib.parse.quote(event_id, safe="")
        headers = {"Authorization": "Bearer " + bearer,
                   "Content-Type": "application/json"}

        def request(url, method="GET", payload=None):
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            with urllib.request.urlopen(req, timeout=15) as response:
                return json.loads(response.read())

        try:
            try:
                existing = request(target)
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise
                existing = None
            # A real owner calendar may already contain reminders created from
            # the same CRM before this application obtained calendar access.
            # Search/adopt by task marker before ever POSTing a new event.
            if existing is None and _service_account_calendar_configured():
                candidate, conflict = _find_existing_owner_calendar_event(
                    request, base, event)
                if conflict:
                    return EventResult(success=False, mode="api", error=conflict)
                if candidate:
                    candidate_id = str(candidate.get("id") or "")
                    if not candidate_id or len(candidate_id) > 300:
                        return EventResult(success=False, mode="api",
                                           error="calendar_candidate_id_invalid")
                    event_id = candidate_id
                    target = base + "/" + urllib.parse.quote(event_id, safe="")
                    existing = candidate
            if existing:
                if _has_external_attendees(existing) or existing.get("status") == "cancelled":
                    return EventResult(success=False, mode="api",
                                       error="calendar_existing_event_not_internal")
                # Do not overwrite events if someone repurposed the same ID.
                if (existing.get("extendedProperties", {}).get("private", {})
                        .get("asif_crm_task_id") not in (None, event.task_id)):
                    return EventResult(success=False, mode="api",
                                       error="calendar_event_identity_mismatch")
                if (event.task_id.startswith("phase2-meeting:")
                        and existing.get("extendedProperties", {}).get("private", {}).get("asif_crm_task_id")!=event.task_id):
                    # Never adopt/update a manually-created or unmarked event
                    # as a separately approved exact customer-agreed meeting.
                    return EventResult(success=False,mode="api",error="calendar_agreement_existing_identity_conflict")
                # The work queue supplies a date, not an agreed hour or a
                # replacement for the owner's calendar history. Apply this
                # protection on every reconciliation, including stable IDs.
                if (event.task_id.startswith("ASIF:work_queue:")
                        or (event_id != body["id"] and not event.task_id.startswith("phase2-meeting:"))):
                    body["summary"] = existing.get("summary") or event.title
                    previous = existing.get("description") or ""
                    body["description"] = (
                        previous + ("\n\n" if previous else "") + event.notes
                        if event.notes and event.notes not in previous else previous
                    )
                    start = existing.get("start") or {}
                    end = existing.get("end") or {}
                    if str(start.get("dateTime") or start.get("date") or "")[:10] == event.date:
                        if not start.get("dateTime") or not end.get("dateTime"):
                            return EventResult(success=False, mode="api",
                                               error="calendar_existing_time_ambiguous")
                        body["start"], body["end"] = start, end
                patch = {key: body[key] for key in
                         ("summary", "description", "start", "end", "colorId", "reminders")
                         if existing.get(key) != body[key]}
                properties = existing.get("extendedProperties") or {}
                private = properties.get("private") or {}
                if private.get("asif_crm_task_id") != event.task_id:
                    patch["extendedProperties"] = {
                        **properties, "private": {
                            **private, "asif_crm_task_id": event.task_id
                        }
                    }
                if patch:
                    request(target, "PATCH", patch)
            else:
                try:
                    request(base, "POST", body)
                except urllib.error.HTTPError as exc:
                    # Race with an identical concurrent event: reconcile by GET.
                    if exc.code != 409:
                        raise
            verified = request(target)
            checks = ("summary", "description", "start", "end",
                      "colorId", "reminders")
            if (any(verified.get(key) != body[key] for key in checks)
                    or verified.get("extendedProperties", {}).get("private", {})
                        .get("asif_crm_task_id") != event.task_id
                    or verified.get("status") == "cancelled"
                    or _has_external_attendees(verified)):
                return EventResult(success=False, mode="api",
                                   error="calendar_readback_mismatch")
            return EventResult(success=True, mode="api", event_id=event_id,
                               event_url=verified.get("htmlLink"))
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError):
            # Do not leak provider bodies or tokens to logs or user.
            log.warning("[Calendar] Sync unavailable, event not verified")
            return EventResult(success=False, mode="api", error="calendar_sync_unverified")

    def _create_via_deeplink(self, event: CalendarEvent) -> EventResult:
        """A prefilled browser link is NOT a saved Calendar event."""
        return EventResult(success=False, mode="deeplink",
                           deep_link=self.build_deep_link(event),
                           error="calendar_draft_not_synchronized")


calendar_service = CalendarService()


def sync_owner_work_item(item: dict, *, today=None) -> dict:
    """Reconcile an existing dated CRM owner task; never manufacture a date.

    Only CRM work-queue items explicitly assigned to the owner are eligible.
    Idempotent task identity survives a row move and avoids calendar duplicates.
    No calendar writes occur without an authenticated, explicitly chosen owner
    calendar. Historical/overdue tasks never silently move into the future.
    """
    if not (GOOGLE_CALENDAR_TOKEN or _service_account_calendar_configured()):
        return {"status": "not_verified", "reason": "calendar_not_connected"}
    if not isinstance(item, dict):
        return {"status": "skipped", "reason": "missing_work_item"}
    owner = str(item.get("owner") or "")
    if not any(name in owner for name in ("עמית", "בעלים", "בעל העסק")):
        return {"status": "skipped", "reason": "not_owner_action"}
    if item.get("disposition") == "completed":
        return {"status": "skipped", "reason": "completed_task_requires_event_reconciliation"}
    subject = str(item.get("subject") or "").strip()
    date = str(item.get("due_date") or "").strip()
    if not subject or not date:
        return {"status": "skipped", "reason": "missing_dated_task"}
    try:
        due = datetime.date.fromisoformat(date)
    except ValueError:
        return {"status": "skipped", "reason": "invalid_dated_task"}
    now_date = today or datetime.datetime.now(ZoneInfo("Asia/Jerusalem")).date()
    if due < now_date:
        return {"status": "skipped", "reason": "overdue_requires_owner_review"}
    action = str(item.get("action") or "").strip()
    original = str((item.get("evidence") or {}).get("range") or "")
    title = "אסיף | " + subject[:180]
    notes = ("מעקב פנימי מתוך ה־CRM של אסיף, לא מועד שהלקוח הסכים לו.\n"
             + "פעולה: " + action[:350] + "\nמקור: " + original[:160])
    event = CalendarEvent(
        title=title, date=date, time="10:00", duration_min=30,
        notes=notes, task_id="ASIF:work_queue:" + subject,
    )
    receipt = calendar_service.create_event(event)
    if receipt.success and receipt.mode == "api" and receipt.event_id:
        return {"status": "verified", "event_id": receipt.event_id}
    return {"status": "not_verified",
            "reason": receipt.error or "calendar_readback_not_verified"}





def reconcile_existing_lead_event(*, lead_id, name, day, workbook, sheet_id,
                                  row_num, linked_id="", linked_status="", allow_write=False):
    """Verify/adopt an existing lead reminder only. Never create or reschedule."""
    import re

    def blocked(reason):
        return {"status": "not_verified", "reason": reason}

    # Only the existing configured calendar identity is used.
    if not (GOOGLE_CALENDAR_TOKEN or _service_account_calendar_configured()):
        return blocked("calendar_not_connected")
    try:
        token, cal_id = _calendar_authorization()
        base = ("https://www.googleapis.com/calendar/v3/calendars/"
                + urllib.parse.quote(cal_id, safe="") + "/events")
        root = "https://docs.google.com/spreadsheets/d/" + workbook + "/edit"
        link = root + f"#gid={sheet_id}&range=A{row_num}:AR{row_num}"
        marker = f"ASIF-CALENDAR-LINK-{lead_id}-{day:%Y%m%d}"
        line = f"מזהה CRM: {lead_id} | רשומה: {link} | {marker}"
        if bool(linked_id) != bool(linked_status) or (linked_status and linked_status.count(marker) != 1):
            return blocked("crm_calendar_link_conflict")
        tz = ZoneInfo("Asia/Jerusalem")
        midnight = datetime.datetime.combine(day, datetime.time.min, tz)
        name_words = name.split()
        if len(name_words) < 2:
            return blocked("lead_name_ambiguous")
        def request(url, method="GET", payload=None, etag=None):
            headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
            if etag:
                headers["If-Match"] = etag
            data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            with urllib.request.urlopen(req, timeout=12) as response:
                return json.loads(response.read())

        def event_day(e):
            try:
                stamp = datetime.datetime.fromisoformat(e["start"]["dateTime"].replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    return None
                return stamp.astimezone(tz).date()
            except (KeyError, ValueError, TypeError):
                return None

        def named(e):
            words = re.findall(r"[\w]+", str(e.get("summary") or ""))
            return all(word in words for word in name_words)

        def candidates():
            # Enumerate the actual day (not a name-only query that can miss
            # reversed names); also look for the exact lead marker outside it.
            query = {"timeMin": midnight.isoformat(),
                     "timeMax": (midnight + datetime.timedelta(days=1)).isoformat(),
                     "singleEvents": "true", "showDeleted": "false", "maxResults": 250}
            same_day = request(base + "?" + urllib.parse.urlencode(query))
            marker_query = {**query, "q": marker,
                            "timeMin": (midnight - datetime.timedelta(days=31)).isoformat(),
                            "timeMax": (midnight + datetime.timedelta(days=32)).isoformat()}
            marked = request(base + "?" + urllib.parse.urlencode(marker_query))
            if same_day.get("nextPageToken") or marked.get("nextPageToken"):
                raise ValueError("calendar_search_incomplete")
            matches = {}
            for e in [*same_day.get("items", []), *marked.get("items", [])]:
                desc = str(e.get("description") or "")
                if e.get("status") != "cancelled" and (
                        marker in desc or (event_day(e) == day and (
                            named(e) or lead_id in desc or link in desc or (linked_id and e.get("id") == linked_id)))):
                    matches[e.get("id")] = e
            return matches

        matches = candidates()
        if len(matches) != 1:
            return blocked("calendar_existing_event_missing" if not matches else "calendar_existing_identity_ambiguous")
        event_id = next(iter(matches))
        if not isinstance(event_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{5,300}", event_id):
            return blocked("calendar_candidate_id_invalid")
        if linked_id and event_id != linked_id:
            return blocked("crm_calendar_link_conflict")
        target = base + "/" + urllib.parse.quote(event_id, safe="")
        existing = request(target)

        def valid(e):
            description = str(e.get("description") or "")
            reminders = e.get("reminders") or {}
            popup = reminders.get("overrides") or []
            # A different CRM marker or row-specific link is never adopted.
            markers = re.findall(r"ASIF-CALENDAR-LINK-[A-Za-z0-9_-]+", description)
            row_links = re.findall(r"range=A\d+:[A-Z]+\d+", description)
            crm_ids = re.findall(r"מזהה CRM:\s*([A-Za-z0-9_-]+)", description)
            try:
                start = datetime.datetime.fromisoformat(e["start"]["dateTime"].replace("Z", "+00:00"))
                end = datetime.datetime.fromisoformat(e["end"]["dateTime"].replace("Z", "+00:00"))
                time_valid = start.tzinfo is not None and end.tzinfo is not None and end > start
            except (KeyError, ValueError, TypeError):
                time_valid = False
            return (e.get("id") == event_id and e.get("status") == "confirmed"
                    and not e.get("recurringEventId") and not e.get("recurrence")
                    and named(e) and root in description and event_day(e) == day
                    and time_valid
                    and all(crm_id == lead_id for crm_id in crm_ids)
                    and not _has_external_attendees(e) and e.get("colorId") == "2"
                    and reminders.get("useDefault") is False and len(popup) == 1
                    and popup[0].get("method") == "popup"
                    and all(m == marker for m in markers)
                    and all(re.fullmatch(rf"range=A{row_num}:[A-Z]+{row_num}", s) for s in row_links)
                    and description.count(marker) <= 1)

        if not valid(existing):
            return blocked("calendar_existing_event_conflict")
        description = existing["description"]
        if linked_id and line not in description.splitlines():
            return blocked("crm_calendar_link_conflict")
        if marker in description and line not in description.splitlines():
            return blocked("calendar_marker_conflict")
        expected = description
        patched = False
        if line not in description.splitlines():
            if not allow_write:
                return blocked("calendar_link_missing_requires_sync")
            if not existing.get("etag"):
                return blocked("calendar_version_unverified")
            expected = description + "\n" + line
            request(target + "?sendUpdates=none", "PATCH",
                    {"description": expected}, existing["etag"])
            patched = True
        verified = request(target)
        keep = ("summary", "start", "end", "colorId", "reminders", "attendees", "extendedProperties")
        if (not valid(verified) or verified.get("description") != expected
                or expected.count(marker) != 1
                or any(verified.get(k) != existing.get(k) for k in keep)
                or set(candidates()) != {event_id}):
            return blocked("calendar_readback_mismatch")
        local_time = datetime.datetime.fromisoformat(verified["start"]["dateTime"].replace("Z", "+00:00")).astimezone(tz)
        return {"status": "verified", "event_id": event_id, "marker": marker,
                "start": local_time.isoformat(), "calendar_written": patched}
    except Exception as exc:
        # Provider errors or missing auth must not become apparent success.
        log.warning("[Calendar] Lead link not verified: %s", type(exc).__name__)
        return blocked("calendar_permission_or_readback_unverified")
