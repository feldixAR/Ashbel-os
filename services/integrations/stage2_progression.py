"""Evidence-bound response/follow-up projection on the existing receipt store.

The signed inbox remains authoritative; the canonical note provides the CRM
readback. No queue, provider POST, new credential, appointment or document
commitment is created by these helpers.
"""
import base64
import datetime as dt
import hashlib
import json
import re
import time
import uuid
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

IL = ZoneInfo("Asia/Jerusalem")
MAX_DOCUMENT_BYTES = 20 * 1024 * 1024
FOLLOWUP_DAYS = 3  # existing lead-acquisition followup interval
_PROVIDER_ID = re.compile(r"wamid\.[A-Za-z0-9_+/=.-]{1,114}")
_SPEC_WORDS = re.compile(r"מפרט|כתב כמויות|כתב הכמויות|תכניות|תוכניות|שרטוט|specification|bill of quantities|drawings|plans", re.I)
_DOCUMENT_MIME = {
    "application/pdf", "application/msword", "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "text/plain", "text/csv", "application/octet-stream",
}


def normalize_signed_document(raw):
    """Minimal metadata from an authenticated, account-scoped provider event."""
    if not isinstance(raw, dict) or raw.get("type") != "document":
        return None
    doc=raw.get("document")
    if not isinstance(doc,dict):
        return None
    mid, mime, sha, name = (doc.get(k) for k in ("id","mime_type","sha256","filename"))
    if not isinstance(mid,str) or not re.fullmatch(r"[0-9]{5,40}",mid):
        return None
    if not isinstance(mime,str) or not re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+",mime,re.I):
        return None
    if not isinstance(sha,str):
        return None
    try:
        d=bytes.fromhex(sha) if re.fullmatch(r"[a-fA-F0-9]{64}",sha) else base64.b64decode(sha,validate=True)
    except (ValueError,TypeError):
        return None
    if len(d)!=32:
        return None
    if not isinstance(name,str) or len(name)>255 or any(ord(ch)<32 for ch in name):
        name=""
    return {"id":mid,"mime_type":mime.lower(),"sha256":d.hex(),"filename":name}


def normalize_signed_context(raw):
    if not isinstance(raw,dict) or not isinstance(raw.get("context"),dict):
        return None
    mid=raw["context"].get("id")
    return mid if isinstance(mid,str) and _PROVIDER_ID.fullmatch(mid) else None


def read_verified_document(document, phone_id, access_token, *, get=None):
    """Read bytes from the authorized Meta media node and verify the signed hash.

    A URL in a customer message is never used. Only a verified Meta Graph
    response may identify the media host; no redirects, network fallback,
    raw bytes in logs or extra persistent store. Expired/oversized content
    stays a reported document, not a received specification.
    """
    from services.integrations.whatsapp_client import WHATSAPP_READ_API_URL
    import requests
    if (not isinstance(document,dict) or not re.fullmatch(r"[0-9]{5,40}",str(document.get("id","")))
            or document.get("mime_type") not in _DOCUMENT_MIME
            or not re.fullmatch(r"[a-f0-9]{64}",str(document.get("sha256","")))
            or not isinstance(phone_id,str) or not re.fullmatch(r"[0-9]{5,30}",phone_id)
            or not isinstance(access_token,str) or not access_token.strip()):
        return None
    reader=get or requests.get
    headers={"Authorization":"Bearer "+access_token}
    try:
        r=reader(WHATSAPP_READ_API_URL+"/"+document["id"],params={"phone_number_id":phone_id},
                 headers=headers, timeout=(5,12),allow_redirects=False)
        if r.status_code!=200:
            return None
        meta=r.json()
        url=urlsplit(meta.get("url",""))
        declared=meta.get("file_size")
        # The metadata must independently return the exact media node and hash.
        remote=normalize_signed_document({"type":"document","document":meta})
        if (not remote or any(remote[k]!=document[k] for k in ("id","mime_type","sha256"))
                or meta.get("messaging_product")!="whatsapp"
                or type(declared) is not int or not 1<=declared<=MAX_DOCUMENT_BYTES
                or url.scheme!="https" or url.hostname not in {"lookaside.fbsbx.com","lookaside.facebook.com"}
                or url.username or url.password or url.port not in (None,443) or not url.path):
            return None
        with reader(meta["url"],headers=headers,stream=True,timeout=(5,12),allow_redirects=False) as response:
            if response.status_code!=200:
                return None
            dig=hashlib.sha256()
            count=0
            for chunk in response.iter_content(chunk_size=64*1024):
                if not isinstance(chunk,bytes):
                    return None
                count+=len(chunk)
                if count>declared or count>MAX_DOCUMENT_BYTES:
                    return None
                dig.update(chunk)
            if count!=declared or dig.hexdigest()!=document["sha256"]:
                return None
        return {"media_id":document["id"],"sha256":document["sha256"],"byte_count":count}
    except Exception:
        return None


def is_spec_document(receipt):
    doc=receipt.get("document")
    return isinstance(doc,dict) and bool(_SPEC_WORDS.search(str(receipt.get("body",""))+" "+str(doc.get("filename",""))))

def verified_spec_evidence(receipt):
    doc=receipt.get("document")
    proof=receipt.get("verified_document")
    if (receipt.get("verified") is not True or not isinstance(doc,dict) or not isinstance(proof,dict)
            or proof.get("media_id")!=doc.get("id")
            or proof.get("sha256")!=doc.get("sha256")
            or not re.fullmatch(r"[a-f0-9]{64}",str(proof.get("sha256","")))
            or type(proof.get("byte_count")) is not int or not 1<=proof["byte_count"]<=MAX_DOCUMENT_BYTES
            or not is_spec_document(receipt)):
        return None
    # Actual byte receipt, not a structural/engineering approval.
    return {k:proof[k] for k in ("sha256","byte_count")}


def _slot(body):
    """Unambiguous ISO date + 24h time only; no relative-date guesses."""
    if not isinstance(body,str):
        return None
    found=re.findall(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?:[ Tt]| בשעה )(\d{2}:\d{2})(?!\d)",body)
    if len(found)!=1:
        return None
    day,hour=found[0]
    try:
        when=dt.datetime.fromisoformat(day+"T"+hour).replace(tzinfo=IL)
        if when.strftime("%Y-%m-%dT%H:%M")!=day+"T"+hour:
            return None
        return day,hour
    except ValueError:
        return None


def agreed_meeting(body, proposal, *, received_at, proposal_at):
    """Mutual agreement requires one explicit proposal and matching acceptance.

    A request/proposal, quoted example, conflicting/hypothetical wording,
    future receipt, or past appointment must not create a calendar action.
    """
    from services.integrations.verified_lead_intake import norm
    value=norm(body)
    offer=norm(proposal)
    # Keep narrow support until a human confirms ambiguous natural language.
    accept=re.fullmatch(r"(?:אני )?(?:מאשר(?:ת)?|מסכים|מסכימה|מקובל עלי[י]?|קבענו) (?:את )?(?:הפגישה|פגישה)(?: בתאריך)? \d{4}-\d{2}-\d{2}(?: בשעה |[ t])\d{2}:\d{2}[.!]?",value)
    proposed=re.fullmatch(r"(?:אני )?(?:מציע(?:ה)? (?:לקיים )?פגישה|אפשר לקבוע פגישה|נוכל להיפגש|בואו נקבע פגישה|נשמח להיפגש|נקבע פגישה)(?: בתאריך)? \d{4}-\d{2}-\d{2}(?: בשעה |[ t])\d{2}:\d{2}[.!?]?",offer)
    if (not accept or not proposed or not _slot(value) or _slot(value)!=_slot(offer)
            or re.search(r"לא |אם |אולי|(?:במקום|או) ",offer)
            or type(received_at) is not int or not isinstance(proposal_at,(float,int))
            or proposal_at>received_at or received_at>time.time()+300):
        return None
    day,hour=_slot(value)
    if dt.datetime.fromisoformat(day+"T"+hour).replace(tzinfo=IL).timestamp()<=received_at:
        return None
    return {"date":day,"time":hour,"proposal_sha256":hashlib.sha256(proposal.encode()).hexdigest()}


def verified_meeting_evidence(receipt):
    proof=receipt.get("verified_meeting")
    if (receipt.get("verified") is not True or not isinstance(proof,dict)
            or not re.fullmatch(r"[a-f0-9]{64}",str(proof.get("proposal_sha256","")))
            or _slot(receipt.get("body"))!=(proof.get("date"),proof.get("time"))):
        return None
    return {k:proof[k] for k in ("date","time","proposal_sha256")}


def bind_reply_evidence(receipt, lead_id, access_token):
    """Bind to the actual reviewed canonical target and existing provider ledger."""
    from services.integrations.verified_lead_intake import BUSINESS_PHONE
    from services.storage.db import get_session
    from services.storage.models.message import MessageModel
    from services.storage.models.approval import ApprovalModel
    result=dict(receipt)
    document=receipt.get("document")
    if document:
        proof=read_verified_document(document,receipt.get("phone_id"),access_token)
        if proof:
            result["verified_document"]=proof
    quoted=receipt.get("in_reply_to")
    if not isinstance(quoted,str) or not _PROVIDER_ID.fullmatch(quoted):
        return result
    try:
        with get_session() as session:
            rows=session.query(MessageModel).filter_by(provider_message_id=quoted,channel="whatsapp",direction="outbound").limit(2).all()
            if len(rows)!=1:
                return result
            row=rows[0]
            meta=json.loads(row.raw_payload or "{}")
            if (row.lead_id!=lead_id or meta.get("recipient")!=receipt.get("sender")
                    or meta.get("phone_id")!=receipt.get("phone_id") or meta.get("display_phone")!=BUSINESS_PHONE
                    or row.status not in {"sent","delivered","read"} or not row.body):
                return result
            kind=meta.get("kind")
            approval_id=meta.get("approval_id") if kind=="canonical_whatsapp_reply" else meta.get("transport_approval_id")
            expected_action={"canonical_whatsapp_reply":"canonical_whatsapp_reply_draft",
                             "canonical_whatsapp_first_contact":"canonical_whatsapp_first_contact_transport"}.get(kind)
            approval=session.get(ApprovalModel,approval_id) if approval_id else None
            if (not expected_action or not approval or approval.status!="approved"
                    or approval.action!=expected_action or approval.resolved_by not in {"owner","lead_ops_api"}
                    or not approval.resolved_at or not isinstance(approval.details,dict)
                    or approval.details.get("draft_body")!=row.body
                    or approval.details.get("lead_id")!=lead_id
                    or hashlib.sha256(row.body.encode()).hexdigest()!=approval.details.get("draft_sha256")):
                return result
            stamp=dt.datetime.fromisoformat(row.sent_at_il)
            if stamp.tzinfo is None:
                return result
            proof=agreed_meeting(receipt.get("body"),row.body,received_at=receipt.get("provider_timestamp"),
                                 proposal_at=stamp.timestamp())
    except Exception:
        return result
    if proof:
        result["verified_meeting"]=proof
    return result


def action_deadline(stamp, *, days=0):
    try:
        return (dt.datetime.fromtimestamp(stamp,IL).date()+dt.timedelta(days=days)).isoformat()
    except (ValueError,TypeError,OverflowError,OSError):
        return None


def inbox_after_delivery(packet, accepted_stamp, signed_delivery_stamp, *, clock=time.time):
    """Bounded exact-sender read of the existing inbox. Absence is not refusal.

    The projection is intentionally a review/hold; no-response never grants a
    sending permission and no unverified message can be promoted to a reply.
    """
    from services.integrations.verified_lead_intake import BUSINESS_PHONE, classify_verified_reply
    from services.storage.db import get_session
    from services.storage.models.message import MessageModel

    due=action_deadline(signed_delivery_stamp,days=FOLLOWUP_DAYS)
    waiting={"next_action":"review_customer_response","action_owner":"sales","internal_due":due,
             "reply_disposition":"awaiting_response","contact_permission":"unchanged"}
    if not due:
        return {**waiting,"reply_disposition":"unknown","next_action":"verify_provider_status"}
    try:
        with get_session() as s:
            rows=s.query(MessageModel).filter_by(channel="whatsapp",direction="inbound").filter(
                MessageModel.raw_payload.contains(packet["recipient"])).limit(1001).all()
            if len(rows)>1000:
                raise ValueError("bounded_inbox_required")
            replies=[]
            for row in rows:
                meta=json.loads(row.raw_payload or "{}")
                if (not isinstance(meta,dict) or meta.get("sender")!=packet["recipient"]
                        or meta.get("phone_id")!=packet["phone_id"] or meta.get("display_phone")!=BUSINESS_PHONE):
                    continue
                stamp=meta.get("provider_timestamp")
                if (type(stamp) is not int or stamp>clock()+300 or row.status!="received"
                        or not isinstance(row.provider_message_id,str)
                        or row.id!=str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:whatsapp:inbound:"+row.provider_message_id))):
                    raise ValueError("provider_receipt_identity_unverified")
                if stamp>=accepted_stamp:
                    kind=classify_verified_reply(row.body)["disposition"]
                    replies.append((stamp,row.provider_message_id,kind))
        if replies:
            replies.sort(reverse=True)
            if len(replies)>1 and replies[0][0]==replies[1][0]:
                return {**waiting,"next_action":"review_ambiguous_inbound","reply_disposition":"unknown"}
            # A stop receipt remains blocking even if later generic text is seen.
            stop=next((rec for rec in replies if rec[2] in {"opt_out","contact_hold","refused","wrong_contact"}),None)
            stamp,ref,kind=stop or replies[0]
            action={"opt_out":"suppress_contact","contact_hold":"suppress_contact",
                    "refused":"record_refusal_review","wrong_contact":"verify_decision_maker_internally"}.get(kind,"review_verified_inbound")
            return {**waiting,"next_action":action,"reply_disposition":kind if stop else "reply_pending_canonical_review",
                    "inbound_provider_message_id":ref,"internal_due":action_deadline(stamp),
                    "contact_permission":"revoked" if kind=="opt_out" else "review_hold" if stop else "unchanged"}
        if dt.datetime.fromtimestamp(clock(),IL).date().isoformat()>=due:
            return {**waiting,"next_action":"review_no_response_hold","reply_disposition":"no_response_recorded"}
        return waiting
    except Exception:
        return {**waiting,"reply_disposition":"unknown","next_action":"verify_inbound_history"}


def project_reviewed_reply(packet, result, *, lookup=None):
    """Show the existing CEO/auditor decision, never raw customer text as action."""
    ref=result.get("inbound_provider_message_id")
    if not ref or not _PROVIDER_ID.fullmatch(ref):
        return result
    from services.business_events.runtime import get_source_event
    marker="[ashbel-wa-reply:"+hashlib.sha256(ref.encode()).hexdigest()+"]"
    try:
        event=(lookup or get_source_event)("canonical_whatsapp_reply",marker)
        facts=(event or {}).get("facts") or {}
        output=(event or {}).get("output") or {}
        decision=output.get("ceo_decision") or {}
        next_action=decision.get("next_action") or {}
        linked=next_action.get("verified_reply_lead") or {}
        if (not event or event.get("source_event_id")!=marker or event.get("status")!="analyzed"
                or facts.get("lead_id")!=packet["lead_id"] or facts.get("reply_marker")!=marker
                or (output.get("independent_auditor") or {}).get("passed") is not True
                or output.get("external_execution") is not False
                or linked.get("lead_id")!=packet["lead_id"] or linked.get("receipt")!=marker):
            return result
        disposition=linked.get("reply_disposition","unknown")
        # A current signed stop stays stronger than historical positive review.
        if result.get("contact_permission") in {"revoked","review_hold"} and disposition!=result.get("reply_disposition"):
            return result
        action=next_action.get("code") or "review_reply_internally"
        safe={"next_action":action,"reply_disposition":disposition,
                "action_owner":next_action.get("owner") or "sales",
                "internal_due":next_action.get("internal_due") or result.get("internal_due"),
                "review_event_id":event["id"],"canonical_reply_review_verified":True}
        if next_action.get("calendar_draft"):
            calendar_packet=agreed_calendar_packet(packet["draft_approval_id"],packet["lead_id"],ref,event)
            if calendar_packet:
                from services.integrations.first_contact_transport import digest
                safe["calendar_draft"]=next_action["calendar_draft"]
                safe["calendar_digest"]=digest(calendar_packet)
            else:
                safe["calendar_blocked_reason"]="agreed_meeting_expired_or_unverified"
        if next_action.get("document_evidence"):
            safe["document_evidence"]=next_action["document_evidence"]
        suggestions={
            "interested":"תודה, נשמח להתקדם. האם תוכלו להעביר מפרט או כתב כמויות קיים כדי שנבדוק את ההתאמה לפרויקט?",
            "needs_details":"תודה על הפנייה. אילו פרטים חסרים לכם כדי שנוכל לבדוק התאמה לפרויקט ולהשיב במדויק?",
            "spec_requested":"תודה על הבקשה. נבדוק את החומר הרלוונטי למפרט ולפרויקט ונחזור עם פרטים לאחר אימות.",
            "meeting_proposed":"תודה, נשמח לבחון תיאום פגישה. מהו המועד המתאים לכם?",
            "meeting_reported":"תודה. האם תוכלו לאשר את התאריך והשעה המדויקים לפגישה כדי שנוכל לתאם?",
        }
        if disposition in suggestions and result.get("contact_permission") not in {"revoked","review_hold"}:
            safe["draft_suggestion"]=suggestions[disposition]
        return {**result,**safe}
    except Exception:
        return result


def reconcile_pending_stage2_replies(context, *, process=None, limit=3):
    """Existing four-hour followup sweep: reconcile current signed replies.

    Only after all activation flags and a verified canonical snapshot. Reuse
    the original intake CAS/readback/event inbox; no customer POST, new queue
    or model. A later explicit stop is prioritized over other correspondence.
    """
    from services.integrations.first_contact_transport import activated, _result
    from api.routes.webhooks import signed_webhook_ready
    if not activated() or not signed_webhook_ready():
        return {"status":"not_activated","reviewed":0}
    if (context.get("health")!="read_ok" or context.get("source_freshness")!="verified_same_version"
            or not context.get("snapshot_sha256")):
        return {"status":"blocked","reason":"canonical_snapshot_unverified","reviewed":0}
    from services.integrations.verified_lead_intake import BUSINESS_PHONE, classify_verified_reply, canonical_whatsapp_intake
    from services.storage.db import get_session
    from services.storage.models.message import MessageModel
    from services.storage.models.approval import ApprovalModel
    from services.storage.models.business_event import BusinessEventModel
    from services.business_events.runtime import tenant
    try:
        eligible=[]
        with get_session() as db:
            attempts=(db.query(MessageModel).filter_by(channel="whatsapp",direction="outbound")
                      .filter(MessageModel.status.in_(["delivered","read"]),
                              MessageModel.raw_payload.contains("canonical_whatsapp_first_contact")).limit(501).all())
            if len(attempts)>500:
                raise ValueError("bounded_stage2_delivery_scan")
            for attempt in attempts:
                meta=json.loads(attempt.raw_payload or "{}")
                approval=db.get(ApprovalModel,meta.get("transport_approval_id")) if meta.get("transport_approval_id") else None
                if (not approval or approval.status!="approved" or approval.action!="canonical_whatsapp_first_contact_transport"
                        or approval.resolved_by!="owner" or not approval.resolved_at or not isinstance(approval.details,dict)
                        or approval.details.get("transport_authorized") is not True):
                    continue
                packet=approval.details
                result=_result(attempt,packet,approval.id)
                if not result.get("delivery_verified"):
                    continue
                if sum(r.get("id")==packet.get("lead_id") for r in context.get("prospect_records",[]))!=1:
                    continue
                rows=db.query(MessageModel).filter_by(channel="whatsapp",direction="inbound",status="received").filter(
                    MessageModel.raw_payload.contains(packet["recipient"])).limit(1001).all()
                if len(rows)>1000:
                    continue
                for row in rows:
                    rmeta=json.loads(row.raw_payload or "{}")
                    ref=row.provider_message_id
                    stamp=rmeta.get("provider_timestamp")
                    if (rmeta.get("sender")!=packet["recipient"] or rmeta.get("phone_id")!=packet["phone_id"]
                            or rmeta.get("display_phone")!=BUSINESS_PHONE or type(stamp) is not int
                            or not result["accepted_timestamp"]<=stamp<=time.time()+300
                            or not isinstance(ref,str) or not _PROVIDER_ID.fullmatch(ref)
                            or row.id!=str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:whatsapp:inbound:"+ref))):
                        continue
                    marker="[ashbel-wa-reply:"+hashlib.sha256(ref.encode()).hexdigest()+"]"
                    existing=db.query(BusinessEventModel.id).filter_by(
                        business_id=tenant(),source="canonical_whatsapp_reply",source_event_id=marker).first()
                    if existing:
                        continue
                    # Never replay a receipt whose note was written by an
                    # unknown/manual path but whose event is unavailable.
                    note_records=[r for r in context.get("prospect_records",[]) if marker in r.get("reply_receipts",[])]
                    kind=classify_verified_reply(row.body)["disposition"]
                    priority=0 if kind in {"opt_out","contact_hold","refused","wrong_contact"} else 1
                    if note_records:
                        # Only our exact deterministic summary may be replayed;
                        # this recovers after note readback / event write gap.
                        note=note_records[0].get("source_history","")
                        if len(note_records)!=1 or not any(
                                line.startswith(marker+" אסמכתת WhatsApp נכנסת; תקציר שנבדק: תיעוד אוטומטי של אסמכתה חתומה | ")
                                for line in note.splitlines()):
                            continue
                    eligible.append((priority,stamp,ref,packet["lead_id"]))
        # A repeated or conflicting sender/receipt target fails closed.
        by_ref={}
        for item in eligible:
            by_ref.setdefault(item[2],[]).append(item)
        pending=[items[0] for items in by_ref.values() if len(items)==1]
        results=[]
        for _,_,ref,lead_id in sorted(pending)[:min(max(limit,1),10)]:
            response=(process or canonical_whatsapp_intake)(
                {"provider_message_id":ref,"lead_id":lead_id,"reviewed":True,
                 "summary":"תיעוד אוטומטי של אסמכתה חתומה"},reply=True)
            results.append(response)
        reviewed=sum(r.get("status")=="verified" and r.get("review_event_readback_verified") is True for r in results)
        return {"status":"verified" if reviewed==len(results) else "review_required",
                "reviewed":reviewed,"attempted":len(results),"pending":len(pending),
                "crm_write_attempted":bool(results)}
    except Exception:
        return {"status":"blocked","reason":"stage2_reconciliation_unverified","reviewed":0}


def agreed_calendar_packet(approval_id, lead_id, ref, event):
    """Exact date/time from the independently audited signed meeting decision."""
    if not isinstance(ref,str) or not _PROVIDER_ID.fullmatch(ref):
        return None
    marker="[ashbel-wa-reply:"+hashlib.sha256(ref.encode()).hexdigest()+"]"
    output=(event or {}).get("output") or {}
    facts=(event or {}).get("facts") or {}
    action=(output.get("ceo_decision") or {}).get("next_action") or {}
    linked=action.get("verified_reply_lead") or {}
    meeting=linked.get("meeting_evidence") or {}
    draft=action.get("calendar_draft") or {}
    if (not event or event.get("status")!="analyzed" or event.get("source")!="canonical_whatsapp_reply"
            or event.get("source_event_id")!=marker or facts.get("lead_id")!=lead_id
            or facts.get("reply_marker")!=marker or linked.get("lead_id")!=lead_id or linked.get("receipt")!=marker
            or linked.get("reply_disposition")!="meeting_agreed"
            or linked.get("meeting_evidence")!=facts.get("reply_meeting_evidence")
            or (output.get("independent_auditor") or {}).get("passed") is not True
            or output.get("external_execution") is not False
            or action.get("code")!="prepare_agreed_meeting_calendar"
            or draft.get("meeting_date")!=meeting.get("date") or draft.get("meeting_time")!=meeting.get("time")
            or draft.get("lead_id")!=lead_id or draft.get("event_created") is not False
            or draft.get("needs_approval") is not True):
        return None
    try:
        when=dt.datetime.fromisoformat(meeting["date"]+"T"+meeting["time"]).replace(tzinfo=IL)
        duration=draft["duration_min"]
        if when<=dt.datetime.now(IL) or type(duration) is not int or not 5<=duration<=240:
            return None
    except (ValueError,TypeError,KeyError):
        return None
    return {"transport_approval_id":approval_id,"reply_event_id":event["id"],"lead_id":lead_id,
            "reply_marker":marker,"meeting_date":meeting["date"],"meeting_time":meeting["time"],
            "duration_min":duration,"title":draft["meeting_title"],"notes":draft["notes"],
            "task_id":"phase2-meeting:"+lead_id,"customer_notification":False}


def sync_agreed_calendar(status, approval_id, calendar_digest, *, recheck, load_context=None, load_policy=None,
                         lookup=None, write=None, read_day=None):
    """Explicit owner-approved internal calendar upsert with exact readback.

    Never notify the customer, create a meeting from a mere proposal, or treat
    a prefilled link or provider acceptance as a saved exact event.
    """
    from services.integrations.first_contact_transport import activated, digest
    from services.business_events.runtime import get_event
    from services.business_events.departments import verified_reply_lead
    from services.integrations.business_source import load_business_context
    from services.integrations.governing_spec import load_governing_spec
    from services.integrations.calendar import CalendarEvent,calendar_service,read_owner_day
    from services.storage.db import get_session
    from services.storage.models.approval import ApprovalModel
    from sqlalchemy.exc import IntegrityError
    blocked=lambda reason:{"status":"blocked","reason":reason,"calendar_written":False,"sent_outreach":False}
    if not activated() or not status.get("canonical_reply_review_verified"):
        return blocked("phase2_agreed_meeting_not_activated")
    try:
        event=(lookup or get_event)(status.get("review_event_id"))
        packet=agreed_calendar_packet(approval_id,status["lead_id"],status["inbound_provider_message_id"],event)
        if not packet or digest(packet)!=calendar_digest or status.get("calendar_digest")!=calendar_digest:
            return blocked("exact_agreed_calendar_confirmation_required")
        policy=(load_policy or load_governing_spec)()
        context=(load_context or load_business_context)()
        if (policy.get("health")!="read_ok" or not policy.get("revision") or context.get("health")!="read_ok"
                or context.get("source_freshness")!="verified_same_version" or not context.get("snapshot_sha256")
                or verified_reply_lead(event,context)!=(event["output"]["ceo_decision"]["next_action"]["verified_reply_lead"])):
            return blocked("current_calendar_agreement_or_canonical_identity_unverified")
        from services.integrations.business_source import contact_permission_state
        targets=[r for r in context.get("prospect_records",[]) if r.get("id")==packet["lead_id"]]
        if (len(targets)!=1 or contact_permission_state(targets[0].get("contact_permission"),targets[0].get("status"),
                targets[0].get("source_verification_status"))=="blocked"
                or targets[0].get("status") in {"סגור","נסגר","לא רלוונטי","סגר אצל אחר"}):
            return blocked("current_calendar_lead_closed_or_contact_blocked")
        # A later current refusal or changed agreement prevents either
        # a first upsert or a replay.
        def still_current():
            latest=recheck()
            return (latest.get("calendar_digest")==calendar_digest and latest.get("canonical_reply_review_verified") is True
                    and latest.get("contact_permission") not in {"revoked","review_hold"})
        if not still_current():
            return blocked("current_calendar_agreement_changed")
        aid=str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:canonical_agreed_calendar:"+calendar_digest))
        action="canonical_agreed_meeting_calendar"
        def valid(row):
            return (row and row.action==action and row.details==packet and row.status=="approved"
                    and row.requested_by=="canonical_agreed_calendar_review" and row.resolved_by=="owner"
                    and row.resolved_at)
        try:
            with get_session() as db:
                row=db.get(ApprovalModel,aid)
                if row is None:
                    db.add(ApprovalModel(id=aid,action=action,details=packet,risk_level=2,status="approved",
                                         requested_by="canonical_agreed_calendar_review",resolved_by="owner",
                                         resolved_at=dt.datetime.now(dt.timezone.utc).isoformat(),
                                         note="Exact internal calendar event owner approval; no customer notification."))
                elif not valid(row):
                    return blocked("calendar_approval_identity_conflict")
        except IntegrityError:
            pass
        with get_session() as db:
            if not valid(db.get(ApprovalModel,aid)):
                return blocked("calendar_approval_readback_unverified")
        if not still_current():
            return blocked("current_calendar_agreement_changed")
        calendar=CalendarEvent(title=packet["title"],date=packet["meeting_date"],time=packet["meeting_time"],
             duration_min=packet["duration_min"],notes=packet["notes"],lead_id=packet["lead_id"],task_id=packet["task_id"])
        outcome=(write or calendar_service.create_event)(calendar)
        if not outcome.success or outcome.mode!="api" or not outcome.event_id:
            return {"status":"calendar_unverified","reason":outcome.error or "calendar_readback_unverified",
                    "calendar_written":None if outcome.mode=="api" else False,"sent_outreach":False,
                    "approval_id":aid}
        # Existing calendar service verifies full provider event and private
        # marker; independently verify exact date/time/id from authorized day.
        read=(read_day or read_owner_day)(packet["meeting_date"])
        matches=[r for r in read.get("events",[]) if r.get("event_id")==outcome.event_id]
        start=dt.datetime.fromisoformat(packet["meeting_date"]+"T"+packet["meeting_time"]).replace(tzinfo=IL)
        end=start+dt.timedelta(minutes=packet["duration_min"])
        actual_start=dt.datetime.fromisoformat(matches[0]["start"]) if len(matches)==1 else None
        actual_end=dt.datetime.fromisoformat(matches[0]["end"]) if len(matches)==1 else None
        if (read.get("status")!="read_ok" or len(matches)!=1 or matches[0].get("all_day")
                or matches[0].get("title")!=packet["title"] or actual_start.tzinfo is None or actual_end.tzinfo is None
                or actual_start.astimezone(IL)!=start or actual_end.astimezone(IL)!=end):
            return {"status":"calendar_unverified","reason":"exact_calendar_time_readback_unverified",
                    "calendar_written":None,"sent_outreach":False,"approval_id":aid}
        with get_session() as db:
            row=db.get(ApprovalModel,aid)
            if not valid(row):
                return {"status":"calendar_unverified","reason":"calendar_audit_readback_unverified","calendar_written":None,"sent_outreach":False}
            row.note="Exact internal calendar marker/date/time readback verified; id="+outcome.event_id
        return {"status":"calendar_verified","calendar_written":True,"sent_outreach":False,
                "approval_id":aid,"calendar_event_id":outcome.event_id,
                "calendar_start":start.isoformat()}
    except Exception:
        return {"status":"calendar_unverified","reason":"calendar_execution_or_readback_unverified",
                "calendar_written":None,"sent_outreach":False}


def project_stage2_conversation(packet, first, *, lookup=None, clock=time.time):
    """Advance from the latest verified outbound cycle, not an already answered reply.

    Keep the first-contact transport status for reconciliation. Follow-up
    delivery is a separate proof; a merely claimed or unsigned status never
    opens another response action. Any signed stop since first contact wins.
    """
    if not first.get("delivery_verified"):
        return first
    initial=inbox_after_delivery(packet,first["accepted_timestamp"],first["delivery_timestamp"],clock=clock)
    result=project_reviewed_reply(packet,{**first,**initial},lookup=lookup)
    if initial.get("contact_permission") in {"revoked","review_hold"}:
        return result
    from services.integrations.verified_lead_intake import BUSINESS_PHONE, canonical_reply_outbound_result
    from services.storage.db import get_session
    from services.storage.models.message import MessageModel
    from services.storage.models.approval import ApprovalModel
    from services.business_events.runtime import get_source_event
    try:
        replies=[]
        with get_session() as db:
            rows=(db.query(MessageModel).filter_by(channel="whatsapp",direction="outbound",lead_id=packet["lead_id"])
                  .filter(MessageModel.raw_payload.contains("canonical_whatsapp_reply"))
                  .order_by(MessageModel.created_at.desc(),MessageModel.id).limit(101).all())
            if len(rows)>100:
                raise ValueError("bounded_canonical_reply_history_required")
            for row in rows:
                # UTC persisted claim date is a stable review deadline; it
                # does not become evidence of provider acceptance.
                created=row.created_at
                if created.tzinfo is None:
                    created=created.replace(tzinfo=dt.timezone.utc)
                if created.timestamp()<first["accepted_timestamp"]-1:
                    continue
                raw=json.loads(row.raw_payload or "{}")
                approval=db.get(ApprovalModel,raw.get("approval_id")) if isinstance(raw,dict) else None
                details=(approval.details or {}) if approval else {}
                marker=details.get("reply_marker")
                if (not approval or approval.action!="canonical_whatsapp_reply_draft" or approval.status!="approved"
                        or approval.requested_by!="canonical_reply_review" or approval.resolved_by not in {"owner","lead_ops_api"}
                        or not approval.resolved_at or details.get("lead_id")!=packet["lead_id"]
                        or details.get("phone")!=packet["recipient"] or details.get("business_phone")!=BUSINESS_PHONE
                        or not isinstance(marker,str) or not re.fullmatch(r"\[ashbel-wa-reply:[a-f0-9]{64}\]",marker)
                        or not isinstance(details.get("reply_event_id"),str)
                        or not re.fullmatch(r"[a-f0-9]{64}",str(details.get("draft_sha256","")))
                        or approval.id!=str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:canonical_reply_draft:"+
                            details["reply_event_id"]+":"+details["draft_sha256"]))):
                    raise ValueError("canonical_reply_approval_unverified")
                proof=canonical_reply_outbound_result(row,details,approval.id,packet["phone_id"],clock=clock)
                if proof.get("reason")=="reply_already_claimed_by_different_draft":
                    raise ValueError("canonical_reply_identity_unverified")
                sent_stamp=created.timestamp()
                if row.sent_at_il:
                    sent=dt.datetime.fromisoformat(row.sent_at_il)
                    if sent.tzinfo is not None and 0<sent.timestamp()<=clock()+300:
                        sent_stamp=sent.timestamp()
                replies.append((sent_stamp,marker,details["reply_event_id"],proof))
        if not replies:
            return result
        replies.sort(key=lambda item:item[0],reverse=True)
        if len(replies)>1 and replies[0][0]==replies[1][0]:
            raise ValueError("canonical_reply_order_ambiguous")
        stamp,marker,event_id,proof=replies[0]
        # The approved response must be linked to the exact audited inbound
        # event. A stale or unmatched approval cannot reset the follow-up clock.
        event=(lookup or get_source_event)("canonical_whatsapp_reply",marker)
        facts=(event or {}).get("facts") or {}
        output=(event or {}).get("output") or {}
        action=((output.get("ceo_decision") or {}).get("next_action") or {})
        if (not event or event.get("id")!=event_id or event.get("status")!="analyzed"
                or facts.get("lead_id")!=packet["lead_id"] or facts.get("reply_marker")!=marker
                or (output.get("independent_auditor") or {}).get("passed") is not True
                or output.get("external_execution") is not False
                or (action.get("verified_reply_lead") or {}).get("receipt")!=marker):
            raise ValueError("canonical_reply_event_unverified")
        # Remove stale first-contact response fields when a newer outbound
        # actually answers the very receipt. Preserve independently actionable
        # engineering/meeting evidence from an earlier reviewed response.
        if (result.get("reply_disposition") in {"spec_received","meeting_agreed"}
                and result.get("review_event_id")==event_id):
            return {**result,"latest_followup_status":proof["status"],
                "latest_followup_delivery_verified":proof.get("delivery_verified") is True}
        base={k:v for k,v in first.items() if k not in {"next_action","internal_due","action_owner"}}
        base.update(latest_followup_status=proof["status"],
                    latest_followup_delivery_verified=proof.get("delivery_verified") is True)
        if proof.get("delivery_verified"):
            observed=inbox_after_delivery(packet,proof["accepted_timestamp"],proof["delivery_timestamp"],clock=clock)
            return project_reviewed_reply(packet,{**base,**observed},lookup=lookup)
        # No-response status is only meaningful after a proven delivery.
        return {**base,"next_action":"review_failed_delivery" if proof.get("status")=="provider_failed" else "verify_provider_status",
                "action_owner":"sales","internal_due":action_deadline(stamp),"reply_disposition":"unknown",
                "contact_permission":"unchanged"}
    except Exception:
        # Never repeat the previous reply suggestion on ambiguous later
        # outbound history; the known first delivery remains an audit fact.
        safe={k:v for k,v in first.items() if k not in {"next_action","internal_due","action_owner"}}
        return {**safe,"next_action":"verify_inbound_history","action_owner":"sales",
                "internal_due":initial.get("internal_due"),"reply_disposition":"unknown",
                "contact_permission":"unchanged","latest_followup_status":"unverified",
                "latest_followup_delivery_verified":False}
