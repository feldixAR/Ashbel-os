"""Exact, owner-reviewed linkage of one signed inbound to one registered CRM row.

Never creates a lead or sends. Public invitation is not channel consent.
The only actionable WhatsApp permission comes from an exact, current signed
opt-in to Ashbel for this project, with no signed stop history.
"""
import datetime as dt
import hashlib
import json
import os
import re
import time
from urllib.parse import quote

from services.business_events.phase2_registration import (digest, registration_candidate, registration_enabled,
    verified_registration_claim)
from services.integrations.verified_lead_intake import (HEADERS, BUSINESS_PHONE, blocked,
    classify_verified_reply, contact_suppressed, norm, phone, reply_target, signed_contact_stop_since)
from services.integrations.first_contact_transport import _explicit_project_consent, _receipt_from_row


def _match_identity(body, packet, *, unique_title):
    """Do not match a bare phone, keyword or partial title."""
    value=norm(body)
    title=norm(packet["project_name"])
    city=norm(packet["city"])
    if len(title)<4 or not city or not value:
        return False
    if (re.search(r"לא מדובר ב|לא קשור ל|לא בקשר ל|not regarding|not about",value)
            or classify_verified_reply(body)["disposition"]=="wrong_contact"):
        return False
    if _explicit_project_consent(body,packet["project_name"]):
        return unique_title
    # An exact source URL + an exact title token, or a title immediately
    # followed by its city, is an explicit source-bound identity reference.
    # Owner separately confirms that this signed sender is the intended lead.
    title_token=r"(?<!\w)"+re.escape(title)+r"(?!\w)"
    complete_clause=r"(?=$|[.,;:](?=\s|$)|\s+(?:אל|לא|אני|אנחנו|אשמח|יש|מבקש|מבקשת|please|i|we)(?:\s|$))"
    city_token=re.escape(city)+r"(?!\w)"+complete_clause
    source_url=norm(packet["source_url"])
    exact_url=re.escape(source_url)+r"(?=$|\s|[.,](?=\s|$))"
    source_match=bool(re.search(r"(?<!\S)"+exact_url,value))
    # A title prefix followed by another project's suffix is not an exact
    # identity even if both listings share the same source URL.
    title_clause=bool(re.search(title_token+r"(?=$|[.,;:](?=\s|$)|\s+"+exact_url+r")",value))
    return bool((source_match and title_clause)
                or re.search(title_token+r"\s*(?:,|ב|in)\s*"+city_token,value))


def _registered_row(rows, prepared, receipt=None):
    if not isinstance(rows,list) or not rows or tuple(rows[0])!=HEADERS:
        raise ValueError("crm_schema_unverified")
    packet=prepared["review_packet"]
    values=[]
    for number, raw in enumerate(rows[1:],2):
        if not isinstance(raw,list) or len(raw)>len(HEADERS):
            raise ValueError("crm_row_invalid")
        values.append((number,raw+[""]*(len(HEADERS)-len(raw))))
    matches=[(n,row) for n,row in values if row[12]==prepared["lead_id"] or row[41]==prepared["source_key"]
             or prepared["opportunity_marker"] in str(row[11])]
    if len(matches)!=1:
        raise ValueError("registered_canonical_identity_missing_or_ambiguous")
    number,row=matches[0]
    if (row[12]!=prepared["lead_id"] or row[41]!=prepared["source_key"]
            or row[28]!=packet["source_url"] or norm(row[7])!=norm(packet["project_name"])
            or norm(row[5])!=norm(packet["city"]) or str(row[11]).count(prepared["opportunity_marker"])!=1
            or row[1] in {"סגור","נסגר","לא רלוונטי","סגר אצל אחר"}):
        raise ValueError("registered_canonical_identity_mismatch_or_closed")
    if not verified_registration_claim(opportunity_id=prepared["identity"],lead_id=row[12],source_key=row[41],
            project_name=row[7],city=row[5],source_url=row[28],source_history=row[11],
            revenue_axis=packet["revenue_axis"]):
        raise ValueError("durable_registration_review_or_claim_unverified")
    unique_title=sum(norm(r[7])==norm(packet["project_name"])
                     or norm(r[30])==norm(packet["project_name"]) for _,r in values)==1
    # Phone and signed receipt cannot be claimed by a second row.
    if receipt:
        marker="[ashbel-wa-reply:"+hashlib.sha256(receipt["id"].encode()).hexdigest()+"]"
        if any(n!=number and (phone(r[15])==receipt["sender"] or marker in str(r[11])) for n,r in values):
            raise ValueError("signed_contact_already_linked_to_other_crm_row")
    return {"row_number":number,"cells":row,"unique_title":unique_title}


def read_link_receipt(prepared, target, provider_id=None, *, now=None):
    from api.routes.webhooks import signed_webhook_ready, _configured_phone, _configured_display_phone
    from services.storage.db import get_session
    from services.storage.models.message import MessageModel
    from sqlalchemy import or_
    clock=now or time.time
    if not signed_webhook_ready() or _configured_display_phone()!=BUSINESS_PHONE:
        raise ValueError("signed_business_receipt_unavailable")
    phone_id=_configured_phone()
    packet=prepared["review_packet"]
    with get_session() as session:
        query=session.query(MessageModel).filter_by(channel="whatsapp",direction="inbound",status="received")
        if provider_id and not re.fullmatch(r"wamid\.[A-Za-z0-9_+/=.-]{1,114}",provider_id):
            raise ValueError("signed_provider_message_id_invalid")
        # Check all relevant candidates even when the owner supplies a selected
        # receipt: a newly arrived conflicting sender must not be ignored.
        filters=[MessageModel.body.icontains(packet["project_name"],autoescape=True),
                 MessageModel.body.contains(packet["source_url"],autoescape=True)]
        if provider_id:
            filters.append(MessageModel.provider_message_id==provider_id)
        matches=query.filter(or_(*filters)).limit(1001).all()
        if len(matches)>1000:
            raise ValueError("signed_receipt_search_ambiguous")
        receipts=[]
        for record in matches:
            try:
                meta=json.loads(record.raw_payload or "{}")
                sender=meta.get("sender")
                if not sender or phone(sender)!=sender or sender==BUSINESS_PHONE:
                    continue
                receipt=_receipt_from_row(record,record.provider_message_id,sender,phone_id)
                stamp=(receipt or {}).get("provider_timestamp")
                if (receipt and type(stamp) is int and 0<=clock()-stamp<=30*86400
                        and _match_identity(receipt["body"],packet,unique_title=target["unique_title"])):
                    receipts.append(receipt)
            except (AttributeError,TypeError,ValueError):
                continue
    if not receipts:
        raise ValueError("no_current_signed_receipt_matching_exact_project")
    if len({r["sender"] for r in receipts})!=1:
        raise ValueError("multiple_signed_senders_for_project_require_identity_review")
    if provider_id:
        selected=[r for r in receipts if r["id"]==provider_id]
        if len(selected)!=1:
            raise ValueError("signed_provider_receipt_ambiguous_or_mismatched")
        return selected[0],phone_id
    receipts.sort(key=lambda r:r["provider_timestamp"],reverse=True)
    if len(receipts)>1 and receipts[0]["provider_timestamp"]==receipts[1]["provider_timestamp"]:
        raise ValueError("signed_receipt_timestamp_ambiguous")
    return receipts[0],phone_id


def prepare_link(rows, prepared, receipt, phone_id):
    target=_registered_row(rows,prepared,receipt)
    packet=prepared["review_packet"]
    if (receipt.get("verified") is not True or receipt.get("channel")!="whatsapp"
            or receipt.get("display_phone")!=BUSINESS_PHONE
            or phone(receipt.get("sender"))!=receipt.get("sender")
            or not isinstance(receipt.get("id"),str) or not re.fullmatch(r"wamid\.[A-Za-z0-9_+/=.-]{1,114}",receipt["id"])
            or type(receipt.get("provider_timestamp")) is not int
            or not 0<=time.time()-receipt["provider_timestamp"]<=30*86400
            or not isinstance(receipt.get("body"),str) or not 1<=len(receipt["body"])<=65536
            or not _match_identity(receipt.get("body",""),packet,unique_title=target["unique_title"])):
        raise ValueError("signed_receipt_project_identity_unverified")
    marker="[ashbel-wa-reply:"+hashlib.sha256(receipt["id"].encode()).hexdigest()+"]"
    old=target["cells"]
    if phone(old[15]):
        proof=hashlib.sha256(receipt["body"].encode()).hexdigest()
        if (phone(old[15])==receipt["sender"] and str(old[11]).count(marker)==1
                and any(line.startswith(marker+" ") and ("sha256:"+proof) in line for line in old[11].splitlines())):
            return {"status":"link_already_verified","lead_id":old[12],"crm_written":False,
                    "sent_outreach":False,"revalidation_required":True,"transport_authorized":False,
                    "next_action":"refresh_phase1_and_review_verified_receipt_before_any_transport"}
        raise ValueError("registered_contact_already_present_requires_review")
    if old[15] or not isinstance(old[11],str) or old[11].lstrip().startswith("=") or marker in old[11]:
        raise ValueError("canonical_contact_cells_unverified")
    classification=classify_verified_reply(receipt["body"])["disposition"]
    # Do not automatically reopen any refusal/stop, even if it preceded
    # this receipt. Require a separate review if stop history is ambiguous.
    history_stop=signed_contact_stop_since(receipt["sender"],phone_id,0)
    from services.integrations.business_source import contact_permission_state
    prior_stop=contact_suppressed(old[11]) or contact_permission_state(old[38],old[1],old[39])=="blocked"
    opt_in=bool(not history_stop and not prior_stop and
                _explicit_project_consent(receipt["body"],packet["project_name"]))
    if classification=="opt_out":
        permission="בוטלה"; stop_kind="no-contact"
    elif history_stop or prior_stop or classification in {"refused","contact_hold"}:
        permission="לא לפנות עד בדיקת בעלים";stop_kind="contact-hold"
    elif opt_in:
        permission="הסכמה מפורשת מתועדת";stop_kind=None
    else:
        permission="נדרש אישור לפנייה";stop_kind=None
    proof_hash=hashlib.sha256(receipt["body"].encode()).hexdigest()
    line=marker+" אסמכתת WhatsApp נכנסת; הבעלים אימת קישור זהות לפרויקט הקיים | sha256:"+proof_hash
    if stop_kind:
        line+=" [ashbel-"+stop_kind+":"+hashlib.sha256(receipt["id"].encode()).hexdigest()+"]"
    updated=list(old)
    updated[11]=(old[11]+"\n"+line if old[11] else line)
    if len(updated[11])>36000:
        raise ValueError("reply_note_limit")
    updated[15]="0"+receipt["sender"][3:]
    updated[38]=permission
    updated[39]=("אסמכתת הודעה חתומה; זהות פרויקט והסכמת WhatsApp מפורשת נבדקו" if opt_in else
                 "אסמכתת הודעה חתומה; זהות פרויקט נבדקה; אין הסכמה מאומתת לשליחה")
    link_details={"opportunity_id":prepared["identity"],"lead_id":prepared["lead_id"],
        "phase1_material_sha256":packet["material_sha256"],"phase1_event_id":packet["event_id"],
        "qa_task_id":packet["qa_task_id"],"canonical_snapshot_sha256":packet["canonical_snapshot_sha256"],
        "canonical_row_sha256":digest(old),"provider_message_id":receipt["id"],"recipient":receipt["sender"],
        "business_phone":BUSINESS_PHONE,"phone_id":phone_id,"provider_timestamp":receipt["provider_timestamp"],
        "body_sha256":proof_hash,"receipt_marker":marker,"permission_after_link":permission,
        "explicit_signed_opt_in":opt_in,"project_name":packet["project_name"],"city":packet["city"],
        "source_url":packet["source_url"],"transport_authorized":False}
    return {"status":"signed_contact_link_preview","link_digest":digest(link_details),
            "link_details":link_details,"receipt_body":receipt["body"],"sent_outreach":False,
            "crm_written":False,"transport_authorized":False,"_target":target,"_updated":updated}


def execute_link(preview, supplied_digest, read_rows, replace_fields, claim):
    if (preview.get("status")!="signed_contact_link_preview"
            or supplied_digest!=preview.get("link_digest")):
        return blocked("exact_contact_link_confirmation_required")
    target,updated=preview["_target"],preview["_updated"]
    details=preview["link_details"]
    def verify_readback(rows):
        matched=reply_target(rows,{"id":details["provider_message_id"],"sender":details["recipient"],
             "channel":"whatsapp","display_phone":BUSINESS_PHONE,"verified":True},details["lead_id"])
        return matched.get("status")=="matched" and matched["cells"]==updated
    success=lambda replay:{"status":"signed_contact_linked_hold","crm_written":not replay,
        "replayed":replay,"lead_id":details["lead_id"],"opportunity_id":details["opportunity_id"],
        "permission_after_link":details["permission_after_link"],"transport_authorized":False,
        "sent_outreach":False,"revalidation_required":True,
        "next_action":"refresh_phase1_snapshot_and_reverify_QA_current_consent_and_transport"}
    try:
        rows=read_rows()
        if verify_readback(rows):
            return success(True)
        def unchanged(rows):
            if (not isinstance(rows,list) or not rows or tuple(rows[0])!=HEADERS
                    or target["row_number"]>len(rows)):
                return False
            for n,raw in enumerate(rows[1:],2):
                if not isinstance(raw,list) or len(raw)>len(HEADERS):
                    return False
                row=raw+[""]*(len(HEADERS)-len(raw))
                if n==target["row_number"]:
                    if row!=target["cells"]:
                        return False
                elif (phone(row[15])==details["recipient"] or details["receipt_marker"] in str(row[11])
                        or row[12]==details["lead_id"]):
                    return False
            return True
        if not unchanged(rows):
            return blocked("canonical_contact_row_changed_before_claim")
        if not claim(details):
            return success(True) if verify_readback(read_rows()) else blocked("contact_link_claim_exists_reconcile_no_retry")
        if not unchanged(read_rows()):
            return blocked("canonical_contact_row_changed_after_claim_no_retry")
        try:
            replace_fields(target["row_number"],target["cells"],updated)
        except Exception:
            pass
        if verify_readback(read_rows()):
            return success(False)
    except Exception:
        pass
    return {**blocked("contact_link_outcome_unverified_no_retry"),"crm_written":None}


def owner_contact_link(data):
    from services.business_events.phase2_handoff import load_verified_candidate
    from services.integrations.business_source import load_business_context
    from services.integrations.governing_spec import load_governing_spec
    from services.business_events.runtime import ingest_event
    from google.oauth2.service_account import Credentials
    from google.auth.transport.requests import AuthorizedSession
    from services.storage.db import engine
    from sqlalchemy import text
    try:
        def load_current():
            context=load_business_context()
            policy=load_governing_spec()
            candidate=load_verified_candidate(data["event_id"],data["opportunity_id"],context,policy)
            return registration_candidate(candidate,context,policy),context
        prepared,context=load_current()
        workbook=os.getenv("ASHBEL_SOURCE_SPREADSHEET_ID","")
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,150}",workbook) or context.get("spreadsheet_id")!=workbook:
            return blocked("canonical_source_or_policy_unverified")
        info=json.loads(os.getenv("ASHBEL_CRM_WRITEBACK_SERVICE_ACCOUNT_JSON",""))
        if info.get("type")!="service_account" or info.get("token_uri")!="https://oauth2.googleapis.com/token":
            return blocked("writer_credentials_untrusted")
        credentials=Credentials.from_service_account_info(info,scopes=["https://www.googleapis.com/auth/spreadsheets"])
        url="https://sheets.googleapis.com/v4/spreadsheets/"+workbook
        values_url=url+"/values/"+quote("'לידים'!A:AR",safe="")
        def operation(session,prepared):
            def read_rows():
                r=session.get(values_url,params={"valueRenderOption":"FORMATTED_VALUE"},timeout=(5,15),allow_redirects=False)
                r.raise_for_status()
                rows=r.json().get("values")
                if not isinstance(rows,list) or len(rows)>10000:
                    raise ValueError("bounded_source_required")
                return rows
            rows=read_rows()
            target=_registered_row(rows,prepared)
            receipt,phone_id=read_link_receipt(prepared,target,data.get("provider_message_id") or None)
            preview=prepare_link(rows,prepared,receipt,phone_id)
            if data["action"]=="link_preview" or preview["status"]!="signed_contact_link_preview":
                return {k:v for k,v in preview.items() if not k.startswith("_")}
            if (data.get("confirm_link") is not True or data.get("link_digest")!=preview["link_digest"]
                    or not registration_enabled()):
                return blocked("exact_contact_link_confirmation_required")
            sheet=session.get(url,params={"fields":"sheets.properties(sheetId,title)"},timeout=(5,15),allow_redirects=False)
            sheet.raise_for_status()
            ids=[x["properties"]["sheetId"] for x in sheet.json().get("sheets",[])
                 if x.get("properties",{}).get("title")=="לידים"]
            if len(ids)!=1 or type(ids[0]) is not int:
                return blocked("lead_sheet_not_unique")
            def replace_fields(number,old,new):
                # Same bounded empty-cell pattern as the canonical note writer,
                # but all four identity/evidence fields in one atomic Sheets batch.
                row_url=url+"/values/"+quote(f"'לידים'!A{number}:AR{number}",safe="")
                def read_one(mode):
                    r=session.get(row_url,params={"valueRenderOption":mode},timeout=(5,15),allow_redirects=False)
                    r.raise_for_status()
                    values=r.json().get("values") or []
                    if len(values)!=1 or len(values[0])>len(HEADERS):
                        return None
                    return values[0]+[""]*(len(HEADERS)-len(values[0]))
                formatted,raw=read_one("FORMATTED_VALUE"),read_one("FORMULA")
                fields=(11,15,38,39)
                if (formatted!=old or raw is None or any(raw[i]!=old[i] for i in (*fields,12,28,41))
                        or not registration_enabled()
                        or (preview["link_details"]["explicit_signed_opt_in"]
                            and signed_contact_stop_since(receipt["sender"],phone_id,0))):
                    return False
                requests=[{"updateCells":{"range":{"sheetId":ids[0],"startRowIndex":number-1,"endRowIndex":number,
                    "startColumnIndex":i,"endColumnIndex":i+1},"rows":[{"values":[{"userEnteredValue":{"stringValue":new[i]}}]}],
                    "fields":"userEnteredValue"}} for i in fields]
                r=session.post(url+":batchUpdate",json={"requests":requests},timeout=(5,15),allow_redirects=False)
                r.raise_for_status()
                return True
            def claim(details):
                result=ingest_event({"source":"canonical_phase2_contact_link","source_event_id":details["opportunity_id"],
                    "source_ref":details["source_url"],"event_type":"message.received",
                    "occurred_at":dt.datetime.now(dt.timezone.utc).isoformat(),
                    "facts":{"lead_id":details["lead_id"],"link_digest":preview["link_digest"],
                    "phase1_event_id":details["phase1_event_id"],"reply_marker":details["receipt_marker"],
                    "body_sha256":details["body_sha256"],"permission_after_link":details["permission_after_link"],
                    "owner_reviewed":True,"no_outreach":True}},intake_claim=True)
                return result.get("status")=="write_claimed" and result.get("duplicate") is False
            return execute_link(preview,data.get("link_digest"),read_rows,replace_fields,claim)
        if data["action"]=="link_preview":
            with AuthorizedSession(credentials) as session:
                return operation(session,prepared)
        if not registration_enabled():
            return blocked("phase2_registration_not_activated")
        if engine.url.get_backend_name()!="postgresql":
            return blocked("durable_production_serialization_unavailable")
        with engine.begin() as connection:
            if not connection.execute(text("SELECT pg_try_advisory_xact_lock(41926357)")).scalar():
                return blocked("crm_intake_busy_retry_readback")
            fresh,fresh_context=load_current()
            if fresh["review_digest"]!=prepared["review_digest"] or fresh_context.get("spreadsheet_id")!=workbook:
                return blocked("contact_link_current_material_changed")
            with AuthorizedSession(credentials) as session:
                return operation(session,fresh)
    except ValueError as exc:
        reason=str(exc)
        return blocked(reason if re.fullmatch(r"[a-z0-9_]{1,100}",reason) else "contact_link_source_or_policy_unverified")
    except Exception:
        return blocked("contact_link_source_or_policy_unverified")
