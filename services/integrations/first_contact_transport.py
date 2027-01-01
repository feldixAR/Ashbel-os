"""Guarded first outbound WhatsApp template, using the existing approval/message ledger.

No autonomous activation, inferred consent, fallback message or retry. The only
live adapter is the verified Meta template endpoint. All tests inject receipts.
"""
import datetime as dt
import hashlib
import json
import os
import re
import time
import uuid
from zoneinfo import ZoneInfo

from services.integrations.verified_lead_intake import (
    BUSINESS_PHONE, blocked, classify_verified_reply, norm, phone,
    prepare_first_contact_preview, reply_target,
)


def activated():
    # Independent deployment switches must be explicitly set only after
    # acceptance and owner activation. No code or migration defaults them on.
    return all(os.getenv(key,"").lower()=="true" for key in (
        "ASHBEL_PHASE1_BUSINESS_ACCEPTED", "ASHBEL_PHASE2_OUTREACH_ENABLED",
        "ASHBEL_CANONICAL_WHATSAPP_SEND_ENABLED", "ASHBEL_CRM_WRITEBACK_ENABLED"))


def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def _draft_id(recipient, draft_digest=None):
    from services.storage.repositories.approval_repo import canonical_draft_id
    return canonical_draft_id(recipient, draft_digest)


def _attempt_id(recipient):
    return str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:whatsapp:first-contact:"+recipient))


def _transport_id(recipient, draft_approval_id=None):
    from services.storage.repositories.approval_repo import canonical_transport_id
    return canonical_transport_id(recipient, draft_approval_id)


def _current_draft(recipient):
    from services.storage.repositories.approval_repo import ApprovalRepository
    return ApprovalRepository().current_canonical_first_contact_draft(recipient)


def _read_current_transport(recipient, draft_approval_id):
    from services.storage.db import get_session
    from services.storage.repositories.approval_repo import current_first_contact_transport
    with get_session() as session:
        row = current_first_contact_transport(session, recipient, draft_approval_id)
        return {k:getattr(row,k) for k in ("id","action","details","requested_by","resolved_by","resolved_at")} if row else None


def _read_approval(approval_id, action, *, include_superseded=False):
    from services.storage.db import get_session
    from services.storage.models.approval import ApprovalModel
    if not isinstance(approval_id,str) or not re.fullmatch(r"[a-f0-9-]{36}",approval_id):
        return None
    with get_session() as session:
        row=session.get(ApprovalModel,approval_id)
        if (not row or row.action!=action or row.status not in ({"approved","superseded"} if include_superseded else {"approved"}) or not row.resolved_at
                or not isinstance(row.details,dict)):
            return None
        return {k:getattr(row,k) for k in ("id","action","details","requested_by","resolved_by","resolved_at","status")}


def template_parameters(template, draft):
    """Render an approved body exactly; unsupported components/variables HOLD.

    Positional text parameters may be extracted only when the complete
    rendered template equals the already approved draft byte for byte.
    """
    if not isinstance(template,dict) or template.get("status")!="APPROVED":
        raise ValueError("meta_template_unverified")
    body=template.get("body")
    if not isinstance(body,str) or not isinstance(draft,str) or not 1<=len(draft)<=1024:
        raise ValueError("template_body_unverified")
    parts=re.split(r"\{\{([1-9][0-9]*)\}\}",body)
    if len(parts)==1:
        if body!=draft or "{{" in body or "}}" in body:
            raise ValueError("approved_template_draft_mismatch")
        return []
    numbers=parts[1::2]
    literals=parts[::2]
    if (numbers!=[str(i) for i in range(1,len(numbers)+1)] or len(numbers)>20
            or len("".join(literals).strip())<10 or any("{{" in p or "}}" in p for p in literals)
            or any(not p for p in literals[1:-1])):
        raise ValueError("unsupported_template_parameter_structure")
    expression="".join(re.escape(literal)+(r"([^\r\n\t{}]{1,1024}?)" if i<len(numbers) else "")
                       for i,literal in enumerate(literals))
    match=re.fullmatch(expression,draft)
    if not match:
        raise ValueError("approved_template_draft_mismatch")
    values=list(match.groups())
    if any(not p.strip() or any(ord(c)<32 for c in p) for p in values):
        raise ValueError("template_parameters_invalid")
    return values


def _receipt_from_row(row, provider_message_id, recipient, phone_id):
    if (not row or row.id!=str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:whatsapp:inbound:"+provider_message_id))
            or row.provider_message_id!=provider_message_id or row.channel!="whatsapp"
            or row.direction!="inbound" or row.status!="received" or not row.body):
        return None
    try:
        meta=json.loads(row.raw_payload or "{}")
    except (TypeError,ValueError):
        return None
    if (meta.get("phone_id")!=phone_id or meta.get("display_phone")!=BUSINESS_PHONE
            or meta.get("sender")!=recipient):
        return None
    return {"id":provider_message_id,"body":row.body,"sender":recipient,
        "provider_timestamp":meta.get("provider_timestamp"),"channel":"whatsapp",
        "display_phone":BUSINESS_PHONE,"verified":True}


def _explicit_project_consent(body, project_name):
    """Require one complete, direct, project-specific opt-in clause.

    Merely mentioning agreement, Ashbel, WhatsApp and a project in separate
    clauses is not consent. Never accept quotations, added clauses or a
    different project whose name starts with the approved project's name.
    """
    value=norm(body)
    title=norm(project_name)
    if not title or not value or classify_verified_reply(value)["disposition"] in {"opt_out","contact_hold","refused"}:
        return False
    exact_title=re.escape(title)
    hebrew=(r"אני (?:מסכים|מסכימה|מאשר|מאשרת) לקבל (?:הודעות|פניות) "
            r"(?:(?:ב|דרך )?(?:וואטסאפ|ווטסאפ)|whatsapp) "
            r"מאשבל(?: מערכות)?(?: אלומיניום)? "
            r"(?:בנוגע לפרויקט|לגבי פרויקט|על פרויקט|על) "+exact_title+r"[.!]?")
    english=(r"i (?:agree|consent) to receive (?:whatsapp messages|messages (?:on|via) whatsapp) "
             r"from ashbel(?: aluminum)? (?:regarding project|about project|regarding|about) "
             +exact_title+r"[.!]?")
    return bool(re.fullmatch(hebrew,value) or re.fullmatch(english,value))


def read_verified_consent(provider_message_id, recipient, phone_id, project_name, rows, lead_id, *, now=None):
    """Require a signed, current, specific opt-in and canonical review marker.

    Public invitations, an owner's boolean and merely having a phone number
    are not consent. No new opt-in is manufactured from an old conversation.
    """
    from services.storage.db import get_session
    from services.storage.models.message import MessageModel
    from services.integrations.business_source import contact_permission_state
    from services.integrations.verified_lead_intake import contact_suppressed
    clock=now or time.time
    if provider_message_id in (None,""):
        # Owner does not need to hunt for provider IDs. Resolve a uniquely
        # newest, explicitly scoped receipt from the existing signed inbox.
        with get_session() as session:
            candidates=(session.query(MessageModel).filter_by(channel="whatsapp",direction="inbound")
                .filter(MessageModel.raw_payload.contains(recipient)).limit(1001).all())
            if len(candidates)>1000:
                return None
            resolved=[]
            for row in candidates:
                ref=row.provider_message_id
                if not isinstance(ref,str) or not re.fullmatch(r"wamid\.[A-Za-z0-9_+/=.-]{1,114}",ref):
                    continue
                receipt=_receipt_from_row(row,ref,recipient,phone_id)
                stamp=(receipt or {}).get("provider_timestamp")
                if (receipt and type(stamp) is int and 0<=clock()-stamp<=30*86400
                        and _explicit_project_consent(receipt["body"],project_name)):
                    resolved.append((stamp,ref))
            resolved.sort(reverse=True)
            if not resolved or (len(resolved)>1 and resolved[0][0]==resolved[1][0]):
                return None
            provider_message_id=resolved[0][1]
    if not isinstance(provider_message_id,str) or not re.fullmatch(r"wamid\.[A-Za-z0-9_+/=.-]{1,114}",provider_message_id):
        return None
    with get_session() as session:
        matches=session.query(MessageModel).filter_by(channel="whatsapp",direction="inbound",
            provider_message_id=provider_message_id).limit(2).all()
        receipt=_receipt_from_row(matches[0],provider_message_id,recipient,phone_id) if len(matches)==1 else None
        if not receipt:
            return None
        stamp=receipt["provider_timestamp"]
        if type(stamp) is not int or not 0<=clock()-stamp<=30*86400:
            return None
        if not _explicit_project_consent(receipt["body"],project_name):
            return None
        target=reply_target(rows,receipt,lead_id)
        marker="[ashbel-wa-reply:"+hashlib.sha256(provider_message_id.encode()).hexdigest()+"]"
        if (target["status"]!="matched" or target["note"].count(marker)!=1
                or contact_suppressed(target["note"])
                or contact_permission_state(target["cells"][38],target["cells"][1],target["cells"][39])!="actionable"):
            return None
    from services.integrations.verified_lead_intake import signed_contact_stop_since
    if signed_contact_stop_since(recipient,phone_id,stamp):
        return None
    return {"provider_message_id":provider_message_id,"sender":recipient,"phone_id":phone_id,
            "provider_timestamp":stamp,"body_sha256":hashlib.sha256(receipt["body"].encode()).hexdigest(),
            "crm_receipt_marker":marker,"crm_row_sha256":digest(target["cells"])}


def prepare_transport(rows, data, *, phone_id, phase1_binding, candidate, existing_outbound,
                      verify_template, read_consent=read_verified_consent):
    if not activated():
        return blocked("phase2_transport_not_activated")
    preview=prepare_first_contact_preview(rows,data,phone_id=phone_id,existing_outbound=existing_outbound,
                                          phase1_binding=phase1_binding)
    if preview["status"]!="first_contact_preview_only":
        return preview
    details=preview["approval_details"]
    recipient=details["recipient"]
    if len(details["lead_id"])>36:
        return blocked("canonical_message_lead_id_too_long")
    approval_id=data.get("approval_id")
    approval=_read_approval(approval_id,"canonical_whatsapp_first_contact_draft")
    expected={**details,"approval_digest":preview["approval_digest"],"draft_body":data["draft_body"],
              "channel":"whatsapp","transport_authorized":False}
    try:
        current = _current_draft(recipient)
    except Exception:
        return blocked("current_exact_phase1_draft_approval_required")
    if (not approval or not current or current["id"]!=approval_id
            or approval_id not in {_draft_id(recipient), _draft_id(recipient, preview["approval_digest"])}
            or approval["details"]!=expected
            or approval["requested_by"]!="canonical_first_contact_review"
            or approval["resolved_by"]!="lead_ops_api"):
        return blocked("current_exact_phase1_draft_approval_required")
    consent=read_consent(data.get("consent_provider_message_id"),recipient,phone_id,
                         candidate.get("project_name"),rows,details["lead_id"])
    if not consent:
        return blocked("signed_current_customer_consent_unverified")
    template=verify_template(details["template_name"],details["template_language"])
    if (not isinstance(template,dict) or template.get("name")!=details["template_name"]
            or template.get("language")!=details["template_language"] or template.get("phone_id")!=phone_id
            or not isinstance(template.get("template_id"),str) or not re.fullmatch(r"[0-9]{5,30}",template["template_id"])
            or not isinstance(template.get("waba_id"),str) or not re.fullmatch(r"[0-9]{5,30}",template["waba_id"])):
        return blocked("approved_template_unverified")
    try:
        parameters=template_parameters(template,data["draft_body"])
    except ValueError as exc:
        return blocked(str(exc))
    packet={"draft_approval_id":approval_id,"draft_approval_digest":preview["approval_digest"],
            "lead_id":details["lead_id"],"recipient":recipient,"phone_id":phone_id,
            "business_phone":BUSINESS_PHONE,"phase1_binding":phase1_binding,
            "draft_sha256":details["draft_sha256"],"draft_body":data["draft_body"],
            "template":template,"parameters":parameters,"consent":consent,
            "transport_authorized":True}
    return {"status":"first_contact_transport_preview","transport_digest":digest(packet),
            "transport_details":packet,"sent_outreach":False,"delivery_verified":False,
            "can_send":False,"approval_required":True}


def _result(row, packet, transport_approval_id):
    message_id=_attempt_id(packet["recipient"])
    from services.integrations.stage2_progression import action_deadline
    due=action_deadline(time.time())
    unknown={"status":"outcome_unverified","reason":"do_not_retry_reconcile_provider",
             "message_record_id":message_id,"sent_outreach":None,"delivery_verified":False,"crm_written":False,
             "action_owner":"sales","internal_due":due,"next_action":"verify_provider_status"}
    try:
        meta=json.loads(row.raw_payload or "{}")
    except (ValueError,TypeError):
        return unknown
    expected={"kind":"canonical_whatsapp_first_contact","draft_approval_id":packet["draft_approval_id"],
              "transport_approval_id":transport_approval_id,"transport_digest":digest(packet),
              "phone_id":packet["phone_id"],"display_phone":BUSINESS_PHONE,"recipient":packet["recipient"]}
    if (row.id!=message_id or row.lead_id!=packet["lead_id"] or row.channel!="whatsapp" or row.direction!="outbound"
            or row.body!=packet["draft_body"] or any(meta.get(k)!=v for k,v in expected.items())):
        return {**unknown,"reason":"first_contact_claim_identity_conflict"}
    notes=meta.get("crm_receipts") or {}
    if row.status=="send_rejected":
        return {**unknown,"status":"provider_rejected","sent_outreach":False,
                "provider_error_code":meta.get("provider_error_code"),
                "crm_note_status":"verified" if notes.get("rejected") else "not_verified",
                "next_action":"review_provider_rejection"}
    if row.provider_message_id and row.status in {"sent","delivered","read","failed"}:
        signed=meta.get("signed_provider_status") or {}
        try:
            accepted_at=dt.datetime.fromisoformat(row.sent_at_il).timestamp()
            stamp=signed.get("provider_timestamp")
            timestamp_valid=type(stamp) is int and accepted_at-300<=stamp<=time.time()+300
        except (TypeError,ValueError):
            timestamp_valid=False
        valid_status=(signed.get("provider_message_id")==row.provider_message_id
                      and signed.get("recipient")==packet["recipient"] and signed.get("phone_id")==packet["phone_id"]
                      and signed.get("status")==row.status and timestamp_valid)
        delivered=bool(valid_status and row.status in {"delivered","read"})
        failed=bool(valid_status and row.status=="failed")
        kind="delivered" if delivered else "failed" if failed else "accepted"
        return {**unknown,"status":"provider_failed" if failed else "accepted",
                "provider_status":row.status if valid_status else "accepted",
                "provider_message_id":row.provider_message_id,"sent_outreach":True,
                "delivery_verified":delivered,"lead_id":packet["lead_id"],
                "crm_note_status":"verified" if notes.get(kind) else "not_verified",
                "next_action":"review_customer_response" if delivered else "review_failed_delivery" if failed else "verify_provider_status",
                **({"accepted_timestamp":accepted_at,"delivery_timestamp":stamp} if delivered else {})}
    return unknown


def read_transport_status(draft_approval_id):
    """Reconcile only existing identity-bound records, no provider POST."""
    from services.storage.db import get_session
    from services.storage.models.message import MessageModel
    draft=_read_approval(draft_approval_id,"canonical_whatsapp_first_contact_draft",include_superseded=True)
    if not draft:
        return blocked("first_contact_draft_approval_missing")
    recipient=draft["details"].get("recipient")
    draft_digest=draft["details"].get("approval_digest")
    if (not recipient or phone(recipient)!=recipient or not isinstance(draft_digest,str)
            or draft_approval_id not in {_draft_id(recipient),_draft_id(recipient,draft_digest)}):
        return blocked("first_contact_draft_approval_identity_conflict")
    try:
        current=_current_draft(recipient)
        if draft["status"]=="superseded":
            return {"status":"draft_superseded","current_approval_id":current["id"] if current else None,
                    "sent_outreach":False,"delivery_verified":False}
        if not current or current["id"]!=draft_approval_id:
            return blocked("first_contact_current_draft_approval_required")
        transport=_read_current_transport(recipient,draft_approval_id)
    except Exception:
        return blocked("first_contact_transport_identity_conflict")
    if not transport:
        return {"status":"draft_only","sent_outreach":False,"delivery_verified":False}
    packet=transport["details"]
    if (transport["requested_by"]!="canonical_first_contact_transport_review" or transport["resolved_by"]!="owner"
            or packet.get("transport_authorized") is not True
            or packet.get("draft_approval_id")!=draft_approval_id or packet.get("recipient")!=recipient):
        return blocked("first_contact_transport_identity_conflict")
    with get_session() as session:
        row=session.get(MessageModel,_attempt_id(recipient))
        result=_result(row,packet,transport["id"]) if row else {
            "status":"transport_approved_without_attempt","sent_outreach":False,"delivery_verified":False}
    if result.get("delivery_verified"):
        from services.integrations.stage2_progression import project_stage2_conversation
        result=project_stage2_conversation(packet,result)
    return result


def record_transport_outcome(draft_approval_id, read_rows, replace_note):
    """Record only an observed provider outcome in the current canonical CRM.

    A later opt-out does not erase prior message history; no new outreach,
    permission or stage is inferred. The existing evidence-note CAS/readback is
    reused, and replay cannot append the same accepted/delivered/failure note.
    """
    from services.storage.db import get_session
    from services.storage.models.message import MessageModel
    from services.integrations.verified_lead_intake import _record_evidence_note
    result=read_transport_status(draft_approval_id)
    if result.get("status") not in {"accepted","provider_failed","provider_rejected"}:
        return result
    draft=_read_approval(draft_approval_id,"canonical_whatsapp_first_contact_draft")
    recipient=draft["details"]["recipient"]
    approved=_read_current_transport(recipient,draft_approval_id)
    packet=approved["details"]
    consent_id=packet["consent"]["provider_message_id"]
    with get_session() as session:
        receipt_row=session.get(MessageModel,str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:whatsapp:inbound:"+consent_id)))
        receipt=_receipt_from_row(receipt_row,consent_id,recipient,packet["phone_id"])
    if not receipt or hashlib.sha256(receipt["body"].encode()).hexdigest()!=packet["consent"]["body_sha256"]:
        return {**result,"crm_note_status":"unverified","crm_note_reason":"consent_receipt_identity_missing"}
    if result["status"]=="provider_rejected":
        kind,text,identity="rejected","Meta דחתה את הפנייה; לא נשלחה הודעה.",result["message_record_id"]
    elif result["status"]=="provider_failed":
        kind,text,identity="failed","התקבלה אסמכתת כשל מסירה.",result["provider_message_id"]
    elif result.get("delivery_verified"):
        kind,text,identity="delivered","התקבלה אסמכתת מסירה חתומה.",result["provider_message_id"]
    else:
        kind,text,identity="accepted","Meta קיבלה את הפנייה; אין בכך ראיית מסירה.",result["provider_message_id"]
    marker="[ashbel-wa-first-"+kind+":"+hashlib.sha256(identity.encode()).hexdigest()+"]"
    line=marker+" "+text+" | message:"+result["message_record_id"]+" | sha256:"+packet["draft_sha256"]
    note=_record_evidence_note(receipt,packet["lead_id"],marker,line,read_rows,replace_note)
    if note.get("status")!="verified":
        return {**result,"crm_note_status":"unverified","crm_written":note.get("crm_written"),"crm_note_reason":note.get("reason")}
    try:
        with get_session() as session:
            stored=session.query(MessageModel).filter_by(id=result["message_record_id"]).with_for_update().one_or_none()
            if not stored or stored.raw_payload is None:
                raise ValueError("message_record_missing")
            meta=json.loads(stored.raw_payload)
            if meta.get("transport_digest")!=digest(packet):
                raise ValueError("message_identity_changed")
            receipts=meta.get("crm_receipts") or {}
            receipts[kind]=marker
            meta["crm_receipts"]=receipts
            stored.raw_payload=json.dumps(meta,sort_keys=True,separators=(",",":"))
        current=read_transport_status(draft_approval_id)
        return {**current,"crm_written":note.get("crm_written"),"crm_note_marker":marker}
    except Exception:
        return {**result,"crm_written":note.get("crm_written"),"crm_note_status":"unverified"}


def read_candidate_draft_status(opportunity_id):
    """Owner-visible lifecycle of the existing canonical opportunity approval."""
    from services.storage.db import get_session
    from services.storage.models.approval import ApprovalModel
    if not isinstance(opportunity_id,str) or not re.fullmatch(r"[0-9a-f]{64}",opportunity_id):
        return blocked("opportunity_identity_unverified")
    with get_session() as session:
        rows=(session.query(ApprovalModel).filter_by(action="canonical_whatsapp_first_contact_draft",
             requested_by="canonical_first_contact_review",status="approved")
             .filter(ApprovalModel.details["phase1_binding"]["opportunity_id"].as_string()==opportunity_id)
             .limit(2).all())
        matches=[r.id for r in rows]
        if not matches:
            return {"status":"no_draft_approval","sent_outreach":False,"delivery_verified":False}
        if len(matches)!=1:
            return blocked("opportunity_approval_identity_ambiguous")
    return {**read_transport_status(matches[0]),"approval_id":matches[0]}


def execute_transport(preview, data, *, send_template, recheck_current, record_approval):
    """Separate exact send approval + deterministic ledger claim before POST."""
    from sqlalchemy.exc import IntegrityError
    from services.storage.db import get_session
    from services.storage.models.message import MessageModel
    if not activated():
        return blocked("phase2_transport_not_activated")
    if preview.get("status")!="first_contact_transport_preview":
        return preview
    packet=preview["transport_details"]
    if (data.get("confirm_send") is not True or data.get("transport_digest")!=digest(packet)
            or preview.get("transport_digest")!=digest(packet)):
        return blocked("exact_transport_confirmation_required")
    recipient=packet["recipient"]
    attempt_id=_attempt_id(recipient)
    draft_id=packet["draft_approval_id"]
    try:
        transport_id=record_approval(packet)
    except ValueError:
        return blocked("first_contact_current_draft_or_transport_approval_changed")
    except Exception:
        return blocked("first_contact_transport_approval_readback_unverified")
    if transport_id not in {_transport_id(recipient),_transport_id(recipient,draft_id)}:
        return blocked("first_contact_transport_approval_readback_unverified")
    metadata={"kind":"canonical_whatsapp_first_contact","draft_approval_id":packet["draft_approval_id"],
        "transport_approval_id":transport_id,"transport_digest":digest(packet),"phone_id":packet["phone_id"],
        "display_phone":BUSINESS_PHONE,"recipient":recipient}
    raw=json.dumps(metadata,sort_keys=True,separators=(",",":"))
    unknown={"status":"outcome_unverified","reason":"do_not_retry_reconcile_provider",
        "message_record_id":attempt_id,"sent_outreach":None,"delivery_verified":False,"crm_written":False}
    try:
        from services.storage.repositories.approval_repo import (
            lock_first_contact_recipient, current_first_contact_draft, current_first_contact_transport)
        with get_session() as session:
            lock_first_contact_recipient(session, recipient)
            current = current_first_contact_draft(session,recipient)
            approved = current_first_contact_transport(session,recipient,draft_id) if current and current.id==draft_id else None
            if not approved or approved.id != transport_id or approved.details != packet:
                return blocked("first_contact_current_draft_or_transport_approval_changed")
            existing=session.get(MessageModel,attempt_id)
            if existing:
                return _result(existing,packet,transport_id)
            session.add(MessageModel(id=attempt_id,lead_id=packet["lead_id"],channel="whatsapp",
                direction="outbound",body=packet["draft_body"],status="send_claimed",raw_payload=raw))
            session.flush()
    except IntegrityError:
        try:
            with get_session() as session:
                row=session.get(MessageModel,attempt_id)
                return _result(row,packet,transport_id) if row else unknown
        except Exception:
            return unknown
    except Exception:
        return unknown
    def claimed_metadata(row):
        if not row or row.status!="send_claimed":
            return None
        try:
            stored=json.loads(row.raw_payload or "{}")
            if {k:v for k,v in stored.items() if k!="pending_signed_provider_statuses"}!=json.loads(raw):
                return None
            return stored
        except (ValueError,AttributeError,TypeError):
            return None

    # Claim committed before the boundary. After claim any loss is reconciled,
    # not retried; re-check configuration, source and consent immediately.
    try:
        with get_session() as session:
            claimed=session.get(MessageModel,attempt_id)
            if claimed_metadata(claimed) is None:
                return unknown
        if not activated() or not recheck_current(packet):
            return unknown
        template=packet["template"]
        result=send_template(recipient,template["name"],template["language"],packet["parameters"])
        with get_session() as session:
            claimed=session.query(MessageModel).filter_by(id=attempt_id).with_for_update().one_or_none()
            stored=claimed_metadata(claimed)
            if stored is None:
                return unknown
            pending=stored.get("pending_signed_provider_statuses") or []
            provider_id=result.get("provider_message_id")
            if (result.get("status")=="accepted" and isinstance(provider_id,str)
                    and re.fullmatch(r"wamid\.[A-Za-z0-9_+/=.-]{1,114}",provider_id)
                    and not session.query(MessageModel).filter_by(provider_message_id=provider_id).first()):
                claimed.provider_message_id=provider_id
                claimed.status="sent"
                claimed.sent_at_il=dt.datetime.now(ZoneInfo("Asia/Jerusalem")).isoformat()
                # Bind an early signed receipt only to the accepted ID and
                # same recipient/account. Prefer delivery/read over failure
                # over merely sent. Preserve monotonic provider evidence.
                matching=[r for r in pending if isinstance(r,dict) and r.get("provider_message_id")==provider_id
                          and r.get("recipient")==recipient and r.get("phone_id")==packet["phone_id"]
                          and r.get("status") in {"sent","failed","delivered","read"}
                          and type(r.get("provider_timestamp")) is int]
                if matching:
                    levels={"sent":1,"failed":2,"delivered":3,"read":4}
                    latest=max(matching,key=lambda r:(levels[r["status"]],r["provider_timestamp"]))
                    claimed.status=latest["status"]
                    metadata["signed_provider_status"]=latest
                    if claimed.status=="delivered":
                        claimed.delivered_at_il=claimed.sent_at_il
                    elif claimed.status=="read":
                        claimed.read_at_il=claimed.sent_at_il
                claimed.raw_payload=json.dumps(metadata,sort_keys=True,separators=(",",":"))
            elif result.get("status")=="rejected" and type(result.get("error_code")) is int:
                claimed.status="send_rejected"
                metadata["provider_error_code"]=result["error_code"]
                claimed.raw_payload=json.dumps(metadata,sort_keys=True,separators=(",",":"))
            else:
                claimed.status="send_unknown"
        return read_transport_status(packet["draft_approval_id"])
    except Exception:
        return unknown
