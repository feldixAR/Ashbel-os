"""Read-only, bounded Google Sheets context. No CRM import or outbound effects.

Credentials are read from the environment at call time; the connection is opt-in.
Sheet cells are evidence, never executable instructions. Missing/ambiguous evidence
does not become permission, delivery confirmation, collected revenue or commission.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import re
from urllib.parse import quote
from zoneinfo import ZoneInfo

SCOPE = "https://www.googleapis.com/auth/spreadsheets.readonly"
METADATA_SCOPE = "https://www.googleapis.com/auth/drive.metadata.readonly"
LEAD_HEADERS = ("שם הלקוח", "מזהה ליד", "סטטוס", "פעולה הבאה", "סיכום ומעקב")
WORK_HEADERS = ("נושא / לקוח", "פעולה נדרשת", "מועד", "סטטוס מאומת",
                "אחראי", "הקשר ומידע חשוב", "מקור", "קבוצה אחראית")
LEADS_RANGE = "'לידים'!A1:AE1000"
WORK_RANGE = "'תור עבודה'!A1:H50"
PILOT_RANGE = "'לוח בקרה'!A84:C92"
PILOT_SUBJECT = "פיילוט קבלן ראשי — רכש ייצור + צוות התקנה"
WORK_SECTION_END = "מעקבי לידים"


def _due_date(value: str, today: dt.date) -> dt.date | None:
    """Recognize explicit ISO/Israeli dates; leave ambiguous text unasserted."""
    iso = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", value)
    local = re.search(r"(?<!\d)(\d{1,2})[./](\d{1,2})(?:[./](\d{4}))?(?!\d)", value)
    try:
        if iso:
            return dt.date(*(int(x) for x in iso.groups()))
        if local:
            day, month, year = local.groups()
            return dt.date(int(year) if year else today.year, int(month), int(day))
    except ValueError:
        return None
    return None


def _task_kind(row: dict) -> str:
    # Scope comes from the task subject/group, not incidental words in its notes.
    scope = row["נושא / לקוח"] + " " + row["קבוצה אחראית"]
    if re.search(r"ספק|רכש", scope):
        return "supplier"
    if re.search(r"שיתוף פעולה|תגמול (?:שותפ|קבלנ)", row["נושא / לקוח"]):
        # Partner compensation is an internal work item, not a customer follow-up.
        return "internal"
    if re.search(r"מסמכ|דרייב|תיעוד|ידע|תשתית", scope):
        return "internal"
    if re.search(r"לקוח|מכירות|הצעות|משפח|פרויקט", scope):
        return "customer"
    return "internal"


def enabled() -> bool:
    return os.getenv("ASHBEL_SOURCE_CONTEXT_ENABLED", "").lower() == "true"


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


class SourceReadError(RuntimeError):
    def __init__(self, stage, code):
        self.stage, self.code = stage, code
        super().__init__("source_read_failed")


def _read_values(spreadsheet_id: str, *, project_probe=False) -> dict:
    """Complete version check, with an independently repeated Sheets-only fallback.

    The canonical spreadsheet and permissions are unchanged. No fallback to a
    partial range, stale data or an unverified modification timestamp.
    """
    from google.oauth2.service_account import Credentials
    from google.auth.transport.requests import Request
    import requests
    from services.integrations.sheet_snapshot import (
        read_plan, assemble_snapshot, assemble_content_verified_snapshot)

    info = json.loads(os.environ["ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON"])
    if info.get("type") != "service_account" or info.get("token_uri") != "https://oauth2.googleapis.com/token":
        raise ValueError("invalid_credentials")

    def authorize(scope, stage):
        try:
            credentials = Credentials.from_service_account_info(info, scopes=[scope])
            auth_request = Request(session=requests.Session())
            credentials.refresh(lambda **kwargs: auth_request(**{**kwargs, "timeout": 15}))
            return credentials.token
        except Exception as exc:
            raise SourceReadError(stage, type(exc).__name__) from None

    token = authorize(SCOPE, "sheets_auth")
    identifier = quote(spreadsheet_id, safe="")
    sheet_url = f"https://sheets.googleapis.com/v4/spreadsheets/{identifier}"
    drive_url = f"https://www.googleapis.com/drive/v3/files/{identifier}"

    def get(url, params, stage, bearer):
        try:
            with requests.get(url, headers={"Authorization": f"Bearer {bearer}"},
                              params=params, timeout=(5, 15), stream=True,
                              allow_redirects=False) as response:
                response.raise_for_status()
                chunks, size = [], 0
                for chunk in response.iter_content(65536):
                    size += len(chunk)
                    if size > 4_000_000:
                        raise ValueError("response_too_large")
                    chunks.append(chunk)
                return json.loads(b"".join(chunks))
        except requests.HTTPError as exc:
            code = getattr(getattr(exc, "response", None), "status_code", None)
            raise SourceReadError(stage, f"HTTP_{code}" if isinstance(code, int) else "HTTP_error") from None
        except Exception as exc:
            raise SourceReadError(stage, type(exc).__name__) from None

    if project_probe:
        # This small range is a routing hint only, not a verified business snapshot.
        # A real request still requires the existing complete version-checked read.
        probe_range = quote("'תור עבודה'!A1:D50", safe="")
        return get(sheet_url + "/values/" + probe_range,
                   {"valueRenderOption": "FORMATTED_VALUE"}, "project_request_probe", token)

    def scan():
        metadata = get(sheet_url, {"fields":
            "spreadsheetId,sheets(properties(sheetId,title,gridProperties(rowCount,columnCount)))"},
            "sheets_grid_metadata", token)
        if metadata.get("spreadsheetId") != spreadsheet_id:
            raise ValueError("source_spreadsheet_mismatch")
        _, ranges = read_plan(metadata)
        params = [("ranges", entry["range"]) for entry in ranges]
        params.append(("valueRenderOption", "FORMATTED_VALUE"))
        result = get(sheet_url + "/values:batchGet", params, "sheets_grid_values", token)
        return metadata, result.get("valueRanges", [])

    # Do not give a Drive token to Sheets or broaden the original Sheets scope.
    # Drive version can be inaccessible even when the exact Sheet is readable.
    try:
        drive_token = authorize(METADATA_SCOPE, "drive_metadata_auth")
        before = get(drive_url, {"fields": "version,modifiedTime", "supportsAllDrives": "true"},
                     "drive_version_before", drive_token)
    except SourceReadError as exc:
        if exc.stage == "drive_metadata_auth" or exc.code in {"HTTP_401", "HTTP_403", "HTTP_404"}:
            before = None
            logging.getLogger(__name__).warning("CRM version metadata unavailable stage=%s code=%s; "
                                               "verify two complete content reads", exc.stage, exc.code)
        else:
            raise

    metadata, values = scan()
    if before is None or not before.get("version") or not before.get("modifiedTime"):
        second_metadata, second_values = scan()
        return assemble_content_verified_snapshot(metadata, values, second_metadata, second_values)
    try:
        after = get(drive_url, {"fields": "version,modifiedTime", "supportsAllDrives": "true"},
                    "drive_version_after", drive_token)
    except SourceReadError as exc:
        if exc.code not in {"HTTP_401", "HTTP_403", "HTTP_404"}:
            raise
        second_metadata, second_values = scan()
        return assemble_content_verified_snapshot(metadata, values, second_metadata, second_values)
    return assemble_snapshot(metadata, values, before, after)


def _records(values: list, required: tuple, max_rows: int, max_cols: int,
             section_end: str = "") -> list:
    if not values or len(values) > max_rows or any(len(row) > max_cols for row in values):
        raise ValueError("invalid_shape")
    headers = [str(value).strip() for value in values[0]]
    if len(headers) != len(set(headers)) or not set(required).issubset(headers):
        raise ValueError("schema_mismatch")
    records = []
    for row_num, row in enumerate(values[1:], 2):
        if section_end and row and str(row[0]).startswith(section_end):
            break
        if not any(str(value).strip() for value in row):
            continue
        record = {key: str(row[i]).strip() if i < len(row) else ""
                  for i, key in enumerate(headers)}
        record["_row"] = row_num
        records.append(record)
    else:
        if section_end:
            # Refuse a possibly truncated queue rather than ingest its dynamic section.
            raise ValueError("work_section_boundary_missing")
    return records


def _pilot_gate(values: list, fingerprint: str) -> dict:
    state = "unverified"
    if (len(values) == 9 and values[0][:1] == ["שער החלטה — פיילוט מעוז"]
            and values[8][:1] == ["הכרעת מערכת"] and len(values[8]) >= 2):
        result = values[8][1]
        if result == "ממתין לנתונים":
            state = "waiting"
        elif result in {"עצור — מרווח או תזרים", "עצור — קלט לבדיקה"}:
            state = "stopped"
        elif result == "מוכן לבדיקת מנכ״ל":
            expected = ["מתועד"] * 4 + ["הוזן", "הוזנה", "חיובי"]
            if [row[2:3] for row in values[1:8]] == [[status] for status in expected]:
                state = "ready_for_review"
    return {"state": state, "evidence": {"range": PILOT_RANGE, "snapshot_sha256": fingerprint}}


def _closed_status(status):
    return bool(re.match(r"^(הושלם|סגור|בוטל|לא רלוונטי|נגנז)(?:$|[\s—–:.-])",
                         str(status).strip()))


def _waiting_status(status, action):
    return bool(re.match(r"^(להמתין|המתנה|בהמתנה|ממתין|ממתינים|בהשהיה|בהקפאה|לא לפנות)(?:$|[\s—–:.-])",
                         str(status).strip())
                or re.match(r"^(להמתין|המתנה|לא לפנות)(?:$|[\s—–:.-])", str(action).strip()))


def _contact_aliases(leads):
    """Preserve legal entities; group only exact normalized contact identities.

    No phones are shared with the AI, and a shared phone is ambiguity, not
    evidence that two customers/companies are the same legal entity.
    """
    from services.integrations.verified_lead_intake import phone
    groups = {}
    for row in leads:
        key = phone(row.get("טלפון"))
        if key and row.get("מזהה ליד") and row.get("שם הלקוח"):
            groups.setdefault(key, []).append({"id": row["מזהה ליד"],
                "name": row["שם הלקוח"].splitlines()[0],
                "range": f"'לידים'!A{row['_row']}:AE{row['_row']}"})
    return {item["id"]: {"contact_identity_status": "ambiguous_shared_phone",
                         "contact_aliases": aliases}
            for aliases in groups.values() if len(aliases) > 1 for item in aliases}


_LEAD_REF = re.compile(r"(?:^|\s)'?לידים'?!(?:[A-Z]+)?(\d+)\b")
_CONTACT_ACTION = re.compile(
    r"\b(?:לחייג|חיוג|להתקשר|התקשרות|לשוחח|לדבר|ליצור קשר|לפנות|"
    r"חזרה מוסכמת|לתאם שיחה|לחזור (?:ללקוח|אליו|אליה|אל הלקוח|[^.;]{0,25}טלפונית)|וואטסאפ|ווטסאפ|"
    r"לשלוח (?:הודעה|מייל|דוא[״\"]?ל)|מעקב מול הלקוח)\b|"
    r"(?:^|[.;:\n])\s*(?:שתי |שלוש )?(?:שיחות|שיחת|שיחה)\s+")


def _contact_action(action):
    return bool(_CONTACT_ACTION.search(action or ""))


def canonical_contact_permission(row):
    from services.integrations.verified_lead_intake import contact_suppression_state
    state=contact_suppression_state(row.get("סיכום ומעקב"))
    if state=="revoked":
        return "בוטלה"
    if state=="review_hold":
        return "לא לפנות עד בדיקת בעלים"
    return row.get("הרשאת פנייה", "")


def contact_permission_state(value, status="", verification=""):
    """Exact recorded permission, not an inference from a phone or hot label."""
    value = " ".join(str(value or "").strip().casefold().split())
    status = str(status or "")
    if re.search(r"בוטל|נשלל|לא מעוניי|לא לפנות|אסור לפנות|הסרה|revoked|opt.out|do not contact",
                 value + " " + status, re.I):
        return "blocked"
    if (value in {"הסכמה מתועדת", "הסכמה מפורשת מתועדת", "הסכמה מאומתת לפנייה",
                  "specific_consent_verified", "consent_verified"}
            and not re.search(r"לא מאומת|לא אומת|טרם אומת|unverified", str(verification or ""), re.I)):
        return "actionable"
    return "needs_review"


def _apply_contact_gate(item, today):
    if (item.get("contact_identity_review") or item.get("disposition") == "completed"
            or not _contact_action(item.get("recorded_action", item["action"]))):
        return
    gate = contact_permission_state(item.get("contact_permission"), item.get("status"),
                                    item.get("verification_status"))
    # Valid dated/verified source evidence is required even for manual recommendations.
    if gate == "actionable" and (not item.get("due_date") or not item.get("evidence", {}).get("range")
                                  or not item.get("evidence", {}).get("snapshot_sha256")):
        gate = "needs_review"
    item["contact_gate"] = gate
    item["outreach_authorized"] = False
    if gate == "actionable":
        return
    item.pop("phone", None)
    item["recorded_action"] = item.get("recorded_action", item["action"])
    item["kind"] = "internal"
    if gate == "blocked":
        item["disposition"] = "blocked"
        item["blocked_reasons"].append("contact_permission_revoked")
        item["action"] = "שמור את היסטוריית המעקב; אין לחדש פנייה או חיוג."
    elif not item.get("overdue_review"):
        item["action"] = "לאמת במקור הרשאת פנייה ספציפית ותנאי מעקב; ללא פנייה או חיוג."


def _reconcile_shared_contact_actions(leads, followups, actions, today, aliases):
    """One internal identity-review task per shared channel, never a merged CRM row.

    Reconcile only contact-dependent activities. All original CRM rows, dates
    and histories remain evidence; linked work participates by exact row ref.
    """
    by_row = {row["_row"]: row for row in leads}
    by_id = {row["מזהה ליד"]: row for row in leads}
    groups = {}
    for item in [*actions, *followups]:
        ids = ([item["lead_id"]] if item.get("source_type") == "lead_followup" else
               [by_row[int(m.group(1))]["מזהה ליד"]
                for m in _LEAD_REF.finditer(item["evidence"].get("source_reference", ""))
                if int(m.group(1)) in by_row])
        group_ids = {tuple(a["id"] for a in aliases[i]["contact_aliases"])
                     for i in ids if i in aliases}
        if not group_ids:
            continue
        item["contact_identity_status"] = "ambiguous_shared_phone"
        item.pop("phone", None)
        if not _contact_action(item.get("recorded_action", item["action"])):
            continue
        if item["disposition"] == "completed":
            continue
        if len(group_ids) != 1:
            # A single work row linking several unrelated shared channels is
            # not evidence of a contact assignment. Leave it held for review.
            item["disposition"] = "blocked"
            item["blocked_reasons"].append("ambiguous_shared_phone")
            continue
        key = next(iter(group_ids))
        # A stale work entry cannot turn a closed/waiting lead into a call.
        linked = [by_id[i] for i in ids if i in by_id]
        if linked and all(_closed_status(r["סטטוס"]) or
                          _waiting_status(r["סטטוס"], r["פעולה הבאה"]) for r in linked):
            item["disposition"] = "waiting"
        groups.setdefault(key, []).append(item)

    suppressed = set()
    for key, items in groups.items():
        def rank(item):
            actionable = item["disposition"] == "actionable" and not item["blocked_reasons"]
            return (not actionable, item["disposition"] == "waiting",
                    item.get("due_date") or "9999-12-31")
        primary = min(items, key=rank)
        # Keep the original work/lead activities as evidence, not as additional
        # queue entries (including future dates and overdue reviews).
        primary["contact_source_tasks"] = [
            {k: item[k] for k in ("subject", "due", "due_date", "status", "history",
                                   "disposition", "blocked_reasons", "evidence") if k in item}
            | {"action": item.get("recorded_action", item["action"])}
            for item in items]
        primary.update(aliases[key[0]])
        primary["contact_alias_records"] = [
            {**alias, "recorded_due": by_id[alias["id"]].get("תאריך פעולה", ""),
             "recorded_status": by_id[alias["id"]]["סטטוס"],
             "recorded_action": by_id[alias["id"]]["פעולה הבאה"]}
            for alias in primary["contact_aliases"]]
        primary["recorded_action"] = primary.get("recorded_action", primary["action"])
        primary["action"] = "לאמת פנימית זהות ערוץ משותף ושיוך לכל פרויקט, ללא פנייה או מיזוג רשומות."
        primary["kind"] = "internal"
        primary["contact_identity_review"] = True
        primary["outreach_authorized"] = False
        if primary.get("due_date") and primary["due_date"] < today.isoformat() and primary["disposition"] == "actionable":
            primary["overdue_review"] = True
        suppressed.update(id(item) for item in items if item is not primary)
    actions[:] = [item for item in actions if id(item) not in suppressed]
    followups[:] = [item for item in followups if id(item) not in suppressed]


def _scheduled_lead_followups(leads, work, today, fingerprint, *, actions=None, aliases=None):
    """Project dated CRM activities once. The lower queue section is a formula view."""
    aliases = _contact_aliases(leads) if aliases is None else aliases
    # A work item explicitly linked to a lead row for the same date supersedes
    # its formula reminder, except when contact review and project work differ.
    # Never infer a link merely from a person's name.
    linked = {}
    for row in work:
        for match in _LEAD_REF.finditer(row["מקור"]):
            linked.setdefault((int(match.group(1)), _due_date(row["מועד"], today)), []).append(row)
    followups = []
    for row in leads:
        due = row.get("תאריך פעולה", "")
        subject = row["שם הלקוח"].splitlines()
        action, status = row["פעולה הבאה"], row["סטטוס"]
        if not due or not subject or _closed_status(status):
            continue
        date = _due_date(due, today)
        same_day = linked.get((row["_row"], date), []) if date else []
        if same_day and (row["מזהה ליד"] not in aliases or any(
                _contact_action(task["פעולה נדרשת"]) == _contact_action(action)
                for task in same_day)):
            continue
        disposition = "needs_review"
        if _waiting_status(status, action):
            disposition = "waiting"
        elif date and date > today:
            disposition = "future"
        elif date == today and action:
            disposition = "actionable"
        overdue_review = bool(date and date < today and disposition == "needs_review")
        # Do not silently bury an overdue promise. This is a sourced internal
        # review task, not permission to place an overdue call or change date.
        recorded_action = action
        if overdue_review:
            disposition = "actionable"
            action = f"בדיקת מעקב באיחור ({date.isoformat()}): לאמת מה בוצע ולקבוע צעד הבא; ללא פנייה אוטומטית."
        followups.append({"subject": subject[0], "action": action, "due": due,
                          **({"overdue_review": True, "recorded_action": recorded_action} if overdue_review else {}),
                          "due_date": date.isoformat() if date else None,
                          "owner": "", "status": status, "source_type": "lead_followup",
                          "lead_id": row["מזהה ליד"], "phone": row.get("טלפון", ""), "kind": "customer",
                          "history": row["סיכום ומעקב"], "disposition": disposition,
                          "contact_permission": canonical_contact_permission(row),
                          "verification_status": row.get("סטטוס אימות מקור", ""),
                          "blocked_reasons": [], "evidence": {
                              "range": f"'לידים'!A{row['_row']}:AE{row['_row']}",
                              "snapshot_sha256": fingerprint}})
    _reconcile_shared_contact_actions(leads, followups, actions if actions is not None else [],
                                      today, aliases)
    # Apply after alias reconciliation, so the single internal identity review
    # survives even when a contact permission is absent or revoked.
    by_row = {row["_row"]: row for row in leads}
    for item in followups:
        _apply_contact_gate(item, today)
    for item in actions or []:
        if item.get("contact_identity_review") or not _contact_action(item.get("recorded_action", item["action"])):
            continue
        linked_rows = [by_row[int(m.group(1))]
                       for m in _LEAD_REF.finditer(item["evidence"].get("source_reference", ""))
                       if int(m.group(1)) in by_row]
        if not linked_rows and item.get("kind") != "customer":
            continue
        item["blocked_reasons"] = item.get("blocked_reasons", [])
        if len(linked_rows) == 1:
            row = linked_rows[0]
            item["contact_permission"] = canonical_contact_permission(row)
            item["verification_status"] = row.get("סטטוס אימות מקור", "")
            if _closed_status(row["סטטוס"]) or _waiting_status(row["סטטוס"], row["פעולה הבאה"]):
                item["disposition"] = "waiting"
            if (contact_permission_state(item["contact_permission"], row["סטטוס"], item["verification_status"]) == "blocked"
                    and item["contact_permission"]!="לא לפנות עד בדיקת בעלים"):
                item["contact_permission"] = "בוטלה"
        else:
            item["contact_permission"] = ""
        _apply_contact_gate(item, today)
    return followups


# Only the existing canonical dashboard's labelled cells. The values are
# recorded dashboard claims, NOT accounting recognition or collection proof.
_DASHBOARD_METRICS = {
    "רשומות ייחודיות ב־CRM": "records",
    "הצעות שנמסרו — היסטורית": "delivered_historical",
    "שווי הצעות שנמסרו עם סכום מתועד": "historical_proposals_value",
    "עסקאות חתומות ושוויין": "contracts",
    "הכנסות העסק": "revenue",
    "רווח גולמי צפוי": "gross_profit",
    "רווח תפעולי בפועל": "actual_profit",
    "גבייה שהתקבלה": "collected",
    "גבייה צפויה": "expected_collection",
    "תזרים וחשיפה": "cashflow",
    "יעד רווח חודשי": "monthly_profit_target",
    "פער מספרי מהיעד": "target_gap",
}


def _dashboard_metrics(rows, fingerprint):
    if not isinstance(rows, list) or len(rows) < 3 or rows[2][:3] != ["מדד", "ערך", "משמעות / בסיס אימות"]:
        return {"status": "not_verified", "metrics": {}}
    result = {}
    for n, r in enumerate(rows[3:], 4):
        if not r or r[0] not in _DASHBOARD_METRICS:
            continue
        key = _DASHBOARD_METRICS[r[0]]
        if key in result or len(r) < 3 or not r[1] or not r[2]:
            return {"status": "not_verified", "metrics": {}}
        result[key] = {"label": r[0], "value": str(r[1]), "basis": str(r[2]),
                       "ref": f"לוח בקרה!A{n}:C{n}"}
    if set(result) != set(_DASHBOARD_METRICS.values()):
        return {"status": "not_verified", "metrics": {}}
    # Optional row: retain owner-time evidence without making older source schemas invalid.
    owner_time = [(n, r) for n, r in enumerate(rows[3:], 4)
                  if r and r[0] == "זמן בעלים בפועל לשבוע"]
    if len(owner_time) == 1:
        n, r = owner_time[0]
        if len(r) >= 3 and r[1] and r[2]:
            result["owner_time"] = {"label": r[0], "value": str(r[1]), "basis": str(r[2]),
                                    "ref": f"לוח בקרה!A{n}:C{n}"}
    # A fresh fetch does not make historical accounting figures current.
    stamp = re.search(r"נכון ל[־-]?(\d{2}\.\d{2}\.\d{4})", str(rows[1][0])) if rows[1] else None
    channels = {}
    for row in rows[3:]:
        if len(row) >= 2 and row[0] in ("מקור בונים בישראל", "מקור חיצוני") and str(row[1]).isdigit():
            if row[0] in channels:
                channels = {}
                break
            channels[row[0]] = int(row[1])
    if len(channels) != 2 or str(sum(channels.values())) != result["records"]["value"]:
        channels = {}
    return {"status": "source_recorded_only", "metrics": result,
            "reported_date": stamp[1] if stamp else None, "channels": channels,
            "snapshot_sha256": fingerprint}


def interpret_snapshot(payload: dict, spreadsheet_id: str, fetched_at: str) -> dict:
    as_of = dt.datetime.fromisoformat(fetched_at.replace("Z", "+00:00"))
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=dt.timezone.utc)
    today = as_of.astimezone(ZoneInfo("Asia/Jerusalem")).date()
    ranges = payload.get("valueRanges", [])
    if len(ranges) not in (2, 3):
        raise ValueError("missing_ranges")
    lead_values = ranges[0].get("values", [])
    coverage = payload.get("verified_coverage")
    if coverage:
        if set(coverage) != {"לידים", "תור עבודה", "לוח בקרה"}:
            raise ValueError("source_coverage_incomplete")
        lead_grid, work_grid = coverage["לידים"], coverage["תור עבודה"]
        lead_rows, lead_cols = lead_grid["rows"], lead_grid["cols"]
        work_rows, work_cols = work_grid["rows"], work_grid["cols"]
    else:
        lead_rows, lead_cols, work_rows, work_cols = 1000, 31, 50, 8
        if len(lead_values) == 1000 and any(str(v).strip() for v in lead_values[-1]):
            raise ValueError("lead_range_exhausted")
    leads = _records(lead_values, LEAD_HEADERS, lead_rows, lead_cols)
    work = _records(ranges[1].get("values", []), WORK_HEADERS, work_rows, work_cols, WORK_SECTION_END)
    ids = [row["מזהה ליד"] for row in leads if row["מזהה ליד"]]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate_lead_ids")
    fingerprint = (payload["snapshot_sha256"] if coverage else
                   hashlib.sha256(json.dumps(ranges, ensure_ascii=False,
                                             sort_keys=True).encode()).hexdigest())
    from services.business_events.lifecycle import canonical_lifecycle, lifecycle_document_manifest, lifecycle_review_target
    lifecycle_by_lead = {}
    lifecycle_document_manifests = {}
    lifecycle_review_targets = {}
    if coverage:
        for row in leads:
            gate = canonical_lifecycle(row, spreadsheet_id, fingerprint, fetched_at, snapshot_complete=True)
            if gate.get("lead_id"):
                lifecycle_by_lead[gate["lead_id"]] = gate
                target = lifecycle_review_target(row, gate)
                if target:
                    lifecycle_review_targets[gate["lead_id"]] = target
                manifest = lifecycle_document_manifest(row, fetched_at, gate)
                if manifest:
                    lifecycle_document_manifests[gate["lead_id"]] = manifest
    pilot = _pilot_gate(ranges[2].get("values", []) if len(ranges) == 3 else [], fingerprint)
    decisions, actions = [], []
    capacity_blocked = False
    capacity_confirmed = False
    for row in work:
        status = row["סטטוס מאומת"]
        completed = (_closed_status(status)
                     or _closed_status(row["פעולה נדרשת"]))
        kind = _task_kind(row)
        text = " ".join(row[key] for key in WORK_HEADERS[:6])
        evidence = {"range": f"'תור עבודה'!A{row['_row']}:H{row['_row']}",
                    "source_reference": row["מקור"], "snapshot_sha256": fingerprint,
                    "note_sha256": hashlib.sha256(row["הקשר ומידע חשוב"].encode()).hexdigest()}
        if not completed and status in {"ספק כשיר", "קיבולת מאומתת", "קיבולת ספק מאומתת"}:
            capacity_confirmed = True
        if not completed and re.search(r"ספק.{0,25}(חסום|לא זמין)|אין יכולת תמחור|לא להעביר.{0,35}(הצעות|תמחור)|תלות בספק יחיד", text):
            capacity_blocked = True
            decisions.append({"code": "supplier_capacity_blocked", "subject": row["נושא / לקוח"],
                              "instruction": "להכשיר קיבולת ספק לפני הרחבת לידים.", "evidence": evidence})
        pending_spec = (not completed and kind == "customer" and
                        re.search(r"אולם|בחירת מפרט|בחירת מערכות", text) and
                        status not in {"ביקור הושלם", "מפרט אושר", "מערכות אושרו"})
        if pending_spec:
            decisions.append({"code": "specification_pending", "subject": row["נושא / לקוח"],
                              "instruction": "להמתין לבחירת מפרט מאומתת לפני תמחור מתקדם.", "evidence": evidence})
        due_date = _due_date(row["מועד"], today)
        disposition = "completed" if completed else "actionable"
        if not completed:
            if due_date and due_date > today:
                disposition = "future"
            elif _waiting_status(status, row["פעולה נדרשת"]) or re.search(r"בהשהיה|בהקפאה", status):
                disposition = "waiting"
            elif pending_spec and not re.search(r"לתאם ביקור|להפנות לאולם|לשלוח.{0,15}לאולם", row["פעולה נדרשת"]):
                disposition = "waiting"
            elif kind != "supplier" and re.search(r"ממתין|ממתינים|להמתין|לא ללחוץ|לא לפנות", status + " " + row["פעולה נדרשת"]):
                disposition = "waiting"
            elif re.search(r"לבדיקה|לא מאומת|טעון אימות|סתירת סטטוס|לא עסקה פתוחה מאומתת", status):
                disposition = "needs_review"
        actions.append({"subject": row["נושא / לקוח"], "action": row["פעולה נדרשת"],
                        "due": row["מועד"], "due_date": due_date.isoformat() if due_date else None,
                        "owner": row["אחראי"], "status": status, "kind": kind,
                        "disposition": disposition, "evidence": evidence,
                        "history": row["הקשר ומידע חשוב"] if kind in {"customer", "supplier"} or re.search(r"הזדמנות|בדיקת היתכנות", row["נושא / לקוח"]) else ""})
    # Read-only facts retain source wording. Neither a proposal amount nor draft
    # approval proves a sent message, accepted contract, collection or commission.
    proposal_rows = [row for row in leads if row.get("מצב הצעת מחיר", "").strip()
                     not in {"", "טרם הוכנה", "טרם תומחר", "טרם תומחרה", "לא הוכנה"}]
    lead_facts = [{"lead_id": row["מזהה ליד"], "subject": row["שם הלקוח"],
                   "status": row["סטטוס"], "next_action": row["פעולה הבאה"],
                   "proposal_status": row.get("מצב הצעת מחיר", ""),
                   "delivery": "not_verified", "commission": "not_verified",
                   "evidence": {"range": f"'לידים'!A{row['_row']}:AE{row['_row']}",
                                "snapshot_sha256": fingerprint}}
                  for row in proposal_rows[:25]]
    capacity_state = "blocked" if capacity_blocked else "confirmed" if capacity_confirmed else "unknown"
    marketing_paused = any(
        not _closed_status(row["סטטוס מאומת"]) and re.search(
            r"שיווק יזום מושהה|להשהות שיווק יזום|שיווק יזום נשאר מושהה",
            row["פעולה נדרשת"] + " " + row["סטטוס מאומת"])
        for row in work)
    if marketing_paused:
        decisions.append({"code": "marketing_paused", "instruction":
                          "שיווק יזום מושהה לפי תור העבודה; לא לחדש ללא ראיה עדכנית."})
    if capacity_state == "unknown":
        decisions.append({"code": "supplier_capacity_unknown", "subject": "קיבולת ספקים",
                          "instruction": "לאמת קיבולת ספק לפני הרחבת לידים; היעדר חסימה אינו כשירות.",
                          "evidence": {"range": WORK_RANGE, "snapshot_sha256": fingerprint}})
    # Preserve every task, but do not promote a conflicting action for execution.
    for action in actions:
        action["blocked_reasons"] = []
        if (capacity_state != "confirmed" or marketing_paused) and re.search(r"(הרחב|הרחבת|גיוס|איתור|רכישת).{0,15}לידים|ליד חדש|לידים חדשים|יצירת ביקוש|lead acquisition", action["action"], re.I):
            action["blocked_reasons"].append("marketing_paused" if marketing_paused
                                             else f"supplier_capacity_{capacity_state}")
        if any(d["code"] == "specification_pending" and d["subject"] == action["subject"] for d in decisions) and re.search(r"תמחור|לתמחר", action["action"]):
            action["blocked_reasons"].append("specification_pending")
        if action["blocked_reasons"] and action["disposition"] == "actionable":
            action["disposition"] = "blocked"
        if len(ranges) == 3 and action["subject"] == PILOT_SUBJECT and action["disposition"] != "completed":
            action["pilot_gate"] = pilot
            if pilot["state"] in {"stopped", "unverified"}:
                action["disposition"] = "needs_review"
                action["blocked_reasons"].append("pilot_gate_" + pilot["state"])
            elif (pilot["state"] == "waiting" and action["disposition"] == "actionable"
                  and re.search(r"אחרי בחירת|לאחר בחירת", action["action"])):
                action["disposition"] = "waiting"
            elif pilot["state"] == "ready_for_review" and action["disposition"] == "actionable":
                action["action"] = "לאמת אסמכתאות, רווח ותזרים בפיילוט ולהביא להכרעת מנכ״ל."
    contact_aliases = _contact_aliases(leads)
    prospect_records = [
        {"id": row["מזהה ליד"], "name": row["שם הלקוח"].splitlines()[0],
         "area": row.get("אזור ויישוב", ""), "city": row.get("יישוב מקור", ""),
         "status": row["סטטוס"], "stage": row.get("שלב בנייה", ""),
         "work_type": row.get("סוג עבודה שזוהה", ""),
         "relevance": row.get("דירוג רלוונטיות", ""),
         "source_url": row.get("קישור למקור", ""),
         "source_category": row.get("קטגוריית מקור", ""),
         "external_source_key": row.get("מפתח מקור חיצוני", ""),
         "recorded_need": row.get("מה ביקש", ""),
         "source_published_date": row.get("תאריך פרסום מקור", ""),
         "source_history": row.get("סיכום ומעקב", ""),
         "recorded_next_action": row.get("פעולה הבאה", ""),
         "recorded_followup": row.get("תאריך פעולה", ""),
         "recorded_last_contact": row.get("תאריך שיחה אחרונה", ""),
         "contact_permission": canonical_contact_permission(row),
         "source_verification_status": row.get("סטטוס אימות מקור", ""),
         **contact_aliases.get(row["מזהה ליד"], {}),
         **({"reply_receipts": re.findall(r"\[ashbel-wa-reply:[0-9a-f]{64}\]", row.get("סיכום ומעקב",""))}
            if "[ashbel-wa-reply:" in row.get("סיכום ומעקב","") else {}),
         "range": f"'לידים'!A{row['_row']}:AE{row['_row']}"}
        for row in leads if row["מזהה ליד"] and row["שם הלקוח"]
    ]
    active_leads = [row for row in leads if row["מזהה ליד"] and row["שם הלקוח"]
                    and not _closed_status(row["סטטוס"])]
    # Do not confuse an imported prospect with a deal. Preserve raw review
    # counts separately, including due dates attached to newly imported rows.
    pipeline_counts = {name: sum(row["סטטוס"] == name for row in active_leads)
                       for name in ("חדש", "מעקב", "אין מענה", "בטיפול", "הצעה נשלחה")}
    pipeline_counts["אחר"] = len(active_leads) - sum(pipeline_counts.values())
    lead_review = {
        "identified_records": len(ids),
        "active_unclosed_records": len(active_leads),
        "missing_next_action": sum(not row["פעולה הבאה"] for row in active_leads),
        "missing_followup_date": sum(not row.get("תאריך פעולה") for row in active_leads),
        "dated_due_today": sum(_due_date(row.get("תאריך פעולה", ""), today) == today
                               for row in active_leads),
        "dated_overdue": sum(bool(date and date < today) for date in
                             (_due_date(row.get("תאריך פעולה", ""), today) for row in active_leads)),
    }
    return {"health": "read_ok", "fetched_at": fetched_at,
            "source_updated_at": payload.get("source_updated_at"),
            "source_version": payload.get("source_version"),
            "source_version_kind": payload.get("source_version_kind"),
            "source_freshness": "verified_same_version" if coverage else "not_verified",
            "source_coverage": coverage,
            "spreadsheet_id": spreadsheet_id,
            "snapshot_sha256": fingerprint, "lead_count": len(leads), "work_count": len(work),
            "lead_followups": _scheduled_lead_followups(leads, work, today, fingerprint,
                                                        actions=actions, aliases=contact_aliases),
            "prospect_records": prospect_records,
            "lifecycle_by_lead": lifecycle_by_lead,
            "lifecycle_document_manifests": lifecycle_document_manifests,
            "lifecycle_review_targets": lifecycle_review_targets,
            "proposal_lead_facts": lead_facts, "proposal_lead_facts_limit": 25,
            "proposal_lead_facts_total": len(proposal_rows),
            "proposal_lead_facts_truncated": max(0, len(proposal_rows) - len(lead_facts)),
            "capacity_state": capacity_state,
            "lead_acquisition_allowed": capacity_state == "confirmed" and not marketing_paused,
            "marketing_paused": marketing_paused, "lead_review": lead_review, "pipeline_counts": pipeline_counts, "decisions": decisions,
            "actions": actions, "pilot_gate": pilot,
            "source_ranges": payload.get("source_ranges") if coverage else (
                [LEADS_RANGE, WORK_RANGE] + ([PILOT_RANGE] if len(ranges) == 3 else [])),
            "dashboard_metrics": (_dashboard_metrics(payload.get("dashboard_metrics_rows"), fingerprint)
                                  if coverage else {"status": "not_verified", "metrics": {}}),
            "financial_truth": {"collected_commission_ils": None,
                                "recognition": "requires_collection_evidence"},
            "delivery_truth": "approved_draft_is_not_sent",
            "permissions": "read_only_no_external_actions",
            "as_of_date_il": today.isoformat(),
            "coverage": "bounded_sheet_snapshot_not_all_project_history"}


def project_request_probe() -> dict:
    """Read only the existing queue header/subject/action/status to route one request."""
    from scheduler.management_review import PROJECT_SUBJECT, PROJECT_REQUEST, parse_project_marker
    if not enabled():
        return {"status": "blocked", "reason": "business_source_disabled"}
    spreadsheet_id = os.getenv("ASHBEL_SOURCE_SPREADSHEET_ID", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,150}", spreadsheet_id) or not os.getenv("ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON"):
        return {"status": "blocked", "reason": "source_not_configured"}
    try:
        data = _read_values(spreadsheet_id, project_probe=True)
        rows = data.get("values") or []
        if not rows or rows[0][:4] != list(WORK_HEADERS[:4]) or len(rows) > 50:
            raise ValueError("invalid_probe")
        matches = []
        for row in rows[1:]:
            if row and str(row[0]).startswith(WORK_SECTION_END):
                break
            if row and row[0] == PROJECT_SUBJECT:
                matches.append(row)
        else:
            raise ValueError("probe_boundary_missing")
        if len(matches) != 1 or len(matches[0]) < 4:
            raise ValueError("probe_subject_not_unique")
        row = matches[0]
        if _closed_status(row[3]):
            return {"status": "idle"}
        lines = [line.strip() for line in str(row[1]).splitlines()
                 if "[ashbel-project-review:" in line.lower()]
        if not lines:
            return {"status": "idle"}
        if len(lines) != 1 or not PROJECT_REQUEST.fullmatch(lines[0]):
            return {"status": "blocked", "reason": "project_request_invalid_or_ambiguous"}
        return {"status": "request", **parse_project_marker(lines[0])}
    except Exception:
        return {"status": "blocked", "reason": "project_request_probe_unverified"}


def load_business_context() -> dict:
    if not enabled():
        return {"health": "disabled", "source_freshness": "not_verified"}
    spreadsheet_id = os.getenv("ASHBEL_SOURCE_SPREADSHEET_ID", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,150}", spreadsheet_id) or not os.getenv("ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON"):
        return {"health": "not_configured", "source_freshness": "not_verified",
                "lead_acquisition_allowed": False, "actions": []}
    try:
        return interpret_snapshot(_read_values(spreadsheet_id), spreadsheet_id, _now())
    except Exception as exc:
        # Only whitelisted local validation codes and safe HTTP stage/class.
        stage = exc.stage if isinstance(exc, SourceReadError) else "interpret_or_validate"
        code = exc.code if isinstance(exc, SourceReadError) else type(exc).__name__
        if isinstance(exc, ValueError) and str(exc) in {
                "missing_ranges", "invalid_shape", "schema_mismatch", "work_section_boundary_missing",
                "duplicate_lead_ids", "source_spreadsheet_mismatch", "invalid_source_grid",
                "required_source_tab_missing", "source_grid_exceeds_budget", "incomplete_source_ranges",
                "source_range_mismatch", "source_range_shape_invalid", "source_version_unverified_or_changed",
                "source_content_changed_between_reads", "source_coverage_incomplete"}:
            code = str(exc)
        logging.getLogger(__name__).warning("CRM source read blocked stage=%s code=%s", stage, code)
        return {"health": "unavailable", "checked_at": _now(),
                "source_freshness": "not_verified", "lead_acquisition_allowed": False,
                "actions": [], "error_code": "source_read_or_validation_failed"}


def context_plan(context: dict, *, limit: int | None = 10) -> dict:
    """Safe daily-planning projection; not an execution or approval command."""
    if context.get("health") != "read_ok":
        return {"business_context": context,
                "top_action": "מקור האמת אינו זמין או לא מחובר; לאמת קיבולת ומשימות לפני המלצות עסקיות.",
                "priority_items": [], "recommendations_only": True}
    decisions = context["decisions"]
    top = next((d["instruction"] for d in decisions if d["code"] in {"supplier_capacity_blocked", "supplier_capacity_unknown"}),
               "לאמת את המשימות הפתוחות במקור לפני ביצוע.")
    available = [a for a in [*context["actions"], *context.get("lead_followups", [])]
                 if a.get("disposition") == "actionable" and not a.get("blocked_reasons")
                 and a.get("kind") in {"customer", "supplier", "internal"}]
    available.sort(key=lambda a: (
        0 if a["kind"] == "customer" and a.get("due_date") and not a.get("overdue_review") else
        1 if a.get("overdue_review") else
        2 if context["capacity_state"] != "confirmed" and a["kind"] == "supplier" else 3,
        a.get("due_date") or "9999-12-31"))
    overdue = [item for item in available if item.get("overdue_review")]
    if available and available[0].get("contact_identity_review"):
        top = "לאמת תחילה את זהות הערוץ המשותף ושיוכו לפרויקטים; ללא פנייה."
    elif available and available[0]["kind"] == "customer" and available[0].get("due_date"):
        top = "לבחון תחילה חזרת לקוח מתוארכת לפי ההרשאה והתנאי הרשומים; ללא פנייה אוטומטית."
    if overdue:
        top += f" {len(overdue)} מעקבים באיחור דורשים בירור פנימי; אין לשנות מועד או לבצע פנייה ללא אישור."
    return {"business_context": context, "top_action": top,
            "priority_items": available[:limit], "overdue_review_count": len(overdue),
            "recommendations_only": True}


