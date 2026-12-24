"""Evidence-bound updates to the EXISTING lead row in the canonical CRM.

This is deliberately narrower than an autonomous stage machine. It records an
unambiguous, owner-reported call, explicit closure or no-answer; never infers
agreement, changes dates in the future or creates a new lead. Replays are
identified in the same source cell. No external contact.
"""
import datetime as dt
import hashlib
import json
import os
import re
from urllib.parse import quote
from zoneinfo import ZoneInfo

SCOPE = "https://www.googleapis.com/auth/spreadsheets"
LEDGER = "ashbel-lead-contact"
LEAD_RANGE = re.compile(r"^'לידים'!A([1-9]\d*):AE\1$")
CALL = re.compile(r"(?:דיברתי|דיברנו|שוחחתי|שוחחנו|התקשרתי|חייגתי|צלצלתי|ניסיתי להשיג|ניסיתי להתקשר)")
NEGATED_CALL = re.compile(r"(?:לא|טרם|עדיין לא)\s+(?:דיברתי|דיברנו|שוחחתי|שוחחנו|התקשרתי|חייגתי|צלצלתי|ניסיתי)")
NO_ANSWER = re.compile(r"(?:לא ענה|לא ענו|לא השיב|אין מענה|לא היה מענה)")
CLOSED = re.compile(r"(?:סגר(?:ו)?\s+(?:עם|אצל)\s+(?:אחר|מישהו אחר|חברה אחרת)|כבר סגר(?:ו)? את האלומיניום|לא רלוונטי)")
NEGATION = re.compile(r"(?:לא סגר|טרם סגר|עוד לא סגר|לא סגרו)")
RELATIVE_DATE = re.compile(r"(?:אתמול|שלשום|בשבוע שעבר|לפני שבוע|לפני חודש)")
FIELDS = {"סטטוס": 1, "פעולה הבאה": 10, "סיכום ומעקב": 11, "תאריך שיחה אחרונה": 19}
MAX_NOTE = 36000


def _blocked(reason):
    return {"status": "blocked", "reason": reason}


def _facts(fact: str, today: dt.date) -> dict:
    """Pure, fail-closed extraction of strictly owner-stated consequences."""
    if (not isinstance(fact, str) or not 8 <= len(fact.strip()) <= 1800
            or "\n" in fact or "\r" in fact or "[ashbel" in fact.lower()
            or "?" in fact or "？" in fact or fact.lstrip().startswith("=")):
        return {}
    call = bool(CALL.search(fact)) and not bool(NEGATED_CALL.search(fact))
    close = bool(CLOSED.search(fact)) and not bool(NEGATION.search(fact))
    missed = bool(NO_ANSWER.search(fact)) and call and not close
    changes = {}
    if close:
        changes["סטטוס"] = "לא רלוונטי"
        changes["פעולה הבאה"] = "ללא פעולה"
    elif missed:
        changes["סטטוס"] = "אין מענה"
    if call and not RELATIVE_DATE.search(fact):
        changes["תאריך שיחה אחרונה"] = today.strftime("%d/%m/%Y")
    return changes


def _identity(lead: dict):
    if not isinstance(lead, dict):
        return None
    lead_id = str(lead.get("id") or "").strip()
    lead_name = str(lead.get("name") or "").strip()
    evidence = str(lead.get("range") or "").strip()
    match = LEAD_RANGE.fullmatch(evidence)
    if not match or int(match.group(1)) < 2 or not re.fullmatch(r"[A-Za-z0-9_-]{6,70}", lead_id) or not lead_name:
        return None
    return int(match.group(1)), lead_id, lead_name.splitlines()[0]


def _replace_cell(replace, sheet_id, row_num, col, old, new):
    if old == new:
        return True
    if (not isinstance(old, str) or not old or old.lstrip().startswith("=")
            or not isinstance(new, str) or not new or len(new) > MAX_NOTE):
        return False
    changed = replace({
        "find": old, "replacement": new,
        "matchCase": True, "matchEntireCell": True, "searchByRegex": False,
        "includeFormulas": False,
        "range": {"sheetId": sheet_id, "startRowIndex": row_num - 1,
                  "endRowIndex": row_num, "startColumnIndex": col, "endColumnIndex": col + 1},
    })
    return changed == 1


def _write_once(read_row, replace, sheet_id, lead, fact, day):
    """Read/compare/replace with per-field readback; recover interrupted replay.

    A marker may be stored before the status/last-contact fields. The next
    replay verifies and finishes only proven explicit changes, never a new
    duplicate note.
    """
    identity = _identity(lead)
    if identity is None:
        return _blocked("lead_identity_not_unique")
    row_num, lead_id, lead_name = identity
    changes = _facts(fact, day)
    if not changes and not isinstance(fact, str):
        return _blocked("invalid_owner_fact")
    digest = hashlib.sha256(
        (day.isoformat() + "\n" + lead_id + "\n" + fact).encode("utf-8")
    ).hexdigest()
    marker = "[" + LEDGER + ":" + digest + "]"
    line = marker + " עדכון בעלים: " + fact.strip()

    def verified_row():
        row = read_row()
        if (not isinstance(row, list) or len(row) < 20
                or row[12] != lead_id or row[7].splitlines()[0] != lead_name):
            return None
        return row

    row = verified_row()
    if row is None:
        return _blocked("lead_id_or_row_moved")
    old_note = str(row[FIELDS["סיכום ומעקב"]] or "")
    if not old_note or old_note.lstrip().startswith("="):
        return _blocked("lead_note_not_safe_for_cas")
    if old_note.count(marker) > 1:
        return _blocked("lead_marker_ambiguous")
    if marker in old_note:
        if line not in old_note.splitlines():
            return _blocked("lead_marker_conflict")
        replayed = True
    else:
        next_note = old_note + "\n" + line
        if len(next_note) > MAX_NOTE:
            return _blocked("lead_note_limit")
        if not _replace_cell(replace, sheet_id, row_num, 11, old_note, next_note):
            return _blocked("lead_note_write_not_verified")
        replayed = False

    row = verified_row()
    if row is None or row[11].count(marker) != 1 or line not in row[11].splitlines():
        return _blocked("lead_note_readback_mismatch")

    verified_changes = {}
    for field, desired in changes.items():
        current = str(row[FIELDS[field]] or "")
        if current != desired:
            if not _replace_cell(replace, sheet_id, row_num, FIELDS[field], current, desired):
                return _blocked("lead_field_write_unverified_" + field)
        row = verified_row()
        if row is None or str(row[FIELDS[field]] or "") != desired:
            return _blocked("lead_field_readback_mismatch_" + field)
        verified_changes[field] = desired

    return {"status": "verified", "row": row_num, "lead_id": lead_id,
            "cell": "'לידים'!L" + str(row_num), "replayed": replayed,
            "verified_changes": verified_changes, "marker": marker}


def write_owner_lead_fact(lead, fact, context, *, source_ref):
    """Use the existing CRM writer, scoped to exactly one existing lead row."""
    if (source_ref not in {"ashbelos:owner-telegram", "ashbelos:owner-console"}
            or os.getenv("ASHBEL_CRM_WRITEBACK_ENABLED", "").lower() != "true"
            or context.get("health") != "read_ok"
            or not context.get("snapshot_sha256")):
        return _blocked("owner_or_source_not_authorized")
    # The authenticated console transport reads the live policy before routing.
    # Retain this check at the writer boundary as well; it is not a new grant.
    if source_ref == "ashbelos:owner-console":
        policy = context.get("governing_spec") or {}
        if policy.get("health") != "read_ok" or not policy.get("revision"):
            return _blocked("owner_policy_not_verified")
    identity = _identity(lead)
    if identity is None or lead not in (context.get("prospect_records") or []):
        return _blocked("lead_not_in_current_crm_snapshot")
    if (not isinstance(fact, str) or not 8 <= len(fact) <= 1800
            or "?" in fact or "？" in fact or "\n" in fact
            or "[ashbel" in fact.lower()):
        return _blocked("invalid_owner_fact")

    raw = os.getenv("ASHBEL_CRM_WRITEBACK_SERVICE_ACCOUNT_JSON", "")
    workbook = os.getenv("ASHBEL_SOURCE_SPREADSHEET_ID", "")
    if (not raw or not re.fullmatch(r"[A-Za-z0-9_-]{20,150}", workbook)
            or workbook != context.get("spreadsheet_id")):
        return _blocked("writer_not_connected")

    from google.oauth2.service_account import Credentials
    from google.auth.transport.requests import AuthorizedSession

    info = json.loads(raw)
    if info.get("type") != "service_account" or info.get("token_uri") != "https://oauth2.googleapis.com/token":
        return _blocked("writer_credentials_untrusted")
    creds = Credentials.from_service_account_info(info, scopes=[SCOPE])
    url = "https://sheets.googleapis.com/v4/spreadsheets/" + workbook
    row_num = identity[0]
    range_url = quote(f"'לידים'!A{row_num}:AE{row_num}", safe="")
    day = dt.datetime.now(ZoneInfo("Asia/Jerusalem")).date()
    with AuthorizedSession(creds) as session:
        meta = session.get(url, params={"fields": "sheets.properties(sheetId,title)"},
                           timeout=(5, 15), allow_redirects=False)
        meta.raise_for_status()
        target = [s.get("properties", {}).get("sheetId")
                  for s in meta.json().get("sheets", [])
                  if s.get("properties", {}).get("title") == "לידים"]
        if len(target) != 1 or not isinstance(target[0], int):
            return _blocked("lead_sheet_not_unique")

        def read_row():
            response = session.get(url + "/values/" + range_url,
                                   params={"valueRenderOption": "FORMULA"},
                                   timeout=(5, 15), allow_redirects=False)
            response.raise_for_status()
            rows = response.json().get("values") or []
            return rows[0] if len(rows) == 1 else []

        def replace(request):
            response = session.post(url + ":batchUpdate",
                                    json={"requests": [{"findReplace": request}]},
                                    timeout=(5, 15), allow_redirects=False)
            response.raise_for_status()
            replies = response.json().get("replies") or [{}]
            return replies[0].get("findReplace", {}).get("occurrencesChanged", 0)

        return _write_once(read_row, replace, target[0], lead, fact, day)
