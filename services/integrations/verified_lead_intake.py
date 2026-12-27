"""Canonical CRM intake from an independently verified inbound receipt.

No outbound effects; never retry an uncertain append. The existing business
event inbox supplies a durable one-attempt claim, not a second CRM.
"""
import hashlib
import re
import unicodedata

HEADERS = ("עדיפות", "סטטוס", "תאריך פעולה", "שלב בנייה", "חודש", "אזור ויישוב",
           "מה ביקש", "שם הלקוח", "לחיוג", "WhatsApp", "פעולה הבאה", "סיכום ומעקב",
           "מזהה ליד", "אזור", "איש קשר לפי המקור", "טלפון", "דוא״ל", "סוג עבודה שזוהה",
           "דירוג רלוונטיות", "תאריך שיחה אחרונה", "חומר שהתקבל", "חומר שיווקי שנשלח",
           "מצב הצעת מחיר", "סכום הצעה", "קישור לתיקיית לקוח", "הערות / מעקב מקור",
           "קובץ מקור", "שורת מקור", "קישור למקור", "יישוב מקור", "שם לקוח מקור",
           "סוג ישות", "קטגוריית מקור", "תאריך איתור", "סוג פרויקט", "צורך באלומיניום",
           "איכות הזדמנות", "רמת ביטחון", "הרשאת פנייה", "סטטוס אימות מקור",
           "תאריך פרסום מקור", "מפתח מקור חיצוני", "מצב אירוע/סנכרון", "מזהה אירוע")
BUSINESS_PHONE = "972552523454"

def phone(value):
    value = str(value or "").strip()
    if not re.fullmatch(r"\+?[0-9][0-9 ()-]{6,24}",value):
        return ""
    digits = re.sub(r"\D", "", value)
    if digits.startswith("00972"):
        digits = digits[2:]
    if digits.startswith("0"):
        digits = "972" + digits[1:]
    return digits if re.fullmatch(r"972[1-9][0-9]{8}", digits) else ""

def norm(value):
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())

def literal(v, limit):
    return isinstance(v, str) and 0 < len(v.strip()) <= limit and not v.lstrip().startswith(("=", "+", "-", "@")) and not any(ord(c)<32 for c in v)

def blocked(reason):
    return {"status": "blocked", "reason": reason, "crm_written": False, "sent_outreach": False}

def prepare(receipt, name, city, need, day):
    # The caller must obtain the receipt from the signed provider message store,
    # not from request JSON or an unverified public research lead.
    if (receipt.get("channel") != "whatsapp" or receipt.get("display_phone") != BUSINESS_PHONE
            or not receipt.get("verified") or not literal(receipt.get("id"), 120)
            or not phone(receipt.get("sender")) or not literal(name, 160)
            or not literal(city, 160) or not literal(need, 1000)):
        raise ValueError("unverified_intake")
    sender = phone(receipt["sender"])
    if sender == BUSINESS_PHONE:
        raise ValueError("sender_is_business")
    source_key = "whatsapp:" + hashlib.sha256(receipt["id"].encode()).hexdigest()
    identity = hashlib.sha256(sender.encode()).hexdigest()
    lead_id = "ASH-IN-" + identity[:24]
    row = [""] * len(HEADERS)
    fields = {1:"חדש",5:city.strip(),6:need.strip(),7:name.strip(),10:"בדיקת התאמה והמשך פנימי",
              11:"פנייה נכנסת; ללא פנייה חוזרת או התחייבות",12:lead_id,14:name.strip(),
              15:"0"+sender[3:],29:city.strip(),30:name.strip(),31:"לקוח",32:"WhatsApp נכנס",
              33:day.isoformat(),38:"נדרש אישור לפנייה",39:"אסמכתת הודעה חתומה; נתוני ליד נבדקו",
              41:source_key}
    for i,v in fields.items(): row[i]=v
    return {"row":row,"identity":identity,"source_key":source_key,"lead_id":lead_id}

def inspect(rows, candidate):
    if not isinstance(rows, list) or not rows or tuple(rows[0]) != HEADERS:
        return blocked("crm_schema_unverified")
    proposed = candidate["row"]
    exact, matches = [], []
    for number, raw in enumerate(rows[1:], 2):
        if not isinstance(raw, list) or len(raw)>len(HEADERS):
            return blocked("crm_row_invalid")
        row = raw + [""]*(len(HEADERS)-len(raw))
        if row[41] == candidate["source_key"] or row[12] == candidate["lead_id"]:
            exact.append((number,row))
        elif ((phone(row[15]) and phone(row[15]) == phone(proposed[15]))
              or (norm(row[7]) == norm(proposed[7]) and norm(proposed[5]) in {norm(row[5]),norm(row[29])})):
            matches.append((number,row))
    if len(exact)==1 and not matches:
        n,r=exact[0]
        if (r[41] == candidate["source_key"] and r[12] == candidate["lead_id"]
                and phone(r[15]) == phone(proposed[15]) and norm(r[7])==norm(proposed[7])
                and norm(r[5])==norm(proposed[5])):
            return {"status":"verified","lead_id":r[12],"row":n,"crm_written":False,
                    "sent_outreach":False,"replayed":True}
    if exact or matches:
        return blocked("existing_or_ambiguous_lead_requires_review")
    return {"status":"absent"}

def intake(candidate, read_rows, append_row, claim):
    """Read/claim/read/append once/readback; recovery only reads the source."""
    try:
        existing=inspect(read_rows(),candidate)
        if existing["status"]!="absent": return existing
        won=claim(candidate)
        if not won:
            replay=inspect(read_rows(),candidate)
            return replay if replay["status"]!="absent" else blocked("claim_exists_no_verified_row")
        fresh=inspect(read_rows(),candidate)
        if fresh["status"]!="absent": return fresh
        try:
            append_row(candidate["row"])
        except Exception:
            # The provider might have committed before a transport failure.
            pass
        try:
            rows=read_rows()
        except Exception:
            return {**blocked("append_readback_unavailable"),"crm_written":None}
        result=inspect(rows,candidate)
        if result["status"]=="verified":
            actual=rows[result["row"]-1]
            if all(i<len(actual) and actual[i]==v for i,v in enumerate(candidate["row"]) if v):
                return {**result,"crm_written":True,"replayed":False}
            return {**blocked("append_readback_fields_mismatch"), "crm_written":None}
        return {**blocked("append_outcome_unverified_no_retry"), "crm_written":None}
    except Exception:
        return blocked("intake_source_or_claim_unavailable")

def canonical_whatsapp_intake(data):
    """Internal authenticated API path, no new permission or provider call that sends."""
    import datetime as dt
    import json
    import os
    import uuid
    from urllib.parse import quote
    from zoneinfo import ZoneInfo
    if (data.get("reviewed") is not True
            or os.getenv("ASHBEL_CRM_WRITEBACK_ENABLED", "").lower() != "true"):
        return blocked("review_or_writeback_disabled")
    try:
        from api.routes.webhooks import _configured_phone, _configured_display_phone, signed_webhook_ready
        from services.integrations.whatsapp_client import WHATSAPP_API_URL
        from services.storage.db import get_session
        from services.storage.models.message import MessageModel
        from services.business_events.runtime import ingest_event
        from services.integrations.business_source import load_business_context
        from services.integrations.governing_spec import load_governing_spec
        from google.oauth2.service_account import Credentials
        from google.auth.transport.requests import AuthorizedSession
        import requests

        msg_id = data.get("provider_message_id")
        if not literal(msg_id,120) or not signed_webhook_ready() or _configured_display_phone()!=BUSINESS_PHONE:
            return blocked("signed_business_receipt_required")
        phone_id = _configured_phone()
        local_id = str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:whatsapp:inbound:"+msg_id))
        with get_session() as session:
            record = session.get(MessageModel,local_id)
            if (record is None or record.channel!="whatsapp" or record.direction!="inbound"
                    or record.status!="received" or record.provider_message_id!=msg_id
                    or not record.body or len(record.body)>65536):
                return blocked("signed_business_receipt_required")
            meta=json.loads(record.raw_payload or "{}")
            if meta.get("phone_id")!=phone_id or meta.get("display_phone")!=BUSINESS_PHONE:
                return blocked("signed_business_receipt_scope_unverified")
        # Independent read against Meta using the existing token. No migration,
        # update, messaging or configuration change; do not expose credentials.
        a=os.getenv("WA_ACCESS_TOKEN","").strip()
        b=os.getenv("WHATSAPP_ACCESS_TOKEN","").strip()
        if not (a or b) or (a and b and a!=b):
            return blocked("meta_read_access_unavailable")
        response=requests.get(WHATSAPP_API_URL+"/"+phone_id,
                              params={"fields":"id,display_phone_number"},
                              headers={"Authorization":"Bearer "+(a or b)},
                              timeout=(5,12),allow_redirects=False)
        response.raise_for_status()
        mapping=response.json()
        if mapping.get("id")!=phone_id or phone(mapping.get("display_phone_number"))!=BUSINESS_PHONE:
            return blocked("meta_phone_binding_unverified")
        today=dt.datetime.now(ZoneInfo("Asia/Jerusalem")).date()
        candidate=prepare({"id":msg_id,"sender":meta.get("sender"),"channel":"whatsapp",
                           "display_phone":BUSINESS_PHONE,"verified":True},
                          data.get("name"),data.get("city"),data.get("need"),today)
        context=load_business_context()
        policy=load_governing_spec()
        workbook=os.getenv("ASHBEL_SOURCE_SPREADSHEET_ID","")
        if (context.get("health")!="read_ok" or not context.get("snapshot_sha256")
                or context.get("source_freshness")!="verified_same_version"
                or context.get("spreadsheet_id")!=workbook or not re.fullmatch(r"[A-Za-z0-9_-]{20,150}",workbook)
                or policy.get("health")!="read_ok" or not policy.get("revision")):
            return blocked("canonical_source_or_policy_unverified")
        info=json.loads(os.getenv("ASHBEL_CRM_WRITEBACK_SERVICE_ACCOUNT_JSON",""))
        if info.get("type")!="service_account" or info.get("token_uri")!="https://oauth2.googleapis.com/token":
            return blocked("writer_credentials_untrusted")
        credentials=Credentials.from_service_account_info(info,scopes=["https://www.googleapis.com/auth/spreadsheets"])
        url="https://sheets.googleapis.com/v4/spreadsheets/"+workbook
        values_url=url+"/values/"+quote("'לידים'!A:AR",safe="")
        with AuthorizedSession(credentials) as session:
            def read_rows():
                r=session.get(values_url,params={"valueRenderOption":"FORMATTED_VALUE"},
                              timeout=(5,15),allow_redirects=False)
                r.raise_for_status()
                rows=r.json().get("values")
                if not isinstance(rows,list) or len(rows)>10000:
                    raise ValueError("bounded_source_required")
                return rows
            def append_row(row):
                r=session.post(values_url+":append",params={"valueInputOption":"RAW","insertDataOption":"INSERT_ROWS"},
                               json={"values":[row]},timeout=(5,15),allow_redirects=False)
                r.raise_for_status()
            def claim(item):
                # Existing inbox unique key prevents concurrent reattempts for
                # the same sender, including after a process restart.
                result=ingest_event({"source":"canonical_lead_intake",
                    "source_event_id":item["identity"],"source_ref":item["source_key"],
                    "event_type":"message.received","occurred_at":dt.datetime.now(dt.timezone.utc).isoformat(),
                    "facts":{"lead_id":item["lead_id"]}},intake_claim=True)
                return result.get("status")=="write_claimed" and result.get("duplicate") is False
            # Serialize across different sender identities as well, so two
            # concurrent app requests cannot both pass the same project check.
            from sqlalchemy import text
            from services.storage.db import engine
            if engine.url.get_backend_name()!="postgresql":
                return blocked("durable_production_serialization_unavailable")
            with engine.begin() as connection:
                locked=connection.execute(text("SELECT pg_try_advisory_xact_lock(41926357)")).scalar()
                if not locked:
                    return blocked("crm_intake_busy_retry_readback")
                return intake(candidate,read_rows,append_row,claim)
    except Exception:
        return blocked("intake_source_or_policy_unavailable")
