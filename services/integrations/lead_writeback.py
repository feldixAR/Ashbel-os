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


def reconcile_owner_lead_calendar(lead, context, *, source_ref, allow_write=False):
    """Existing CRM/event link only; explicit owner sync can fill empty AQ/AR."""
    from services.integrations import calendar
    policy = context.get("governing_spec") or {}
    identity = _identity(lead)
    if (source_ref != "ashbelos:owner-console" or context.get("health") != "read_ok"
            or not context.get("snapshot_sha256") or policy.get("health") != "read_ok"
            or not policy.get("revision") or identity is None
            or lead not in (context.get("prospect_records") or [])
            or sum(r.get("id") == identity[1] for r in context["prospect_records"]) != 1):
        return _blocked("owner_or_source_not_authorized")
    if allow_write and os.getenv("ASHBEL_CRM_WRITEBACK_ENABLED", "").lower() != "true":
        return _blocked("crm_writeback_disabled")
    if not (calendar.GOOGLE_CALENDAR_TOKEN or calendar._service_account_calendar_configured()):
        return _blocked("calendar_not_connected")
    raw = os.getenv("ASHBEL_CRM_WRITEBACK_SERVICE_ACCOUNT_JSON", "")
    workbook = os.getenv("ASHBEL_SOURCE_SPREADSHEET_ID", "")
    if (not raw or not re.fullmatch(r"[A-Za-z0-9_-]{20,150}", workbook)
            or workbook != context.get("spreadsheet_id")):
        return _blocked("writer_not_connected")
    row_num, lead_id, name = identity
    try:
        from google.oauth2.service_account import Credentials
        from google.auth.transport.requests import AuthorizedSession
        info = json.loads(raw)
        if info.get("type") != "service_account" or info.get("token_uri") != "https://oauth2.googleapis.com/token":
            return _blocked("writer_credentials_untrusted")
        creds = Credentials.from_service_account_info(info, scopes=[SCOPE])
        url = "https://sheets.googleapis.com/v4/spreadsheets/" + workbook
        with AuthorizedSession(creds) as session:
            def get(path, params):
                response = session.get(url + path, params=params, timeout=(5, 12), allow_redirects=False)
                response.raise_for_status()
                return response.json()

            meta = get("", {"fields": "sheets.properties(sheetId,title)"})
            targets = [s["properties"]["sheetId"] for s in meta.get("sheets", [])
                       if s.get("properties", {}).get("title") == "לידים"]
            if len(targets) != 1 or not isinstance(targets[0], int):
                return _blocked("lead_sheet_not_unique")
            sheet_id = targets[0]

            def values(rng, mode):
                rows = get("/values/" + quote(rng, safe=""), {"valueRenderOption": mode}).get("values") or []
                return rows[0] if len(rows) == 1 else []

            if values("'לידים'!AQ1:AR1", "FORMULA") != ["מצב אירוע/סנכרון", "מזהה אירוע"]:
                return _blocked("crm_calendar_schema_unverified")
            rng = f"'לידים'!A{row_num}:AR{row_num}"

            def read():
                row = values(rng, "FORMATTED_VALUE")
                formulas = values(rng, "FORMULA")
                if (len(row) < 13 or len(formulas) < 13 or len(row) > 44 or len(formulas) > 44
                        or row[12] != lead_id or formulas[12] != lead_id
                        or str(row[7]).splitlines()[0] != name):
                    raise ValueError("lead_identity_changed")
                row = row + [""] * (44 - len(row))
                formulas = formulas + [""] * (44 - len(formulas))
                if row[42:44] != formulas[42:44]:
                    raise ValueError("calendar_cells_not_literal")
                return row, formulas

            before, before_raw = read()
            if before[1] not in {"מעקב", "חדש", "אין מענה", "בטיפול", "פתוח"}:
                return _blocked("lead_status_requires_owner_review")
            day = dt.datetime.strptime(before[2], "%d/%m/%Y").date()

            receipt = calendar.reconcile_existing_lead_event(
                lead_id=lead_id, name=name, day=day, workbook=workbook, sheet_id=sheet_id,
                row_num=row_num, linked_status=before[42], linked_id=before[43],
                allow_write=allow_write)
            if receipt.get("status") != "verified":
                return _blocked(receipt.get("reason") or "calendar_not_verified")
            fresh, fresh_raw = read()
            if (fresh, fresh_raw) != (before, before_raw):
                return _blocked("crm_row_changed_before_link")
            event_id, marker = receipt["event_id"], receipt["marker"]
            start = dt.datetime.fromisoformat(receipt["start"])
            if before[42] or before[43]:
                # Existing connector verification is retained verbatim, but the
                # current provider date/hour must match the recorded link.
                stamp = f"{start:%d.%m %H:%M}"
                if before[43] != event_id or before[42].count(marker) != 1 or stamp not in before[42]:
                    return _blocked("crm_calendar_link_conflict")
                return {**receipt, "crm_written": False, "crm_cell": f"'לידים'!AQ{row_num}:AR{row_num}"}
            if not allow_write:
                return _blocked("crm_calendar_link_missing_requires_sync")
            today = dt.datetime.now(ZoneInfo("Asia/Jerusalem")).date()
            status = (f"אומת {today:%d.%m.%Y} — אירוע קיים {start:%d.%m %H:%M} מקושר ללא כפל"
                      f" | {marker}")
            # One limited update of the two empty, re-read cells only.
            response = session.post(url + ":batchUpdate", json={"requests": [{"updateCells": {
                "range": {"sheetId": sheet_id, "startRowIndex": row_num - 1, "endRowIndex": row_num,
                          "startColumnIndex": 42, "endColumnIndex": 44},
                "rows": [{"values": [{"userEnteredValue": {"stringValue": x}} for x in (status, event_id)]}],
                "fields": "userEnteredValue"}}]}, timeout=(5, 12), allow_redirects=False)
            response.raise_for_status()
            actual, actual_raw = read()
            if (actual != before[:42] + [status, event_id]
                    or actual_raw != before_raw[:42] + [status, event_id]):
                return _blocked("crm_calendar_link_readback_mismatch")
            return {**receipt, "crm_written": True, "crm_cell": f"'לידים'!AQ{row_num}:AR{row_num}"}
    except Exception:
        return _blocked("crm_calendar_source_or_readback_unverified")



def _lifecycle_row(values,row_num):
    if not isinstance(values,list) or len(values)!=44:
        raise ValueError("canonical_row_width_unverified")
    return {"_row":row_num,"שם הלקוח":values[7],"מזהה ליד":values[12],"סטטוס":values[1],
            "סיכום ומעקב":values[11],"מצב הצעת מחיר":values[22],"סכום הצעה":values[23],
            "קישור לתיקיית לקוח":values[24],"הערות / מעקב מקור":values[25]}


def _write_lifecycle_once(read_row,replace_note,identity,verified,workbook,fingerprint,at):
    """One exact Z-cell write, full-row readback, exact replay/lost response recovery.

    read_row returns the existing formatted and formula rows as padded 44-cell
    arrays. The injected adapter must re-check both immediately before write.
    No retry after uncertain outcome; re-read source, never append blindly.
    """
    from services.business_events.lifecycle import prepare_lifecycle_append
    row_num,lead_id,name=identity
    def read():
        values,formulas=read_row()
        if (not isinstance(values,list) or not isinstance(formulas,list) or len(values)!=44 or len(formulas)!=44
                or values[12]!=lead_id or formulas[12]!=lead_id or str(values[7]).splitlines()[0]!=name
                or values[25]!=formulas[25] or not isinstance(values[25],str)):
            raise ValueError("canonical_row_identity_or_literal_changed")
        return values,formulas
    try:
        before,before_raw=read()
        plan=prepare_lifecycle_append(_lifecycle_row(before,row_num),verified,workbook,fingerprint,at)
        if plan.get("status")!="ready":
            return plan
        after=plan["after"]
        # Verified prior stage identities are required to avoid promoting a
        # merely structural historical marker into authority for a new stage.
        from services.business_events.lifecycle import _parse_attestations,_stamp
        prior=_parse_attestations(before[25],lead_id,row_num,_stamp(at))
        expected_prior={r["event_id"] for r in prior if r["event_id"]!=verified["record"]["event_id"]}
        if set(verified.get("verified_prior_event_ids") or [])!=expected_prior:
            return _blocked("prior_stage_qa_chain_not_verified")
        wrote=False
        if not plan["replayed"]:
            fresh,fresh_raw=read()
            if (fresh,fresh_raw)!=(before,before_raw):
                return _blocked("canonical_row_changed_before_write")
            try:
                wrote=replace_note(before[25],after,(before,before_raw)) is True
            except Exception:
                wrote=False
        actual,actual_raw=read()
        expected=before[:25]+[after]+before[26:]
        expected_raw=before_raw[:25]+[after]+before_raw[26:]
        if actual!=expected or actual_raw!=expected_raw:
            return _blocked("lifecycle_write_outcome_unverified")
        final=prepare_lifecycle_append(_lifecycle_row(actual,row_num),verified,workbook,fingerprint,at)
        if final.get("status")!="ready" or not final.get("replayed"):
            return _blocked("lifecycle_gate_readback_unverified")
        return {"status":"verified","lead_id":lead_id,"row":row_num,"cell":f"'לידים'!Z{row_num}",
                "event_id":verified["record"]["event_id"],"stage":verified["record"]["stage"],
                "record_sha256":verified["record"]["qa"]["record_sha256"],
                "replayed":plan["replayed"],"write_response_verified":wrote,
                "crm_written":not plan["replayed"],"source_readback_verified":True,
                "financial_recognition":False,"external_execution":False}
    except Exception:
        return _blocked("lifecycle_source_or_readback_unverified")


def _stage_task_snapshot(task):
    if task is None:
        return None
    return {key:getattr(task,key,None) for key in ("id","type","action","status","agent_id","trace_id",
            "input_data","output_data","model_used","completed_at")}


def write_owner_verified_lifecycle_stage(lead,context,*,source_ref):
    """Existing owner-console + existing QA tasks + existing Sheets write gate.

    No task is created or trusted here. A completed specialist proposal and a
    DISTINCT independent OpenAI reviewer must have produced stage-specific
    receipts and a matching QA artifact inside the canonical client folder.
    If those prerequisites don't exist (current plan access pending), no write.
    """
    from services.business_events import lifecycle as lc
    identity=_identity(lead)
    policy=context.get("governing_spec") or {}
    if (source_ref!="ashbelos:owner-console" or os.getenv("ASHBEL_CRM_WRITEBACK_ENABLED","").lower()!="true"
            or context.get("health")!="read_ok" or context.get("source_freshness")!="verified_same_version"
            or policy.get("health")!="read_ok" or not policy.get("revision") or not identity
            or lead not in (context.get("prospect_records") or [])
            or sum(r.get("id")==identity[1] for r in context.get("prospect_records",[]))!=1):
        return _blocked("owner_or_source_not_authorized")
    row_num,lead_id,name=identity
    gate=(context.get("lifecycle_by_lead") or {}).get(lead_id) or {}
    target=(context.get("lifecycle_review_targets") or {}).get(lead_id) or {}
    stage,base=gate.get("next_gate"),gate.get("evidence_hash")
    if (gate.get("row")!=row_num or stage not in lc.STAGES[1:] or not lc.HEX.fullmatch(str(base or ""))
            or target.get("lead_id")!=lead_id or target.get("evidence_hash")!=base
            or not target.get("folder_id")):
        return _blocked("verified_next_stage_or_client_folder_missing")
    raw=os.getenv("ASHBEL_CRM_WRITEBACK_SERVICE_ACCOUNT_JSON","")
    workbook=os.getenv("ASHBEL_SOURCE_SPREADSHEET_ID","")
    if not raw or workbook!=context.get("spreadsheet_id") or not re.fullmatch(r"[A-Za-z0-9_-]{20,150}",workbook):
        return _blocked("writer_not_connected")
    now=dt.datetime.now(dt.timezone.utc)
    fingerprint=context.get("snapshot_sha256")
    if not lc.HEX.fullmatch(str(fingerprint or "")):
        return _blocked("source_fingerprint_unverified")
    try:
        from services.storage.db import get_session,engine
        from services.storage.models.task import TaskModel
        from sqlalchemy import text
        qa_id=lc.lifecycle_review_task_id(lead_id,stage,base)
        with get_session() as session:
            qa=_stage_task_snapshot(session.get(TaskModel,qa_id))
            specialist_id=(qa.get("output_data") or {}).get("specialist_task_id") if qa else None
            specialist=_stage_task_snapshot(session.get(TaskModel,specialist_id)) if specialist_id else None
        reviewed=lc.validate_stage_review_tasks(qa,specialist,gate,context,now)
        if reviewed.get("status")!="stage_qa_trace_verified":
            return reviewed
        # Real Drive source and exact QA artifact reread, no model invocation.
        if engine.url.get_backend_name()!="postgresql":
            return _blocked("durable_production_serialization_unavailable")
        from google.oauth2.service_account import Credentials
        from google.auth.transport.requests import AuthorizedSession
        info=json.loads(raw)
        if info.get("type")!="service_account" or info.get("token_uri")!="https://oauth2.googleapis.com/token":
            return _blocked("writer_credentials_untrusted")
        creds=Credentials.from_service_account_info(info,scopes=[SCOPE])
        url="https://sheets.googleapis.com/v4/spreadsheets/"+workbook
        with engine.begin() as connection:
            if not connection.execute(text("SELECT pg_try_advisory_xact_lock(41926357)")).scalar():
                return _blocked("crm_write_busy_retry_readback")
            with AuthorizedSession(creds,max_refresh_attempts=0,refresh_timeout=6) as session:
                def get(path,params):
                    response=session.get(url+path,params=params,timeout=(4,8),allow_redirects=False)
                    response.raise_for_status()
                    return response.json()
                targets=[s["properties"]["sheetId"] for s in get("",{"fields":"sheets.properties(sheetId,title)"}).get("sheets",[])
                         if s.get("properties",{}).get("title")=="לידים"]
                if len(targets)!=1 or type(targets[0]) is not int:
                    return _blocked("lead_sheet_not_unique")
                sheet_id=targets[0]
                def values(rng,mode):
                    rows=get("/values/"+quote(rng,safe=""),{"valueRenderOption":mode}).get("values") or []
                    if len(rows)!=1 or len(rows[0])>44:
                        raise ValueError("row_read_unverified")
                    return rows[0]+[""]*(44-len(rows[0]))
                header=values("'לידים'!A1:AR1","FORMULA")
                if any(header[i]!=label for i,label in ((1,"סטטוס"),(7,"שם הלקוח"),(11,"סיכום ומעקב"),(12,"מזהה ליד"),
                       (22,"מצב הצעת מחיר"),(23,"סכום הצעה"),(24,"קישור לתיקיית לקוח"),(25,"הערות / מעקב מקור"))):
                    return _blocked("canonical_lifecycle_schema_unverified")
                rng=f"'לידים'!A{row_num}:AR{row_num}"
                def read_row():
                    return values(rng,"FORMATTED_VALUE"),values(rng,"FORMULA")
                before,before_raw=read_row()
                live_row=_lifecycle_row(before,row_num)
                live_gate=lc.canonical_lifecycle(live_row,workbook,fingerprint,now.isoformat(),snapshot_complete=True)
                if (before[12]!=lead_id or before_raw[12]!=lead_id or str(before[7]).splitlines()[0]!=name
                        or before[25]!=before_raw[25] or live_gate.get("evidence_hash")!=base
                        or live_gate.get("next_gate")!=stage or lc._canonical_folder_id(live_row)!=target["folder_id"]):
                    return _blocked("canonical_row_or_folder_changed")
                prior=lc._parse_attestations(before[25],lead_id,row_num,now)
                def source_review(_,read):
                    proof=lc.verify_stage_review_sources(reviewed,target,read)
                    if proof.get("status")!="stage_review_sources_verified":
                        return proof
                    prior_ids=[]
                    # Current transition evidence is fully checked. For the
                    # historical chain verify every prior QA artifact and the
                    # persisted independent QA task it points to, rather than
                    # treating the presence of a JSON line as authorization.
                    for record in prior:
                        if record.get("event_id")==proof["record"]["event_id"]:
                            continue
                        ref=record["qa"]["review_ref"]
                        if not ref.startswith("drive:"):
                            return _blocked("prior_qa_artifact_not_accessible")
                        file_id,digest=ref[6:].split("@",1)
                        doc=read(file_id,target["folder_id"],64*1024,retain=True)
                        content=doc.get("content")
                        if (doc.get("status")!="read_ok" or doc.get("folder_verified") is not True
                                or not doc.get("version") or not isinstance(content,bytes) or doc.get("bytes")!=len(content)
                                or hashlib.sha256(content).hexdigest()!=digest):
                            return _blocked("prior_qa_artifact_unverified")
                        artifact=json.loads(content.decode("utf-8"),object_pairs_hook=lc._unique_json_fields)
                        if not isinstance(artifact,dict) or artifact.get("record_sha256")!=record["qa"]["record_sha256"]:
                            return _blocked("prior_qa_artifact_mismatch")
                        with get_session() as db_session:
                            old=_stage_task_snapshot(db_session.get(TaskModel,artifact.get("qa_task_id")))
                            old_specialist=_stage_task_snapshot(db_session.get(TaskModel,artifact.get("specialist_task_id")))
                        old_in=(old or {}).get("input_data") or {}
                        old_gate={"lead_id":lead_id,"row":row_num,"next_gate":record["stage"],
                                  "evidence_hash":old_in.get("lifecycle_base_evidence_hash")}
                        old_context={"source_freshness":"verified_same_version","snapshot_sha256":old_in.get("source_fingerprint"),
                                     "governing_spec":{"health":"read_ok","revision":old_in.get("spec_revision")}}
                        previous=lc.validate_stage_review_tasks(old,old_specialist,old_gate,old_context,now)
                        if (previous.get("status")!="stage_qa_trace_verified" or previous.get("record")!=record
                                or previous.get("artifact")!=artifact):
                            return _blocked("prior_independent_qa_trace_unverified")
                        prior_ids.append(record["event_id"])
                    return {**proof,"verified_prior_event_ids":prior_ids}
                proof=lc._with_lifecycle_drive(context,source_review)
                if proof.get("status")!="stage_review_sources_verified":
                    return proof
                if read_row()!=(before,before_raw):
                    return _blocked("canonical_row_changed_during_review")
                def replace_note(old,new,expected):
                    if read_row()!=expected:
                        return False
                    def update(request):
                        response=session.post(url+":batchUpdate",json={"requests":[request]},timeout=(4,8),allow_redirects=False)
                        response.raise_for_status()
                        return response.json()
                    if old:
                        def replace(request):
                            replies=update({"findReplace":request}).get("replies") or [{}]
                            return replies[0].get("findReplace",{}).get("occurrencesChanged",0)
                        return _replace_cell(replace,sheet_id,row_num,25,old,new)
                    # Existing calendar/intake pattern for an empty cell under
                    # the shared application lock and exact before/readback.
                    update({"updateCells":{"range":{"sheetId":sheet_id,"startRowIndex":row_num-1,"endRowIndex":row_num,
                            "startColumnIndex":25,"endColumnIndex":26},"rows":[{"values":[{"userEnteredValue":{"stringValue":new}}]}],
                            "fields":"userEnteredValue"}})
                    return True
                return _write_lifecycle_once(read_row,replace_note,identity,proof,workbook,fingerprint,now.isoformat())
    except Exception:
        return _blocked("lifecycle_qa_source_or_writeback_unverified")
