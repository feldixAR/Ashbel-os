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

def prepare_gmail(receipt,name,city,need,day):
    """Create a canonical candidate only from the verified mailbox receipt."""
    from services.integrations.gmail_listener import BUSINESS_ACCOUNT
    address=receipt.get("email")
    if (receipt.get("channel")!="gmail" or receipt.get("account")!=BUSINESS_ACCOUNT
            or receipt.get("verified") is not True or not literal(receipt.get("id"),120)
            or not isinstance(address,str) or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",address)
            or address.casefold()==BUSINESS_ACCOUNT or not literal(name,160)
            or not literal(city,160) or not literal(need,1000)):
        raise ValueError("unverified_gmail_intake")
    address=address.strip().casefold()
    sender=phone(receipt.get("phone"))
    if sender==BUSINESS_PHONE:
        sender=""
    source_key="gmail:"+hashlib.sha256(receipt["id"].encode()).hexdigest()
    identity=hashlib.sha256((sender or "email:"+address).encode()).hexdigest()
    lead_id="ASH-IN-"+identity[:24]
    row=[""]*len(HEADERS)
    fields={1:"חדש",5:city.strip(),6:need.strip(),7:name.strip(),10:"בדיקת התאמה והמשך פנימי",
            11:"פנייה נכנסת; ללא פנייה חוזרת או התחייבות",12:lead_id,14:name.strip(),
            15:"0"+sender[3:] if sender else "",16:address,29:city.strip(),30:name.strip(),
            31:"לקוח",32:"Gmail נכנס",33:day.isoformat(),38:"נדרש אישור לפנייה",
            39:"אסמכתת Gmail נכנסת; פרטי ליד נבדקו",41:source_key}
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
              or (norm(row[16]) and norm(row[16]) == norm(proposed[16]))
              or (norm(row[7]) == norm(proposed[7]) and norm(proposed[5]) in {norm(row[5]),norm(row[29])})):
            matches.append((number,row))
    if len(exact)==1 and not matches:
        n,r=exact[0]
        if (r[41] == candidate["source_key"] and r[12] == candidate["lead_id"]
                and phone(r[15]) == phone(proposed[15])
                and (not proposed[16] or norm(r[16])==norm(proposed[16]))
                and norm(r[7])==norm(proposed[7])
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

def reply_target(rows, receipt, requested_id):
    """Only a unique, exact canonical phone match may receive a reply note."""
    if not isinstance(rows, list) or not rows or tuple(rows[0]) != HEADERS:
        return blocked("crm_schema_unverified")
    sender = phone(receipt.get("sender"))
    if (receipt.get("verified") is not True or receipt.get("display_phone") != BUSINESS_PHONE
            or receipt.get("channel") != "whatsapp" or not sender or sender == BUSINESS_PHONE
            or not literal(receipt.get("id"), 120) or not literal(requested_id, 70)):
        return blocked("reply_receipt_or_target_invalid")
    candidates = []
    for n, raw in enumerate(rows[1:], 2):
        if not isinstance(raw, list) or len(raw) > len(HEADERS):
            return blocked("crm_row_invalid")
        row = raw + [""] * (len(HEADERS) - len(raw))
        if phone(row[15]) == sender:
            candidates.append((n, row))
    if len(candidates) != 1:
        return blocked("reply_lead_missing_or_ambiguous")
    number, row = candidates[0]
    if row[12] != requested_id or not row[7] or sum(
            len(r) > 12 and r[12] == requested_id for r in rows[1:]) != 1:
        return blocked("reply_lead_identity_unverified")
    return {"status": "matched", "row": number, "lead_id": requested_id, "note": row[11], "cells": row}


# An explicit no-contact receipt stays in the canonical CRM history.
# Unlike a plain commercial refusal, it blocks all contact recommendations.
_NO_CONTACT_MARKER = re.compile(r"\[ashbel-(?:no-contact|contact-hold):[0-9a-f]{64}\]")


def contact_suppressed(note):
    return bool(_NO_CONTACT_MARKER.search(str(note or "")))


def contact_suppression_state(note):
    value=str(note or "")
    if re.search(r"\[ashbel-no-contact:[0-9a-f]{64}\]",value):
        return "revoked"
    if re.search(r"\[ashbel-contact-hold:[0-9a-f]{64}\]",value):
        return "review_hold"
    return None


def signed_contact_stop_since(recipient, phone_id, baseline_timestamp, *, db_session=None):
    """Read current signed inbox before any provider POST, including replies
    whose CRM note may be delayed. Ambiguous identity or unavailable history
    cannot become permission. No provider network request or new state.
    """
    import json
    from contextlib import nullcontext
    import uuid
    from services.storage.db import get_session
    from services.storage.models.message import MessageModel
    if type(baseline_timestamp) is not int:
        return True
    try:
        with (nullcontext(db_session) if db_session is not None else get_session()) as session:
            rows=(session.query(MessageModel).filter_by(channel="whatsapp",direction="inbound")
                  .filter(MessageModel.raw_payload.contains(recipient)).limit(1001).all())
            if len(rows)>1000:
                return True
            for row in rows:
                if not row.provider_message_id or row.status!="received":
                    continue
                try:
                    meta=json.loads(row.raw_payload or "{}")
                except (ValueError,TypeError):
                    continue
                if (not isinstance(meta,dict) or meta.get("sender")!=recipient or meta.get("phone_id")!=phone_id
                        or meta.get("display_phone")!=BUSINESS_PHONE
                        or row.id!=str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:whatsapp:inbound:"+row.provider_message_id))):
                    continue
                if classify_verified_reply(row.body)["disposition"] in {"opt_out","contact_hold","refused","wrong_contact"}:
                    stamp=meta.get("provider_timestamp")
                    if type(stamp) is not int or stamp>=baseline_timestamp:
                        return True
        return False
    except Exception:
        return True


def classify_verified_reply(body):
    """Conservative lexical triage of the signed body, never the owner summary.
    No inference of attachment receipt, booked appointment or consent.
    """
    value = norm(body)
    # Courtesy modifiers ("אם אפשר", "בבקשה") strengthen rather than
    # negate a stop-contact request. Quoted or hypothetical requests remain
    # blocked pending review rather than irreversibly classified as opt-out.
    stop = (r"אל תפנו אלי[י]?|אל תצרו (?:איתי |עמי )?קשר|נא להסיר אותי|"
            r"(?:תפסיקו|תפסיק|תפסיקי|הפסיקו|הפסק) (?:לפנות|לשלוח)(?: אלי[י]?| לי)?|"
            r"(?:תורידו|תוריד|תסירו|תסיר|הסר|הסירו) אותי (?:מהרשימה|מרשימת)|לא (?:רוצה שיפנו|לפנות) אלי[י]?|"
            r"אל תשלחו לי (?:עוד |יותר )?הודעות|אל תשלחו לי הודעות נוספות|"
            r"לא (?:רוצה|מעוניי[נן]ת?) (?:לקבל|שתשלחו לי) (?:עוד |יותר )?(?:הודעות|פניות)|"
            r"(?:נא |בבקשה )?לא לשלוח לי (?:עוד |יותר )?(?:הודעות|פניות)|"
            r"אל (?:תתקשרו|תתקשר|תכתבו|תכתוב|תשלחו|תפנו) (?:אלי[י]?|לי)(?: שוב| יותר| עוד)?|"
            r"(?:אל|לא) (?:לפנות|ליצור קשר|להתקשר)(?: אלי[י]?| איתי)?(?: שוב| יותר)?[.!]?$|"
            r"do not contact me|don[’']t contact me|stop (?:messaging|contacting) me|stop all communication|unsubscribe|"
            r"remove me from (?:the |your )?(?:list|mailing list)")
    hypothetical = bool(re.search(r"למשל|דוגמה|אמר ש|כתב ש|שאל אם|אם הוא |אם היא |example|hypothetical|he said|she said",value))
    if re.search(stop,value):
        return {"disposition":"contact_hold" if hypothetical else "opt_out", "next_action":"suppress_contact"}
    rules = (
        ("refused", r"לא מעוניי[נן]|לא רלוונטי|כבר סגר(?:נו|תי)|לא תודה|not interested|no thanks", "record_refusal_review"),
        ("wrong_contact", r"לא אני (?:האחראי|מטפל|מקבל החלטות)|(?:אני |זה )?לא (?:הכתובת|האיש הנכון|איש הקשר|האחראי|מטפל בזה)|(?:יש לפנות|צריך לפנות|תפנו) (?:ל|אל )[^ ]+|wrong person|not my department|wrong number", "verify_decision_maker_internally"),
        ("meeting_reported", r"(?:מאשר(?:ת)?|מסכים|מסכימה|קבענו) (?:את )?(?:הפגישה|פגישה)|meeting confirmed", "verify_meeting_agreement"),
        ("meeting_proposed", r"(?:נקבע|בואו נקבע|אפשר לתאם|אפשר לקבוע|אשמח ל|מעוניין ב)\s*פגישה|let.s meet", "review_meeting_request"),
        ("spec_requested", r"(?:שלחו|תשלחו|נא לשלוח|אפשר לקבל|אשמח לקבל)\s*(?:לי |לנו )?(?:את )?(?:המפרט|מפרט|תוכניות|תכניות|כתב כמויות|כתב הכמויות|הצעת מחיר)|please send (?:the )?(?:plans|specifications|quote)", "review_document_or_quote_request"),
        ("spec_reported", r"(?:מצורף|מצורפת|שלחתי|מצרף)\s*(?:את )?(?:המפרט|מפרט|תוכניות|תכניות|כתב כמויות|כתב הכמויות)", "verify_document_receipt"),
        ("needs_details", r"(?:אפשר|רוצה|אשמח)\s*(?:לקבל |לשמוע )?(?:פרטים|מידע נוסף)|more details", "review_requested_details"),
        ("interested", r"אני מעוניי[נן]|אנחנו מעוניינים|נשמח להתקדם|interested in", "review_next_business_step"),
    )
    for kind, pattern, action in rules:
        if re.search(pattern, value):
            if hypothetical:
                return {"disposition": "unknown", "next_action": "review_reply_internally"}
            return {"disposition": kind, "next_action": action}
    return {"disposition": "unknown", "next_action": "review_reply_internally"}


def classify_reply_evidence(receipt):
    """Classify only verified source evidence, never an owner's characterization.

    A signed attachment reference proves the provider offered a file, not that
    we received its bytes or that it is an approved specification. Meeting
    agreement is separately bound to an approved prior proposal in the inbox.
    """
    classified = classify_verified_reply(receipt.get("body", ""))
    if classified["disposition"] in {"opt_out", "contact_hold", "refused", "wrong_contact"}:
        return classified
    attachment = receipt.get("document")
    if attachment:
        from services.integrations.stage2_progression import verified_spec_evidence
        evidence = verified_spec_evidence(receipt)
        if evidence:
            return {"disposition":"spec_received", "next_action":"review_received_specification",
                    "document_evidence": evidence}
        from services.integrations.stage2_progression import is_spec_document
        return ({"disposition":"spec_reported", "next_action":"verify_document_receipt"} if is_spec_document(receipt)
                else {"disposition":"document_reported","next_action":"review_received_attachment"})
    from services.integrations.stage2_progression import verified_meeting_evidence
    meeting = verified_meeting_evidence(receipt)
    if meeting:
        return {"disposition":"meeting_agreed", "next_action":"prepare_agreed_meeting_calendar",
                "meeting_evidence":meeting}
    return classified


def record_reply(receipt, requested_id, summary, read_rows, replace_note):
    """One CRM note, evidence-linked, without changing the stage or sending.

    Provider text remains in the existing signed message store. The owner
    supplies an explicitly reviewed summary, not a simulated customer action.
    """
    if not literal(summary, 1000) or "[ashbel" in summary.casefold() or "|" in summary:
        return blocked("reply_summary_invalid")
    if (not isinstance(receipt, dict) or not literal(receipt.get("id"),120)
            or not isinstance(receipt.get("body"), str)
            or (not receipt["body"] and not receipt.get("document"))):
        return blocked("reply_source_content_unverified")
    marker = "[ashbel-wa-reply:" + hashlib.sha256(receipt["id"].encode()).hexdigest() + "]"
    digest = hashlib.sha256(receipt["body"].encode()).hexdigest()
    line = marker + " אסמכתת WhatsApp נכנסת; תקציר שנבדק: " + summary.strip() + " | sha256:" + digest
    classification = classify_reply_evidence(receipt)
    if classification["disposition"] != "unknown":
        line += " | disposition:" + classification["disposition"]
    if proof := classification.get("document_evidence"):
        line += " | document:" + proof["sha256"] + ":" + str(proof["byte_count"])
    if meeting := classification.get("meeting_evidence"):
        line += " | meeting:" + meeting["date"] + "T" + meeting["time"] + ":" + meeting["proposal_sha256"]
    stamp=receipt.get("provider_timestamp")
    if type(stamp) is int and 0 < stamp < 4102444800:
        line += " | receipt_timestamp:" + str(stamp)
    if classification["disposition"] in {"opt_out","contact_hold","refused","wrong_contact"}:
        marker_kind = "no-contact" if classification["disposition"]=="opt_out" else "contact-hold"
        line += " [ashbel-"+marker_kind+":" + hashlib.sha256(receipt["id"].encode()).hexdigest() + "]"
    result = _record_evidence_note(receipt, requested_id, marker, line, read_rows, replace_note)
    return {**result, **classification, "provider_timestamp":stamp, "contact_suppressed": classification["disposition"] in {"opt_out","contact_hold","refused","wrong_contact"}} if result["status"] == "verified" else result


def _record_evidence_note(receipt, requested_id, marker, line, read_rows, replace_note):
    """Reuse the same identity/CAS/readback rule for inbound and outbound notes."""
    attempted = False
    try:
        rows = read_rows()
        target = reply_target(rows, receipt, requested_id)
        if target["status"] != "matched":
            return target
        if any(n != target["row"] and len(r)>11 and marker in str(r[11])
               for n,r in enumerate(rows[1:],2)):
            return blocked("reply_receipt_already_linked_elsewhere")
        old = target["note"]
        if not isinstance(old, str) or old.lstrip().startswith("="):
            return blocked("reply_note_not_safe_for_cas")
        if marker in old:
            if old.count(marker) == 1 and line in old.splitlines():
                return {"status": "verified", "lead_id": requested_id, "row": target["row"],
                        "replayed": True, "crm_written": False, "sent_outreach": False,
                        "marker": marker, "next_action": "review_reply_internally"}
            return blocked("reply_receipt_conflict")
        if old and sum(len(r)>11 and r[11]==old for r in rows[1:]) != 1:
            return blocked("reply_note_identity_ambiguous")
        updated = old + "\n" + line if old else line
        if len(updated) > 36000:
            return blocked("reply_note_limit")
        attempted = True
        try:
            replace_note(target["row"], old, updated, target["cells"])
        except Exception:
            pass  # possible committed write; independent readback is decisive
        actual = reply_target(read_rows(), receipt, requested_id)
        expected = list(target["cells"]); expected[11] = updated
        if (actual["status"] == "matched" and actual["cells"] == expected):
            return {"status": "verified", "lead_id": requested_id, "row": actual["row"],
                    "replayed": False, "crm_written": True, "sent_outreach": False,
                    "marker": marker, "next_action": "review_reply_internally"}
        return {**blocked("reply_note_outcome_unverified"), "crm_written": None}
    except Exception:
        return {**blocked("reply_source_or_readback_unverified"), "crm_written": None if attempted else False}


def record_accepted_reply(receipt, result, read_rows, replace_note):
    """Record actual provider acceptance, not delivery, in the existing CRM.

    Never infer success from a claimed attempt or a missing provider receipt.
    Outbound and inbound evidence markers are distinct. Reconciliation may
    repeat the note read/write/readback but cannot repeat the provider POST.
    """
    if (result.get("status") != "accepted" or result.get("sent_outreach") is not True
            or not literal(result.get("lead_id"), 36)
            or not isinstance(result.get("message_record_id"), str)
            or not re.fullmatch(r"[a-f0-9-]{36}", result["message_record_id"])
            or not isinstance(result.get("provider_message_id"), str)
            or not re.fullmatch(r"wamid\.[A-Za-z0-9_+/=.-]{1,114}", result["provider_message_id"])
            or not isinstance(result.get("draft_sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", result["draft_sha256"])):
        return {**result, "crm_note_status":"not_verified"}
    marker = "[ashbel-wa-out:" + hashlib.sha256(result["provider_message_id"].encode()).hexdigest() + "]"
    line = (marker + " Meta קיבלה תשובת WhatsApp שאושרה; אין בכך ראיית מסירה."
            + " | message:" + result["message_record_id"] + " | sha256:" + result["draft_sha256"])
    note = _record_evidence_note(receipt, result["lead_id"], marker, line, read_rows, replace_note)
    return {**result, "crm_written": note.get("crm_written"),
            "crm_note_status": "verified" if note["status"] == "verified" else "unverified",
            "crm_note_marker": marker, "crm_note_reason": note.get("reason"),
            "next_action": "verify_delivery_and_followup"}


def register_reply_review(result, workbook, ingest_event, get_event):
    """Use the existing event inbox only after confirmed canonical note readback."""
    import datetime as dt
    if result.get("status") != "verified":
        return result
    marker = result.get("marker", "")
    lead_id = result.get("lead_id", "")
    if not re.fullmatch(r"\[ashbel-wa-reply:[0-9a-f]{64}\]", marker) or not literal(lead_id,70):
        return {**result,"review_event_status":"blocked_invalid_receipt"}
    facts = {"lead_id":lead_id,"reply_marker":marker,"contact_permission":"unverified"}
    if result.get("disposition") and result["disposition"] != "unknown":
        facts.update(reply_disposition=result["disposition"], reply_next_action=result["next_action"])
        if result.get("document_evidence"):
            facts["reply_document_evidence"]=result["document_evidence"]
        if result.get("meeting_evidence"):
            facts["reply_meeting_evidence"]=result["meeting_evidence"]
        if result.get("contact_suppressed") is True:
            facts["contact_permission"] = "revoked" if result["disposition"]=="opt_out" else "review_hold"
    stamp=result.get("provider_timestamp")
    occurred_at=(dt.datetime.fromtimestamp(stamp,dt.timezone.utc).isoformat()
                 if type(stamp) is int and 0 < stamp < 4102444800 else dt.datetime.now(dt.timezone.utc).isoformat())
    if type(stamp) is int and 0 < stamp < 4102444800:
        facts["reply_provider_timestamp"]=stamp
    envelope = {"source":"canonical_whatsapp_reply","source_event_id":marker,
                "source_ref":workbook+"#lead:"+lead_id,"event_type":"message.received",
                "occurred_at":occurred_at,"facts":facts}
    try:
        event = ingest_event(envelope)
        stored = get_event(event["id"])
        if (not stored or stored.get("source")!=envelope["source"]
                or stored.get("source_event_id")!=marker
                or stored.get("source_ref")!=envelope["source_ref"] or stored.get("facts")!=facts):
            raise ValueError("reply_event_readback_conflict")
        return {**result,"review_event_id":event["id"],"review_event_status":stored.get("status"),
                "review_event_readback_verified":True}
    except Exception:
        # The CRM note is still verified. A replay attempts only the event again.
        return {**result,"review_event_status":"unverified","review_event_readback_verified":False}


def prepare_reply_approval(receipt, lead_id, draft_body, rows, event):
    """Bind an approval to the audited reply, exact recipient and exact draft.

    This prepares a draft only. A future sending capability must independently
    verify approval, Meta account binding and the current recipient again.
    """
    if (not isinstance(draft_body,str) or not 1<=len(draft_body.strip())<=3000
            or any(ord(c)<32 and c not in "\n\t" for c in draft_body)):
        return blocked("reply_draft_invalid")
    target=reply_target(rows,receipt,lead_id)
    if target["status"]!="matched":
        return target
    from services.integrations.business_source import contact_permission_state
    if (contact_suppressed(target["note"]) or contact_permission_state(target["cells"][38],target["cells"][1],target["cells"][39])=="blocked"
            or classify_verified_reply(receipt.get("body"))["disposition"] in {"opt_out","contact_hold","refused","wrong_contact"}):
        return blocked("contact_permission_revoked")
    marker="[ashbel-wa-reply:"+hashlib.sha256(receipt["id"].encode()).hexdigest()+"]"
    facts=(event or {}).get("facts") or {}
    output=(event or {}).get("output") or {}
    decision=output.get("ceo_decision") or {}
    linked=(decision.get("next_action") or {}).get("verified_reply_lead") or {}
    if (not event or event.get("source")!="canonical_whatsapp_reply"
            or event.get("source_event_id")!=marker or event.get("status")!="analyzed"
            or facts.get("lead_id")!=lead_id or facts.get("reply_marker")!=marker
            or str(target["note"]).count(marker)!=1
            or output.get("external_execution") is not False
            or (output.get("independent_auditor") or {}).get("passed") is not True
            or decision.get("requires_owner_approval") is not True
            or linked.get("lead_id")!=lead_id or linked.get("receipt")!=marker):
        return blocked("reply_review_or_receipt_unverified")
    return {"status":"draft_ready","sent_outreach":False,"crm_written":False,
            "details":{"lead_id":lead_id,"channel":"whatsapp","phone":phone(receipt["sender"]),
                       "business_phone":BUSINESS_PHONE,"draft_body":draft_body,
                       "draft_sha256":hashlib.sha256(draft_body.encode()).hexdigest(),
                       "reply_event_id":event["id"],"reply_marker":marker}}


def canonical_reply_outbound_result(row, details, approval_id, phone_id, *, clock=None):
    """Read an exact claimed reply; delivery requires a signed provider receipt."""
    import datetime as dt
    import json
    import time
    import uuid
    clock=clock or time.time
    message_id=str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:whatsapp:outbound-reply:"+details["reply_marker"]))
    unknown={"status":"outcome_unverified","reason":"do_not_retry_reconcile_provider",
        "message_record_id":message_id,"sent_outreach":None,"delivery_verified":False,"crm_written":False}
    metadata={"kind":"canonical_whatsapp_reply","approval_id":approval_id,
        "draft_sha256":details["draft_sha256"],"reply_event_id":details["reply_event_id"],
        "reply_marker":details["reply_marker"],"phone_id":phone_id,"display_phone":BUSINESS_PHONE,
        "recipient":details["phone"]}
    try:
        stored=json.loads(row.raw_payload or "{}")
        if (row.id!=message_id or row.channel!="whatsapp" or row.direction!="outbound"
                or row.lead_id!=details["lead_id"] or row.body!=details["draft_body"]
                or hashlib.sha256(row.body.encode()).hexdigest()!=details["draft_sha256"]
                or not isinstance(stored,dict) or {k:v for k,v in stored.items() if k not in
                    {"crm_note_status","crm_note_marker","signed_provider_status","pending_signed_provider_statuses"}}!=metadata):
            return {**unknown,"reason":"reply_already_claimed_by_different_draft"}
    except (AttributeError,TypeError,ValueError):
        return {**unknown,"reason":"reply_already_claimed_by_different_draft"}
    if row.status not in {"sent","delivered","read","failed"} or not isinstance(row.provider_message_id,str) or not re.fullmatch(
            r"wamid\.[A-Za-z0-9_+/=.-]{1,114}",row.provider_message_id):
        return unknown
    signed=stored.get("signed_provider_status") or {}
    try:
        accepted=dt.datetime.fromisoformat(row.sent_at_il)
        accepted_stamp=accepted.timestamp() if accepted.tzinfo is not None else None
        stamp=signed.get("provider_timestamp")
        valid_time=(accepted_stamp is not None and 0<accepted_stamp<=clock()+300 and type(stamp) is int
                    and accepted_stamp-300<=stamp<=clock()+300)
    except (ValueError,TypeError,AttributeError,OverflowError):
        valid_time=False
        accepted_stamp=None
    proven=bool(valid_time and signed.get("provider_message_id")==row.provider_message_id
        and signed.get("recipient")==details["phone"] and signed.get("phone_id")==phone_id
        and signed.get("status")==row.status)
    delivered=proven and row.status in {"delivered","read"}
    failed=proven and row.status=="failed"
    result={"status":"provider_failed" if failed else "accepted","message_record_id":message_id,
        "provider_message_id":row.provider_message_id,"provider_status":row.status if proven else "accepted",
        "lead_id":details["lead_id"],"draft_sha256":details["draft_sha256"],
        "sent_outreach":True,"delivery_verified":bool(delivered),"crm_written":False}
    if delivered:
        result.update(accepted_timestamp=accepted_stamp,delivery_timestamp=stamp)
    return result


def execute_verified_reply(data, receipt, rows, event, phone_id, send_text, *, now=None):
    """Exact, explicitly confirmed reply; persist one attempt in the existing inbox.

    A lost provider or database response is deliberately NOT retried. The
    owner can inspect the existing message record; absence of proof is not
    proof that a message was not sent.
    """
    import datetime as dt
    import json
    import time
    import uuid
    from zoneinfo import ZoneInfo
    from sqlalchemy.exc import IntegrityError
    from services.storage.db import get_session
    from services.storage.models.approval import ApprovalModel
    from services.storage.models.message import MessageModel

    clock = now or time.time
    approval_id = data.get("approval_id")
    digest = data.get("draft_sha256")
    action = data.get("action")
    if (action not in ("send", "reconcile")
            or (action == "send" and (data.get("confirm_send") is not True
                                      or data.get("confirm_customer_consent") is not True))
            or not isinstance(approval_id, str) or not re.fullmatch(r"[a-f0-9-]{36}", approval_id)
            or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
        return blocked("exact_send_and_customer_consent_confirmation_required")

    with get_session() as db:
        approval = db.get(ApprovalModel, approval_id)
        if (not approval or approval.action != "canonical_whatsapp_reply_draft"
                or approval.requested_by != "canonical_reply_review" or approval.status != "approved"
                or approval.resolved_by not in ("owner", "lead_ops_api") or not approval.resolved_at
                or not isinstance(approval.details, dict)):
            return blocked("owner_approved_canonical_draft_required")
        details = dict(approval.details)
    prepared = prepare_reply_approval(receipt, details.get("lead_id"), details.get("draft_body"), rows, event)
    if prepared["status"] != "draft_ready" or prepared["details"] != details or details["draft_sha256"] != digest:
        return blocked("approved_draft_or_current_recipient_changed")
    expected_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "ashbel:canonical_reply_draft:"
                                  + details["reply_event_id"] + ":" + digest))
    target = reply_target(rows, receipt, details["lead_id"])
    # Known canonical first-contact consent is an actual actionable basis,
    # but must be read back from the signed inbox and exact CRM project.
    # The existing explicitly reviewed inbound reply path retains its narrower
    # owner-confirmed consent gate and 24-hour signed provider window.
    from services.integrations.business_source import contact_permission_state
    def consent_valid():
        if target["status"] != "matched":
            return False
        cells=target["cells"]
        # Never downgrade an existing Stage-2 relationship to the older
        # owner-reviewed inbound-only consent path.
        try:
            from sqlalchemy import or_
            with get_session() as db:
                prior=db.query(MessageModel).filter_by(channel="whatsapp",direction="outbound").filter(
                    MessageModel.raw_payload.contains("canonical_whatsapp_first_contact"),
                    or_(MessageModel.lead_id==details["lead_id"],MessageModel.raw_payload.contains(details["phone"]))
                ).first()
            if cells[38] == "נדרש אישור לפנייה":
                return prior is None
            if contact_permission_state(cells[38],cells[1],cells[39])!="actionable":
                return False
            from services.integrations.first_contact_transport import read_verified_consent
            return read_verified_consent(None, details["phone"], phone_id, cells[7], rows,
                                         details["lead_id"], now=clock) is not None
        except Exception:
            return False
    if (approval_id != expected_id or len(details["lead_id"]) > 36
            or target["status"] != "matched" or not consent_valid()
            or target["cells"][1] in ("סגור", "נסגר", "לא רלוונטי", "סגר אצל אחר")
            or sum(str(row[11]).count(details["reply_marker"]) for row in rows[1:] if len(row) > 11) != 1):
        return blocked("approved_reply_identity_or_contact_permission_unverified")

    message_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "ashbel:whatsapp:outbound-reply:" + details["reply_marker"]))
    metadata = {"kind": "canonical_whatsapp_reply", "approval_id": approval_id,
                "draft_sha256": digest, "reply_event_id": details["reply_event_id"],
                "reply_marker": details["reply_marker"], "phone_id": phone_id,
                "display_phone": BUSINESS_PHONE, "recipient": details["phone"]}
    raw = json.dumps(metadata, sort_keys=True, separators=(",", ":"))
    unknown = {"status": "outcome_unverified", "reason": "do_not_retry_reconcile_provider",
               "message_record_id": message_id, "sent_outreach": None,
               "delivery_verified": False, "crm_written": False}

    def result_for(row):
        # The provider status timestamp uses real UTC; `now` controls only the
        # inbound reply window in isolated test fixtures.
        return canonical_reply_outbound_result(row,details,approval_id,phone_id)

    def within_window():
        stamp = receipt.get("provider_timestamp")
        # Conservative 1-minute safety margin before the 24-hour window ends.
        return type(stamp) is int and 0 <= clock() - stamp < 86340

    try:
        with get_session() as db:
            existing = db.get(MessageModel, message_id)
            if existing:
                return result_for(existing)
            if action == "reconcile":
                return blocked("no_existing_outbound_receipt_to_reconcile")
            if not within_window():
                return blocked("signed_provider_timestamp_missing_or_reply_window_closed")
            if signed_contact_stop_since(details["phone"],phone_id,receipt.get("provider_timestamp")):
                return blocked("later_signed_contact_stop_or_history_unverified")
            db.add(MessageModel(id=message_id, lead_id=details["lead_id"], channel="whatsapp",
                                direction="outbound", body=details["draft_body"], status="send_claimed",
                                raw_payload=raw))
    except IntegrityError:
        # A simultaneous sender won the primary-key claim; never POST again.
        try:
            with get_session() as db:
                existing = db.get(MessageModel, message_id)
                return result_for(existing) if existing else unknown
        except Exception:
            return unknown
    except Exception:
        return unknown

    # Claim committed; even failed readback, crash or time boundary must not
    # trigger another attempt. All uncertainty is explicit to the caller.
    try:
        def claimed_metadata(claimed):
            if not claimed or claimed.status!="send_claimed":
                return None
            try:
                stored=json.loads(claimed.raw_payload or "{}")
                if {k:v for k,v in stored.items() if k!="pending_signed_provider_statuses"}!=metadata:
                    return None
                return stored
            except (ValueError,TypeError,AttributeError):
                return None
        with get_session() as db:
            claimed = db.get(MessageModel, message_id)
            if claimed_metadata(claimed) is None:
                return unknown
        if not within_window() or not consent_valid() or signed_contact_stop_since(details["phone"],phone_id,receipt.get("provider_timestamp")):
            return unknown
        provider_id = send_text(details["phone"], details["draft_body"])
        with get_session() as db:
            claimed=db.query(MessageModel).filter_by(id=message_id).with_for_update().one_or_none()
            stored=claimed_metadata(claimed)
            if stored is None:
                return unknown
            valid = isinstance(provider_id, str) and re.fullmatch(r"wamid\.[A-Za-z0-9_+/=.-]{1,114}", provider_id)
            if not valid or db.query(MessageModel).filter_by(provider_message_id=provider_id).first():
                claimed.status = "send_unknown"
            else:
                claimed.provider_message_id = provider_id
                claimed.status = "sent"
                claimed.sent_at_il = dt.datetime.now(ZoneInfo("Asia/Jerusalem")).isoformat()
                accepted=dt.datetime.fromisoformat(claimed.sent_at_il).timestamp()
                pending=stored.get("pending_signed_provider_statuses") or []
                matched=[r for r in pending if isinstance(r,dict) and r.get("provider_message_id")==provider_id
                    and r.get("recipient")==details["phone"] and r.get("phone_id")==phone_id
                    and r.get("status") in {"sent","failed","delivered","read"}
                    and type(r.get("provider_timestamp")) is int and accepted-300<=r["provider_timestamp"]<=time.time()+300]
                if matched:
                    levels={"sent":1,"failed":2,"delivered":3,"read":4}
                    signed=max(matched,key=lambda r:(levels[r["status"]],r["provider_timestamp"]))
                    claimed.status=signed["status"]
                    metadata["signed_provider_status"]=signed
                    if claimed.status=="delivered":
                        claimed.delivered_at_il=claimed.sent_at_il
                    elif claimed.status=="read":
                        claimed.read_at_il=claimed.sent_at_il
                claimed.raw_payload=json.dumps(metadata,sort_keys=True,separators=(",",":"))
        with get_session() as db:
            claimed = db.get(MessageModel, message_id)
            return result_for(claimed) if claimed else unknown
    except Exception:
        return unknown


def prepare_first_contact_preview(rows, data, *, phone_id, existing_outbound, phase1_binding=None):
    """Read-only preflight. Never grant transport permission or send a template.

    Bind the exact target, body and template request. A prior outbound to the
    same canonical lead or phone requires a follow-up/reconciliation instead.
    The actual approved template and recorded consent are separate live gates.
    """
    import json
    import uuid
    if not isinstance(rows, list) or not rows or tuple(rows[0]) != HEADERS:
        return blocked("crm_schema_unverified")
    lead_id, recipient = data.get("lead_id"), phone(data.get("recipient"))
    body, template, language = data.get("draft_body"), data.get("template_name"), data.get("template_language")
    if (not literal(lead_id, 70) or not recipient or recipient == BUSINESS_PHONE
            or not isinstance(body, str) or not 1 <= len(body.strip()) <= 3000
            or not isinstance(template, str) or not re.fullmatch(r"[a-z0-9_]{1,128}", template)
            or not isinstance(language, str) or not re.fullmatch(r"[a-z]{2}(?:_[A-Z]{2})?", language)
            or not isinstance(phone_id, str) or not re.fullmatch(r"[0-9]{5,30}", phone_id)):
        return blocked("first_contact_exact_target_and_template_required")
    matches = []
    for row in rows[1:]:
        if not isinstance(row, list) or len(row) > len(HEADERS):
            return blocked("crm_row_invalid")
        row = row + [""] * (len(HEADERS) - len(row))
        if row[12] == lead_id or phone(row[15]) == recipient:
            matches.append(row)
    if (len(matches) != 1 or matches[0][12] != lead_id or phone(matches[0][15]) != recipient
            or not matches[0][7] or contact_suppressed(matches[0][11])
            or matches[0][1] in ("סגור", "נסגר", "לא רלוונטי", "סגר אצל אחר")):
        return blocked("first_contact_target_unverified_or_ambiguous")
    from services.integrations.business_source import contact_permission_state
    if contact_permission_state(matches[0][38], matches[0][1], matches[0][39])=="blocked":
        return blocked("contact_permission_revoked")
    ident = str(uuid.uuid5(uuid.NAMESPACE_URL, "ashbel:whatsapp:first-contact:" + recipient))
    if existing_outbound(lead_id, recipient, ident):
        return blocked("first_contact_already_attempted_or_followup_required")
    details = {"lead_id": lead_id, "recipient": recipient, "business_phone": BUSINESS_PHONE,
               "phone_id": phone_id, "template_name": template, "template_language": language,
               "draft_sha256": hashlib.sha256(body.encode()).hexdigest(), "action": "first_contact"}
    if phase1_binding is not None:
        details["phase1_binding"] = phase1_binding
    digest = hashlib.sha256(json.dumps(details, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    supplied = data.get("approval_digest")
    if supplied is not None and supplied != digest:
        return blocked("first_contact_approval_details_changed")
    return {"status": "first_contact_preview_only", "approval_details": details,
            "approval_digest": digest, "approval_required": True,
            "duplicate_attempt_id": ident, "exact_digest_matches": supplied == digest,
            "remaining_gates": ["durable_owner_approval", "verified_customer_opt_in",
                                "meta_approved_template_and_parameters", "verified_first_contact_transport"],
            "crm_written": False, "sent_outreach": False, "can_send": False}


def approve_first_contact_draft(rows, data, *, phone_id, existing_outbound, record_approval, phase1_binding=None):
    """Record only review of the exact draft, never permission to contact a lead.

    Re-run the canonical preview against current rows and outbound history
    before recording the explicitly confirmed digest. The existing approval
    repository enforces one current immutable version per recipient and verifies its readback.
    """
    if data.get("confirm_first_contact_draft") is not True or not isinstance(data.get("approval_digest"), str):
        return blocked("exact_first_contact_draft_confirmation_required")
    preview = prepare_first_contact_preview(rows, data, phone_id=phone_id, existing_outbound=existing_outbound, phase1_binding=phase1_binding)
    if preview["status"] != "first_contact_preview_only":
        return preview
    if not preview["exact_digest_matches"]:
        return blocked("exact_first_contact_draft_confirmation_required")
    details = {**preview["approval_details"], "approval_digest": preview["approval_digest"],
               "draft_body": data["draft_body"], "channel": "whatsapp", "transport_authorized": False}
    try:
        approval_id = record_approval(details)
    except ValueError:
        return blocked("first_contact_existing_approval_changed_or_unverified")
    except Exception:
        return blocked("first_contact_approval_readback_failed")
    if not isinstance(approval_id, str) or not re.fullmatch(r"[a-f0-9-]{36}", approval_id):
        return blocked("first_contact_approval_readback_failed")
    return {**preview, "status": "first_contact_draft_approval_recorded",
            "approval_id": approval_id, "draft_approval_recorded": True,
            "approval_scope": "draft_only", "transport_authorized": False,
            "remaining_gates": ["verified_customer_opt_in", "meta_approved_template_and_parameters",
                                "verified_first_contact_transport", "explicit_transport_approval"]}


def _canonical_note_writer(session, url):
    from urllib.parse import quote
    from services.integrations.lead_writeback import _replace_cell
    metadata=session.get(url,params={"fields":"sheets.properties(sheetId,title)"},
                         timeout=(5,15),allow_redirects=False)
    metadata.raise_for_status()
    targets=[x["properties"]["sheetId"] for x in metadata.json().get("sheets",[])
             if x.get("properties",{}).get("title")=="לידים"]
    if len(targets)!=1 or type(targets[0]) is not int:
        raise ValueError("lead_sheet_not_unique")
    def replace_note(row,old,new,expected):
        # Reuse the calendar writer's bounded empty-cell pattern:
        # FORMULA read rejects a hidden formula, and a fresh
        # full-row comparison verifies all fields before update.
        row_url=url+"/values/"+quote(f"'לידים'!A{row}:AR{row}",safe="")
        def read_one(mode):
            r=session.get(row_url,params={"valueRenderOption":mode},
                          timeout=(5,15),allow_redirects=False)
            r.raise_for_status()
            rows=r.json().get("values") or []
            if len(rows)!=1 or len(rows[0])>len(HEADERS):
                return None
            return rows[0]+[""]*(len(HEADERS)-len(rows[0]))
        formatted=read_one("FORMATTED_VALUE")
        raw=read_one("FORMULA")
        if formatted!=expected or raw is None or raw[11]!=old or raw[12]!=expected[12]:
            return False
        if old=="":
            # No findReplace on an empty cell. The existing app
            # lock serializes writers; the caller verifies the
            # entire row after this single field update.
            r=session.post(url+":batchUpdate",json={"requests":[{"updateCells":{
                "range":{"sheetId":targets[0],"startRowIndex":row-1,"endRowIndex":row,
                         "startColumnIndex":11,"endColumnIndex":12},
                "rows":[{"values":[{"userEnteredValue":{"stringValue":new}}]}],
                "fields":"userEnteredValue"}}]},timeout=(5,15),allow_redirects=False)
            r.raise_for_status()
            return True
        def replace(request):
            r=session.post(url+":batchUpdate",json={"requests":[{"findReplace":request}]},
                           timeout=(5,15),allow_redirects=False)
            r.raise_for_status()
            replies=r.json().get("replies") or [{}]
            return replies[0].get("findReplace",{}).get("occurrencesChanged",0)
        return _replace_cell(replace,targets[0],row,11,old,new)
    return replace_note

def canonical_whatsapp_intake(data, *, reply=False, gmail=False, draft=False, send=False, first_contact=False,
                              first_contact_approval=False, phase1_handoff=False, first_contact_transport=False, first_contact_reconcile=False):
    """Existing canonical intake route for reviewed inbound provider receipts."""

    import datetime as dt
    import json
    import os
    import uuid
    from urllib.parse import quote
    from zoneinfo import ZoneInfo
    if not isinstance(data,dict):
        return blocked("invalid_intake_request")
    if first_contact_approval and not first_contact:
        return blocked("first_contact_approval_requires_canonical_preview")
    if first_contact_reconcile and (not first_contact or first_contact_approval or first_contact_transport
                                   or data.get("action")!="reconcile"):
        return blocked("first_contact_reconciliation_invalid")
    if first_contact_reconcile:
        # Status remains read-only through the separate owner status action.
        # Reconciliation may amend the canonical CRM; it needs active Stage 2.
        from services.integrations.first_contact_transport import activated
        if not activated():
            return blocked("phase2_transport_not_activated")
    if first_contact_transport:
        from services.integrations.first_contact_transport import activated
        if (not first_contact or not phase1_handoff or first_contact_approval
                or not activated() or data.get("action") not in {"preview","send"}):
            return blocked("phase2_transport_not_activated")
    if first_contact and (reply or gmail or draft or send):
        return blocked("first_contact_is_preview_only")
    if send and (not reply or gmail or draft or data.get("action") not in ("send","reconcile")
                 or (data.get("action") == "send" and (data.get("confirm_send") is not True
                     or data.get("confirm_customer_consent") is not True
                     or os.getenv("ASHBEL_CANONICAL_WHATSAPP_SEND_ENABLED", "").lower() != "true"))):
        return blocked("canonical_send_disabled_or_confirmation_required")
    if send:
        # Reconciliation can record an outbound note too; use the same gate.
        from services.integrations.first_contact_transport import activated
        if not activated():
            return blocked("phase2_transport_not_activated")
    if (data.get("reviewed") is not True
            or os.getenv("ASHBEL_CRM_WRITEBACK_ENABLED", "").lower() != "true"):
        return blocked("review_or_writeback_disabled")
    try:
        from api.routes.webhooks import _configured_phone, _configured_display_phone, signed_webhook_ready
        from services.integrations.whatsapp_client import verify_business_phone
        from services.storage.db import get_session
        from services.storage.models.message import MessageModel
        from services.business_events.runtime import ingest_event, get_event, get_source_event
        from services.integrations.business_source import load_business_context
        from services.integrations.governing_spec import load_governing_spec
        from google.oauth2.service_account import Credentials
        from google.auth.transport.requests import AuthorizedSession
        today=dt.datetime.now(ZoneInfo("Asia/Jerusalem")).date()
        if first_contact:
            if first_contact_transport and not signed_webhook_ready():
                return blocked("signed_provider_status_receipts_unavailable")
            phone_id = _configured_phone()
            a = os.getenv("WA_ACCESS_TOKEN", "").strip()
            b = os.getenv("WHATSAPP_ACCESS_TOKEN", "").strip()
            if not first_contact_reconcile and (_configured_display_phone() != BUSINESS_PHONE or not (a or b) or (a and b and a != b)
                    or not verify_business_phone(phone_id, a or b, BUSINESS_PHONE)):
                return blocked("meta_phone_binding_unverified")
        elif gmail:
            if reply:
                return blocked("unsupported_gmail_reply_mode")
            from services.integrations.gmail_listener import read_verified_message
            receipt=read_verified_message(data.get("provider_message_id"))
            if receipt.get("status")!="verified":
                return blocked(receipt.get("reason") or "gmail_receipt_unverified")
            candidate=prepare_gmail(receipt,data.get("name"),data.get("city"),data.get("need"),today)
        else:
            msg_id = data.get("provider_message_id")
            if not literal(msg_id,120) or not signed_webhook_ready() or _configured_display_phone()!=BUSINESS_PHONE:
                return blocked("signed_business_receipt_required")
            phone_id = _configured_phone()
            local_id = str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:whatsapp:inbound:"+msg_id))
            with get_session() as session:
                record = session.get(MessageModel,local_id)
                if (record is None or record.channel!="whatsapp" or record.direction!="inbound"
                        or record.status!="received" or record.provider_message_id!=msg_id
                        or not isinstance(record.body,str) or len(record.body)>65536):
                    return blocked("signed_business_receipt_required")
                meta=json.loads(record.raw_payload or "{}")
                source_body=record.body
                if (meta.get("phone_id")!=phone_id or meta.get("display_phone")!=BUSINESS_PHONE
                        or (not source_body and not meta.get("document"))):
                    return blocked("signed_business_receipt_scope_unverified")
            # Independent read against Meta using the existing token. No migration,
            # update, messaging or configuration change; do not expose credentials.
            a=os.getenv("WA_ACCESS_TOKEN","").strip()
            b=os.getenv("WHATSAPP_ACCESS_TOKEN","").strip()
            if not (a or b) or (a and b and a!=b):
                return blocked("meta_read_access_unavailable")
            if not verify_business_phone(phone_id,a or b,BUSINESS_PHONE):
                return blocked("meta_phone_binding_unverified")
            receipt={"id":msg_id,"sender":meta.get("sender"),"channel":"whatsapp",
                     "display_phone":BUSINESS_PHONE,"verified":True,"body":source_body,
                     "provider_timestamp":meta.get("provider_timestamp"),"document":meta.get("document"),
                     "in_reply_to":meta.get("in_reply_to"),"phone_id":phone_id}
            candidate=None if reply else prepare(receipt,data.get("name"),data.get("city"),data.get("need"),today)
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
            if first_contact:
                if first_contact_reconcile:
                    from services.integrations.first_contact_transport import record_transport_outcome
                    from sqlalchemy import text
                    from services.storage.db import engine
                    if engine.url.get_backend_name()!="postgresql":
                        return blocked("durable_production_serialization_unavailable")
                    with engine.begin() as connection:
                        if not connection.execute(text("SELECT pg_try_advisory_xact_lock(41926357)")).scalar():
                            return blocked("canonical_reconciliation_busy")
                        return record_transport_outcome(data.get("approval_id"),read_rows,_canonical_note_writer(session,url))
                def existing_outbound(lead_id, recipient, ident):
                    with get_session() as db:
                        if db.get(MessageModel, ident):
                            return True
                        from sqlalchemy import or_
                        rows = db.query(MessageModel).filter_by(channel="whatsapp", direction="outbound").filter(
                            or_(MessageModel.lead_id == lead_id, MessageModel.raw_payload.contains(recipient))).all()
                        for row in rows:
                            if row.lead_id == lead_id:
                                return True
                            try:
                                meta = json.loads(row.raw_payload or "{}")
                                if phone(meta.get("recipient")) == recipient:
                                    return True
                            except (ValueError, TypeError, AttributeError):
                                continue
                    return False
                rows = read_rows()
                binding = None
                if phase1_handoff:
                    from services.business_events.phase2_handoff import load_verified_candidate, bind_canonical_target
                    try:
                        candidate = load_verified_candidate(data.get("event_id"), data.get("opportunity_id"), context, policy)
                        target = bind_canonical_target(rows, candidate)
                    except ValueError as exc:
                        return blocked(str(exc))
                    binding = {k: candidate[k] for k in ("event_id", "opportunity_id", "material_sha256", "qa_task_id")}
                    # Template is an explicit deployment configuration, not an
                    # invented template or evidence of its approval by Meta.
                    data = {**data, **target,
                            "template_name": os.getenv("ASHBEL_CANONICAL_FIRST_CONTACT_TEMPLATE", ""),
                            "template_language": os.getenv("ASHBEL_CANONICAL_FIRST_CONTACT_TEMPLATE_LANGUAGE", "")}
                if first_contact_transport:
                    from services.integrations.first_contact_transport import prepare_transport, execute_transport
                    from services.integrations.whatsapp_client import verify_first_contact_template, send_verified_first_contact_template
                    from services.storage.repositories.approval_repo import ApprovalRepository
                    from sqlalchemy import text
                    from services.storage.db import engine
                    if engine.url.get_backend_name()!="postgresql":
                        return blocked("durable_production_serialization_unavailable")
                    def template(name,language):
                        return verify_first_contact_template(os.getenv("ASHBEL_META_WABA_ID",""),phone_id,a or b,
                            os.getenv("ASHBEL_CANONICAL_FIRST_CONTACT_TEMPLATE_ID",""),name,language)
                    with engine.begin() as connection:
                        if not connection.execute(text("SELECT pg_try_advisory_xact_lock(41926357)")).scalar():
                            return blocked("canonical_transport_busy_reconcile_first")
                        rows=read_rows()
                        try:
                            current=load_verified_candidate(data["event_id"],data["opportunity_id"],context,policy)
                            exact=bind_canonical_target(rows,current)
                        except ValueError as exc:
                            return blocked(str(exc))
                        prepared=prepare_transport(rows,{**data,**exact},phone_id=phone_id,phase1_binding=binding,
                            candidate=current,existing_outbound=existing_outbound,verify_template=template)
                        if data["action"]=="preview" or prepared["status"]!="first_contact_transport_preview":
                            return prepared
                        def recheck(packet):
                            from services.integrations.first_contact_transport import read_verified_consent
                            try:
                                fresh_context=load_business_context()
                                fresh_policy=load_governing_spec()
                                latest=load_verified_candidate(data["event_id"],data["opportunity_id"],fresh_context,fresh_policy)
                                latest_rows=read_rows()
                                latest_target=bind_canonical_target(latest_rows,latest)
                                consent=read_verified_consent(data["consent_provider_message_id"],packet["recipient"],
                                    phone_id,latest["project_name"],latest_rows,packet["lead_id"])
                                return (latest_target==exact and latest["material_sha256"]==binding["material_sha256"]
                                        and consent==packet["consent"] and template(packet["template"]["name"],packet["template"]["language"])==packet["template"]
                                        and verify_business_phone(phone_id,a or b,BUSINESS_PHONE) and signed_webhook_ready())
                            except Exception:
                                return False
                        result=execute_transport(prepared,data,send_template=lambda recipient,name,lang,params:
                            send_verified_first_contact_template(phone_id,a or b,recipient,name,lang,params),
                            recheck_current=recheck,record_approval=ApprovalRepository().record_canonical_first_contact_transport)
                        if result.get("status") in {"accepted","provider_rejected","provider_failed"}:
                            from services.integrations.first_contact_transport import record_transport_outcome
                            try:
                                return record_transport_outcome(data["approval_id"],read_rows,_canonical_note_writer(session,url))
                            except Exception:
                                return {**result,"crm_note_status":"unverified","crm_written":None}
                        return result
                if first_contact_approval:
                    from services.storage.repositories.approval_repo import ApprovalRepository
                    return approve_first_contact_draft(rows, data, phone_id=phone_id,
                            existing_outbound=existing_outbound, phase1_binding=binding,
                            record_approval=lambda details: ApprovalRepository().record_canonical_first_contact_draft(
                                details, supersedes_approval_id=data.get("supersedes_approval_id")))
                preview=prepare_first_contact_preview(rows, data, phone_id=phone_id,
                                                     existing_outbound=existing_outbound, phase1_binding=binding)
                if phase1_handoff and preview.get("status")=="first_contact_preview_only":
                    from services.storage.repositories.approval_repo import ApprovalRepository
                    current=ApprovalRepository().current_canonical_first_contact_draft(
                        preview["approval_details"]["recipient"])
                    preview["current_draft_approval_id"]=current["id"] if current else None
                    preview["supersede_required"]=bool(current and current["approval_digest"]!=preview["approval_digest"])
                return preview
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
                if reply and draft:
                    from services.storage.repositories.approval_repo import ApprovalRepository
                    marker="[ashbel-wa-reply:"+hashlib.sha256(receipt["id"].encode()).hexdigest()+"]"
                    prepared=prepare_reply_approval(receipt,data.get("lead_id"),data.get("draft_body"),
                                                    read_rows(),get_source_event("canonical_whatsapp_reply",marker))
                    if prepared["status"]!="draft_ready":
                        return prepared
                    approval=ApprovalRepository().create_canonical_reply_draft(prepared["details"])
                    return {"status":"draft_ready","approval_id":approval.id,"approval_status":approval.status,
                            "approval_required":approval.status!="approved","crm_written":False,"sent_outreach":False}
                if reply and send:
                    from services.integrations.whatsapp_client import send_verified_reply_text
                    marker="[ashbel-wa-reply:"+hashlib.sha256(receipt["id"].encode()).hexdigest()+"]"
                    result=execute_verified_reply(data, receipt, read_rows(),
                        get_source_event("canonical_whatsapp_reply",marker), phone_id,
                        lambda recipient, body: send_verified_reply_text(phone_id, a or b, recipient, body))
                    if result["status"]!="accepted":
                        return result
                    try:
                        tracked=record_accepted_reply(receipt,result,read_rows,_canonical_note_writer(session,url))
                        if tracked.get("crm_note_status")=="verified":
                            # Record proof of the already verified CRM note in
                            # the existing outbound receipt for owner readback.
                            with get_session() as db:
                                message=db.get(MessageModel,tracked["message_record_id"])
                                if (message and message.provider_message_id==tracked["provider_message_id"]
                                        and message.status in ("sent","delivered","read")):
                                    meta=json.loads(message.raw_payload or "{}")
                                    if meta.get("approval_id")==data.get("approval_id"):
                                        meta.update(crm_note_status="verified",crm_note_marker=tracked["crm_note_marker"])
                                        message.raw_payload=json.dumps(meta,sort_keys=True,separators=(",",":"))
                        return tracked
                    except Exception:
                        # Acceptance was already verified in the existing message
                        # store. Never erase that fact because CRM is unavailable.
                        return {**result,"crm_written":None,"crm_note_status":"unverified"}
                if reply:
                    try:
                        writer=_canonical_note_writer(session,url)
                    except ValueError as exc:
                        if str(exc)=="lead_sheet_not_unique":
                            return blocked("lead_sheet_not_unique")
                        raise
                    from services.integrations.stage2_progression import bind_reply_evidence
                    rows=read_rows()
                    target=reply_target(rows,receipt,data.get("lead_id"))
                    if target["status"]!="matched":
                        return target
                    receipt=bind_reply_evidence(receipt,target["lead_id"],a or b)
                    recorded=record_reply(receipt,data.get("lead_id"),data.get("summary"),read_rows,writer)
                    return register_reply_review(recorded,workbook,ingest_event,get_event)
                return intake(candidate,read_rows,append_row,claim)
    except Exception:
        return blocked("intake_source_or_policy_unavailable")
