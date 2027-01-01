"""Read-only daily follow-up projection from existing Stage-2 evidence.

This is not a second work queue. All entries are derived from the canonical
outbound ledger, signed inbox and reviewed CEO events against the current CRM
snapshot. Nothing is written, sent, scheduled, or inferred from silence.
"""
import datetime as dt
import json
import re
import time
from collections import defaultdict

from services.integrations.stage2_progression import action_deadline, project_stage2_conversation

_ACTION = {
    "verify_provider_status": "HOLD: לאמת אסמכתת ספק; אין להסיק מסירה או לשלוח שוב.",
    "review_failed_delivery": "HOLD: התקבל כשל מסירה; בדיקה פנימית בלבד, ללא פנייה חוזרת.",
    "review_provider_rejection": "HOLD: הספק דחה את הפנייה; לבדוק פנימית, לא לשלוח שוב.",
    "review_customer_response": "ממתינים לתגובה לאחר מסירה מאומתת; לבדוק ביום המעקב.",
    "review_no_response_hold": "HOLD: אין תגובה מאומתת לאחר מסירה; לבדוק מעקב פנימי בלבד, אין אישור לפנייה נוספת.",
    "review_ambiguous_inbound": "HOLD: אסמכתאות תשובה דו-משמעיות; לאמת פנימית לפני קידום.",
    "verify_inbound_history": "HOLD: קריאת היסטוריית תשובות לא אומתה; אין להסיק שאין מענה.",
    "review_verified_inbound": "התקבלה תשובה חתומה; לאמת את התוכן, התיעוד והצעד הבא מול ה-CRM.",
    "review_reply_internally": "התקבלה אסמכתת תשובה; לבדוק ולעדכן צעד פנימי, ללא פנייה אוטומטית.",
    "suppress_contact": "HOLD: חסימת פנייה בתוקף; אין לחייג או לשלוח הודעה.",
    "record_refusal_review": "HOLD: תועדה דחייה; לשמר את האסמכתה ולא לפנות.",
    "verify_decision_maker_internally": "HOLD: זהות איש הקשר אינה מתאימה; לאמת מקבל החלטה פנימית, ללא פנייה.",
    "review_meeting_request": "הוצעה פגישה; לבדוק תיאום, אין פגישה מוסכמת או אירוע ביומן.",
    "prepare_agreed_meeting_calendar": "הסכמת פגישה אומתה; לבדוק ולאשר בנפרד את טיוטת היומן, לא אירוע שנוצר.",
    "review_received_specification": "מפרט התקבל כקובץ מאומת; להעביר לבדיקה הנדסית, לא אישור מפרט או הצעה.",
    "verify_meeting_agreement": "HOLD: דווח על פגישה; לאמת הסכמה ותאריך ושעה מדויקים.",
    "review_received_attachment": "HOLD: דווח על מסמך; לאמת קבלה ותוכן לפני החלטה.",
    "review_document_or_quote_request": "התקבלה בקשת מפרט/הצעה; לבדוק התאמה והכנת צעד פנימי.",
    "verify_document_receipt": "HOLD: דווח על מפרט; לאמת את קבלת הקובץ בפועל.",
    "review_requested_details": "התבקשו פרטים; לבדוק תשובה מדויקת לאישור.",
    "review_next_business_step": "התקבלה התעניינות; לבדוק את הצעד העסקי הבא לאישור.",
    "review_ambiguous_stage2_identity": "HOLD: ראיות שלב 2 אינן משויכות באופן חד-משמעי; לאמת פנימית ולא לפנות.",
    "review_rejected_opportunity": "HOLD: ההזדמנות נדחתה על ידי הבעלים; לשמר ראיות בלבד, ללא פנייה.",
}

_OWNER = {"sales": "מכירות", "engineering": "הנדסה"}
_STOP = {"opt_out", "contact_hold", "refused", "wrong_contact"}
_BOUND = 500


def _due(value):
    try:
        return dt.date.fromisoformat(value).isoformat()
    except (ValueError, TypeError):
        return None


def _ledger_stamp(row, clock):
    """Stable due for an unresolved claim; never advance on each page refresh."""
    try:
        stamp = dt.datetime.fromisoformat(row.sent_at_il)
        if stamp.tzinfo is not None and 0 < stamp.timestamp() <= clock()+300:
            return stamp.timestamp()
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        stamp = row.created_at
        if stamp.tzinfo is None:  # TimestampMixin stores SQLite UTC
            stamp = stamp.replace(tzinfo=dt.timezone.utc)
        if 0 < stamp.timestamp() <= clock()+300:
            return stamp.timestamp()
    except (AttributeError, TypeError, ValueError, OverflowError):
        pass
    return None


def _task(info, result):
    record=info["record"]
    code=result.get("next_action")
    if code not in _ACTION:
        code="review_reply_internally"
    disposition=result.get("reply_disposition") or "unknown"
    hold=_ACTION[code].startswith("HOLD")
    return {"ref":"stage2:"+info["message_id"], "opportunity_id":info.get("opportunity_id"),
            "lead_id":info["lead_id"], "subject":str(record.get("name") or "מעקב שלב 2"),
            "next_action":_ACTION[code], "next_action_code":code,
            "status":"HOLD — בדיקה פנימית" if hold else "מעקב פנימי מבוסס אסמכתה",
            "owner":_OWNER.get(result.get("action_owner"), "מכירות"),
            "owner_code":result.get("action_owner") if result.get("action_owner") in _OWNER else "sales",
            "due_date":_due(result.get("internal_due")),
            "stage2_receipt_status":result.get("status"),
            "reply_disposition":disposition, "delivery_verified":result.get("delivery_verified") is True,
            "canonical_reply_review_verified":result.get("canonical_reply_review_verified") is True,
            "event_id":result.get("review_event_id"), "approval_id":info.get("draft_id"),
            "outreach_authorized":False}


def stage2_owner_task_projection(context, *, clock=time.time):
    """Return bounded owner-visible tasks and explicit read coverage.

    A signed/identity-bound delivery may open a response review, never another
    send. The latest signed stop overrides prior positive classification, and a
    reviewed response is reused only while its exact canonical note still exists.
    """
    if (context.get("health")!="read_ok" or context.get("source_freshness")!="verified_same_version"
            or not context.get("snapshot_sha256") or not _due(context.get("as_of_date_il"))):
        return {"status":"blocked","reason":"canonical_snapshot_unverified","items":[]}
    records=context.get("prospect_records",[])
    if not isinstance(records,list) or len(records)>10000:
        return {"status":"blocked","reason":"canonical_prospect_read_unbounded","items":[]}
    from services.storage.db import get_session
    from services.storage.models.message import MessageModel
    from services.storage.models.approval import ApprovalModel
    from services.storage.repositories.approval_repo import current_first_contact_draft, current_first_contact_transport
    from services.integrations.first_contact_transport import _result
    from services.integrations.business_source import _closed_status, contact_permission_state
    from services.business_events.runtime import get_source_event
    from services.business_events.departments import verified_reply_lead
    from services.business_events.owner_decisions import opportunity_decision

    by_lead=defaultdict(list)
    for record in records:
        if isinstance(record,dict) and isinstance(record.get("id"),str) and record["id"]:
            by_lead[record["id"]].append(record)

    pending=[]
    unresolved=0
    try:
        with get_session() as db:
            attempts=(db.query(MessageModel).filter_by(channel="whatsapp",direction="outbound")
                      .filter(MessageModel.raw_payload.contains("canonical_whatsapp_first_contact"))
                      .order_by(MessageModel.created_at.desc(),MessageModel.id)
                      .limit(_BOUND+1).all())
            if len(attempts)>_BOUND:
                return {"status":"blocked","reason":"stage2_outbound_ledger_read_unbounded","items":[]}
            for row in attempts:
                matches=by_lead.get(row.lead_id,[])
                if len(matches)!=1:
                    unresolved+=1
                    continue
                record=matches[0]
                if _closed_status(record.get("status")) or record.get("status") in {"נסגר","סגר אצל אחר"}:
                    continue
                stamp=_ledger_stamp(row,clock)
                due=action_deadline(stamp) if stamp is not None else None
                unknown={"status":"outcome_unverified","delivery_verified":False,
                    "next_action":"review_ambiguous_stage2_identity","action_owner":"sales","internal_due":due}
                info={"message_id":row.id,"lead_id":row.lead_id,"record":record}
                try:
                    meta=json.loads(row.raw_payload or "{}")
                    approval=db.get(ApprovalModel,meta.get("transport_approval_id")) if isinstance(meta,dict) else None
                    packet=(approval.details or {}) if approval else {}
                    binding=packet.get("phase1_binding") or {}
                    ident=binding.get("opportunity_id")
                    if isinstance(ident,str) and re.fullmatch(r"[a-f0-9]{64}",ident):
                        info["opportunity_id"]=ident
                    recipient=packet.get("recipient")
                    if not isinstance(recipient,str) or not info.get("opportunity_id"):
                        raise ValueError("stage2_packet_identity_unverified")
                    draft=current_first_contact_draft(db,recipient)
                    current=current_first_contact_transport(db,recipient,draft.id) if draft else None
                    if (not draft or not current or not approval or current.id!=approval.id
                            or packet.get("draft_approval_id")!=draft.id or packet.get("lead_id")!=row.lead_id
                            or packet.get("draft_body")!=draft.details.get("draft_body")
                            or packet.get("phase1_binding")!=draft.details.get("phase1_binding")
                            or packet.get("draft_approval_digest")!=draft.details.get("approval_digest")
                            or packet.get("draft_sha256")!=draft.details.get("draft_sha256")):
                        raise ValueError("stage2_current_approval_unverified")
                    info["draft_id"]=draft.id
                    result=_result(row,packet,current.id)
                    if result.get("reason")=="first_contact_claim_identity_conflict":
                        raise ValueError("stage2_claim_identity_unverified")
                    if not result.get("delivery_verified"):
                        result["internal_due"]=due
                    pending.append((info,packet,result))
                except (ValueError,AttributeError,TypeError,KeyError):
                    unresolved+=1
                    pending.append((info,None,unknown))
    except Exception:
        return {"status":"blocked","reason":"stage2_outbound_ledger_read_failed","items":[]}

    candidates=[]
    for info,packet,result in pending:
        if packet and result.get("delivery_verified"):
            # Only project the existing auditor decision if the fresh canonical
            # CRM still contains its exact, uniquely matched receipt and action.
            def lookup(source,marker):
                event=get_source_event(source,marker)
                if not event:
                    return None
                linked=verified_reply_lead(event,context)
                action=((event.get("output") or {}).get("ceo_decision") or {}).get("next_action") or {}
                if (not linked or action.get("verified_reply_lead")!=linked
                        or not context.get("spreadsheet_id")
                        or event.get("source_ref")!=context["spreadsheet_id"]+"#lead:"+info["lead_id"]
                        or action.get("execution")!="internal_review_only"
                        or action.get("owner") not in _OWNER or not _due(action.get("internal_due"))):
                    return None
                return event
            result=project_stage2_conversation(packet,result,lookup=lookup,clock=clock)
            if result.get("next_action") in {"verify_inbound_history","review_ambiguous_inbound"}:
                unresolved+=1
        record=info["record"]
        if record.get("contact_identity_status")=="ambiguous_shared_phone":
            result.update(next_action="review_ambiguous_stage2_identity")
        elif (contact_permission_state(record.get("contact_permission"),record.get("status"),record.get("source_verification_status"))=="blocked"
              and result.get("reply_disposition") not in _STOP):
            result.update(next_action="suppress_contact",reply_disposition="contact_hold")
        try:
            if info.get("opportunity_id") and opportunity_decision(info["opportunity_id"])=="REJECT":
                result.update(next_action="review_rejected_opportunity")
        except Exception:
            unresolved+=1
            result.update(next_action="review_ambiguous_stage2_identity")
        candidates.append(_task(info,result))

    # A single unique lead/opportunity gets a single task. Conflicting
    # identities do not create two outreach recommendations or merge CRM rows.
    components=[]
    for task in candidates:
        group=[task]
        adjacent=[old for old in components if any(
            item["lead_id"]==task["lead_id"] or (task.get("opportunity_id") and
            item.get("opportunity_id")==task["opportunity_id"]) for item in old)]
        for old in adjacent:
            group.extend(old)
            components.remove(old)
        components.append(group)
    items=[]
    for group in components:
        item=group[0]
        if len(group)>1:
            unresolved+=1
            due=min((x["due_date"] for x in group if x.get("due_date")),default=None)
            item={**item,"next_action":_ACTION["review_ambiguous_stage2_identity"],
                  "next_action_code":"review_ambiguous_stage2_identity","status":"HOLD — שיוך לא חד-משמעי",
                  "due_date":due,"delivery_verified":False,"canonical_reply_review_verified":False,
                  "reply_disposition":"unknown","event_id":None,"approval_id":None,
                  "linked_lead_ids":sorted({x["lead_id"] for x in group}),
                  "linked_opportunity_ids":sorted({x["opportunity_id"] for x in group if x.get("opportunity_id")})}
        items.append(item)
    return {"status":"partial" if unresolved else "read_ok",
            "reason":"stage2_identity_or_current_source_unverified" if unresolved else None,
            "checked_attempts":len(attempts),"unresolved_receipts":unresolved,
            "items":items}
