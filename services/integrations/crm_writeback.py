"""Opt-in, internal audit note on an existing CRM work item."""
import json
import hashlib
import os
import re
from urllib.parse import quote

from services.integrations.business_source import WORK_HEADERS, WORK_RANGE, WORK_SECTION_END

SHEETS_SCOPE = 'https://www.googleapis.com/auth/spreadsheets'
SAFE_EVENTS = {'customer.updated', 'quote.received', 'supplier.updated'}
MANAGEMENT_SUBJECT = 'הפעלת החברה הרב־סוכנית — ביצוע ובקרת תוצאה'


def _blocked(reason):
    return {'status': 'blocked', 'reason': reason}


def _locate(rows, subject):
    if not rows or rows[0][:8] != list(WORK_HEADERS):
        return None
    work = []
    for number, row in enumerate(rows[1:], 2):
        if row and str(row[0]).startswith(WORK_SECTION_END):
            break
        if row:
            work.append((number, row))
    else:
        return None
    matches = [(number, row) for number, row in work if row[0] == subject]
    if len(matches) != 1 or len(matches[0][1]) < 6:
        return None
    number, row = matches[0]
    note = row[5]
    if not isinstance(note, str) or not note.strip() or note.lstrip().startswith('='):
        return None
    if sum(len(other) >= 6 and other[5] == note for _, other in work) != 1:
        return None
    return number, note


def _append_once(read_rows, replace, sheet_id, subject, expected_range, marker, summary,
                 expected_note_sha256=None, expected_project_request=None, public_tasks=(), public_tasks_only=False):
    rows = read_rows()
    original = _locate(rows, subject)
    if original is None:
        return _blocked('work_item_or_note_not_unique')
    row, old = original
    if expected_project_request:
        action = rows[row - 1][1]
        request_lines = [line.strip() for line in str(action).splitlines()
                         if "[ashbel-project-review:" in line.lower()]
        if request_lines != [f"[ashbel-project-review:{expected_project_request}]"]:
            return _blocked("project_request_changed")
    cell = f"'תור עבודה'!F{row}"
    line = f'{marker} {summary}'
    task_lines, task_ids = [], []
    for task in public_tasks:
        ident = task.get("id", "")
        task_marker = f"[ashbel-public-review:{ident}]"
        if not re.fullmatch(r"[0-9a-f]{64}", ident) or ident in task_ids or old.count(task_marker) > 1:
            return _blocked("invalid_public_task_identity")
        task_ids.append(ident)
        if task_marker not in old:
            # Stable internal work-item identity; never make a duplicate
            # lead or rewrite an existing due date/status.
            fields = [task.get(k) for k in ("subject", "owner", "internal_due", "source_url", "next_action")]
            if any(not isinstance(x, str) or not x.strip() or len(x) > 700 or "\n" in x or "\r" in x
                   or "[ashbel-" in x.lower() for x in fields):
                return _blocked("invalid_public_task_fields")
            task_lines.append(task_marker + " " + " | ".join(fields) + " | HOLD; פנימי בלבד, ללא פנייה.")
    if public_tasks_only and task_ids and not task_lines:
        return {"status": "verified", "replayed": True, "cell": cell, "public_task_ids": task_ids}
    if old.count(marker) == 1 and line in old.splitlines():
        if task_lines:
            return _blocked("public_task_readback_missing")
        return {'status': 'verified', 'replayed': True, 'cell': cell,
                **({"public_task_ids": task_ids} if task_ids else {})}
    if marker in old or expected_range != f"'תור עבודה'!A{row}:H{row}":
        return _blocked('work_item_changed')
    if expected_note_sha256 and hashlib.sha256(old.encode()).hexdigest() != expected_note_sha256:
        return _blocked('source_note_changed')
    new = old + '\n' + '\n'.join([line, *task_lines])
    if len(new) > 40000:
        return _blocked('work_item_note_too_large')
    request = {
        'find': old, 'replacement': new, 'matchCase': True, 'matchEntireCell': True,
        'searchByRegex': False, 'includeFormulas': False,
        'range': {'sheetId': sheet_id, 'startRowIndex': row - 1, 'endRowIndex': row,
                  'startColumnIndex': 5, 'endColumnIndex': 6},
    }
    try:
        changed = replace(request)
    except Exception:
        # Lost response may be a committed write. Check before deciding to retry.
        verified = _locate(read_rows(), subject)
        if verified and verified[1] == new:
            return {'status': 'verified', 'replayed': True,
                    'cell': f"'תור עבודה'!F{verified[0]}",
                    **({"public_task_ids": task_ids} if task_ids else {})}
        return _blocked('write_result_unconfirmed')
    if changed not in (0, 1):
        return _blocked('unexpected_write_count')
    verified = _locate(read_rows(), subject)
    if verified and verified[1] == new:
        return {'status': 'verified', 'replayed': changed == 0,
                'cell': f"'תור עבודה'!F{verified[0]}",
                **({"public_task_ids": task_ids} if task_ids else {})}
    return _blocked('writeback_readback_mismatch')


def _write_authorized(event, management):
    """One owner-authorized project request, independent of daily rollout.

    Separate exact request permission does not authorize any other writes or
    model calls. The live marker, version, reconciliation and CAS guards below
    remain mandatory; a persisted request is deduplicated by its event ID.
    """
    request_id = (event.get("facts") or {}).get("project_request_id")
    if request_id is not None:
        # Future free-text routing remains read-only unless a narrowly defined
        # business write path is approved separately; scoped decisions do not write.
        if (event.get("facts") or {}).get("review_scope", "portfolio") != "portfolio":
            return False
        return (management
                and isinstance(request_id, str)
                and re.fullmatch(r"[0-9a-f]{32}", request_id) is not None
                and event.get("source_event_id") == f"project-review:{request_id}"
                and os.getenv("ASHBEL_PROJECT_REVIEW_WRITE_REQUEST_ID", "") == request_id)
    if os.getenv("ASHBEL_CRM_WRITEBACK_ENABLED", "").lower() != "true":
        return False
    if management:
        return os.getenv("ASHBEL_MANAGEMENT_WRITEBACK_ENABLED", "").lower() == "true"
    return event.get("event_type") in SAFE_EVENTS


def write_review_note(event, context, decision):
    management = (event.get("source") == "scheduled_management"
                  and event.get("event_type") == "source.snapshot")
    if not _write_authorized(event, management):
        reason = ("project_review_write_not_authorized" if management and
                  (event.get("facts") or {}).get("project_request_id") is not None
                  else "management_writeback_disabled" if management and
                  os.getenv("ASHBEL_CRM_WRITEBACK_ENABLED", "").lower() == "true"
                  else "read_only_runtime")
        return {"status": "not_attempted", "reason": reason}
    if management and not decision.get("management_reconciliation"):
        return {"status": "not_attempted", "reason": "no_new_management_reconciliation"}
    approved_source = os.getenv('ASHBEL_CRM_WRITEBACK_SOURCE', '').strip()
    workbook = os.getenv('ASHBEL_SOURCE_SPREADSHEET_ID', '').strip()
    sheet_id = os.getenv('ASHBEL_CRM_WORK_SHEET_ID', '').strip()
    raw = os.getenv('ASHBEL_CRM_WRITEBACK_SERVICE_ACCOUNT_JSON')
    if not management and (not approved_source or event['source'] != approved_source):
        return _blocked('event_source_not_allowed')
    if (not re.fullmatch(r'[A-Za-z0-9_-]{20,150}', workbook) or workbook != context.get('spreadsheet_id')
            or not re.fullmatch(r'[0-9]{1,10}', sheet_id) or not raw):
        return _blocked('crm_writer_not_configured')
    reconciliation = decision.get("management_reconciliation") if management else None
    public_tasks = decision.get("public_opportunity_tasks") or [] if management else []
    if public_tasks:
        proof = (reconciliation or {}).get("public_task_projection") or {}
        if (not proof.get("passed") or proof.get("mode") != "native_deterministic"
                or proof.get("source_fingerprint") != context.get("snapshot_sha256")
                or proof.get("task_ids") != sorted(t.get("id") for t in public_tasks)
                or any(t.get("execution") != "internal_review_only" or t.get("outreach_authorized") is not False
                       or t.get("decision") != "HOLD" for t in public_tasks)):
            return _blocked("public_task_projection_unverified")
    item = (reconciliation or decision.get('next_action') or {}).get('work_item')
    if management and (not item or item.get("subject") != MANAGEMENT_SUBJECT
            or item.get("kind") != "internal" or event.get("source_ref") != workbook
            or context.get("source_freshness") != "verified_same_version"
            or reconciliation.get("source_version") != context.get("source_version")
            or reconciliation.get("lead_review") != context.get("lead_review")
            or not re.fullmatch(r"[0-9a-f]{64}", item.get("evidence", {}).get("note_sha256", ""))):
        return _blocked("invalid_management_reconciliation")
    if not item or item.get('disposition') == 'completed':
        return _blocked('no_existing_open_work_item')
    if not re.fullmatch(r'[0-9a-f]{64}', event['fingerprint']):
        return _blocked('invalid_event_fingerprint')

    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.service_account import Credentials

    info = json.loads(raw)
    if info.get('type') != 'service_account' or info.get('token_uri') != 'https://oauth2.googleapis.com/token':
        return _blocked('invalid_writer_credentials')
    marker = f"[ashbel-event:{event['fingerprint']}]"
    kind = ('עדכון לקוח' if event['event_type'] == 'customer.updated' else
            'עדכון רכש פנימי' if event['event_type'] == 'supplier.updated' else 'קליטת הצעה')
    summary = f'{kind} עבר בדיקה פנימית. המשך בהתאם לפעולה ולמועד ברשומה.'
    if management:
        quality = reconciliation["lead_review"]
        keys = ("identified_records", "active_unclosed_records", "missing_next_action",
                "missing_followup_date", "dated_due_today", "dated_overdue")
        if any(type(quality.get(key)) is not int or quality[key] < 0 for key in keys):
            return _blocked("invalid_management_counts")
        summary = (f"בקרת נתוני לידים פנימית: {quality['identified_records']} מזוהים; "
                   f"{quality['active_unclosed_records']} לא מסומנים כסגורים; "
                   f"חסרות פעולות המשך ב-{quality['missing_next_action']}, "
                   f"חסרים מועדים ב-{quality['missing_followup_date']}; "
                   f"{quality['dated_due_today']} מתוארכים להיום, {quality['dated_overdue']} בעבר. "
                   f"גרסת CRM {context['source_version']}. "
                   "חסר אינו אפס; לא הוסקה פעילות חיצונית ולא שונה מועד.")
        request_id = (event.get("facts") or {}).get("project_request_id")
        if request_id:
            if (reconciliation.get("project_request_id") != request_id
                    or not re.fullmatch(r"[0-9a-f]{32}", request_id)
                    or not re.fullmatch(r"[0-9a-f-]{32,36}", str(reconciliation.get("trace_id", "")))):
                return _blocked("invalid_project_review_receipt")
            roles = reconciliation.get("executed_roles")
            if not isinstance(roles, list) or not roles or any(
                    not isinstance(role, str) or not re.fullmatch(r"[a-z_]+", role) for role in roles):
                return _blocked("invalid_project_review_roles")
            summary += (f" בקשת פרויקט {request_id}; trace {reconciliation['trace_id']}; "
                        f"מחלקות דטרמיניסטיות: {', '.join(roles)}; "
                        "מבקר דטרמיניסטי עבר. "
                        + ("מודל מומחים ו־QA נפרד תועדו כייעוץ מאומת בלבד."
                           if reconciliation.get("ai_specialists_status") == "qa_verified_advice_only"
                           else "אין הוכחת הפעלת מודל.")
                        + " אין פעולה חיצונית.")
    if review := decision.get('supplier_review'):
        manufacturing, market = review['manufacturing'], review['market']
        installation_low, installation_high = review['installation']
        cost_low, cost_high = review['scenario']['manufacturing_plus_installation']
        gap_low, gap_high = review['scenario']['gap_before_other_costs']
        summary = (
            f"בדיקת ספקים פנימית (₪ לפני מע״מ). ייצור בעל פה {manufacturing['oral_ils_ex_vat']:,}, "
            f"פתיחה {manufacturing['opening_ils_ex_vat']:,}, אומדן {manufacturing['estimate_ils_ex_vat']:,}. "
            f"פער {manufacturing['estimate_gap_pct']:.1f}%, יחס {manufacturing['calibration_ratio_only']:.3f} לכיול בלבד. "
            f"התקנה באומדן {installation_low:,}–{installation_high:,}, יחד {cost_low:,}–{cost_high:,}. "
            f"השוואות מכירה {market['market_quote']:,} ו־{market['market_floor']:,}, תכולה טרם אומתה. "
            f"בתרחיש מכירה {market['scenario_sale']:,}, פער {gap_low:,}–{gap_high:,} לפני יתר העלויות. "
            f"החלטה: {decision['summary']}"
        )
    if event['source_ref'] in {'ashbelos:owner-console', 'ashbelos:owner-telegram'}:
        owner_update = event['facts'].get('owner_update')
        if (not isinstance(owner_update, str) or not 1 <= len(owner_update) <= 1800
                or len(owner_update.splitlines()) != 1 or '[ashbel-event:' in owner_update.lower()):
            return _blocked('invalid_owner_update')
        summary = f'עדכון בעלים: {owner_update} | החלטת מנכ״ל: {decision["summary"]}'
    url = f'https://sheets.googleapis.com/v4/spreadsheets/{workbook}'
    work_range = quote(WORK_RANGE, safe='')
    credentials = Credentials.from_service_account_info(info, scopes=[SHEETS_SCOPE])
    with AuthorizedSession(credentials) as session:
        response = session.get(url, params={'fields': 'sheets.properties(sheetId,title)'},
                               timeout=(5, 15), allow_redirects=False)
        response.raise_for_status()
        target = [sheet.get('properties', {}).get('sheetId') for sheet in response.json().get('sheets', [])
                  if sheet.get('properties', {}).get('title') == 'תור עבודה']
        if target != [int(sheet_id)]:
            return _blocked('work_sheet_id_mismatch')

        def read_rows():
            response = session.get(f'{url}/values/{work_range}',
                                   params={'valueRenderOption': 'FORMULA'},
                                   timeout=(5, 15), allow_redirects=False)
            response.raise_for_status()
            return response.json().get('values', [])

        def replace(request):
            response = session.post(f'{url}:batchUpdate', json={'requests': [{'findReplace': request}]},
                                    timeout=(5, 15), allow_redirects=False)
            response.raise_for_status()
            replies = response.json().get('replies') or [{}]
            return replies[0].get('findReplace', {}).get('occurrencesChanged', 0)

        if management:
            # The existing note must be plain text and unconstrained. Read the
            # target's native metadata before modifying it; don't remove validation.
            expected_range = item.get("evidence", {}).get("range", "")
            match = re.fullmatch(r"'תור עבודה'!A([0-9]+):H\1", expected_range)
            if not match:
                return _blocked("invalid_management_target")
            row = int(match.group(1))
            cell_response = session.get(url, params={
                "ranges": f"'תור עבודה'!F{row}",
                "fields": "sheets(properties(sheetId),data(startRow,startColumn,rowData(values(userEnteredValue,dataValidation))))",
                "includeGridData": "true",
            }, timeout=(5, 15), allow_redirects=False)
            cell_response.raise_for_status()
            sheets = cell_response.json().get("sheets") or []
            if len(sheets) != 1 or sheets[0].get("properties", {}).get("sheetId") != int(sheet_id):
                return _blocked("management_target_unverified")
            data = sheets[0].get("data") or []
            if len(data) != 1 or data[0].get("startRow") != row - 1 or data[0].get("startColumn") != 5:
                return _blocked("management_target_unverified")
            records = data[0].get("rowData") or []
            cells = records[0].get("values") or [] if len(records) == 1 else []
            if (len(cells) != 1 or cells[0].get("dataValidation")
                    or not isinstance(cells[0].get("userEnteredValue", {}).get("stringValue"), str)):
                return _blocked("management_target_not_plain_text")
        receipt = _append_once(read_rows, replace, int(sheet_id), item['subject'],
                               item.get('evidence', {}).get('range'), marker, summary,
                               expected_note_sha256=(item.get('evidence', {}).get('note_sha256')
                                                     if management else None),
                               expected_project_request=((event.get("facts") or {}).get("project_request_id")
                                                         if management else None),
                               public_tasks=public_tasks,
                               public_tasks_only=bool((reconciliation or {}).get("public_tasks_only")))
        # Calendar is a separate verified side effect of an already verified CRM
        # change. Never report it as synchronized when the provider is unconnected.
        if receipt['status'] == 'verified' and not management:
            from services.integrations import calendar
            # Preserve existing source_writeback receipt shape when the owner
            # has not connected a calendar. Do not fabricate a failed sync.
            if calendar.GOOGLE_CALENDAR_TOKEN or calendar._service_account_calendar_configured():
                receipt['calendar_sync'] = calendar.sync_owner_work_item(item)
        return receipt
