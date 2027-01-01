"""Owner-reviewed Phase 1 -> canonical CRM registration, not outbound transport.

Reuse the canonical intake CAS, durable claim, source schema and PostgreSQL lock.
A verified public inquiry route is not a WhatsApp recipient or consent.
"""
import datetime as dt
import hashlib
import json
import os
import re
import uuid
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from services.integrations.verified_lead_intake import HEADERS, blocked, intake, literal


AXES = {"private_homes": "בתים פרטיים", "residential_buildings": "בנייני מגורים",
        "referral_partners": "שותפי הפניה"}
APPROVAL_ACTION = "canonical_phase2_route_draft_review"


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def _public_https(value):
    if not literal(value, 2000):
        return False
    try:
        u = urlsplit(value)
        return u.scheme == "https" and bool(u.hostname) and not u.username and not u.password
    except ValueError:
        return False


def registration_candidate(candidate, context, policy):
    ident, axis = candidate.get("opportunity_id"), candidate.get("revenue_axis")
    route = candidate.get("contact_route") or {}
    if (not isinstance(ident, str) or not re.fullmatch(r"[0-9a-f]{64}", ident)
            or axis not in AXES or not _public_https(candidate.get("source_url"))
            or not _public_https(route.get("source_url")) or route.get("permission_verified") is not True
            or not literal(route.get("public_invitation_evidence"), 1000)
            or not all(literal(candidate.get(k), 160) for k in ("project_name", "city"))
            or not isinstance(candidate.get("draft_body"), str)
            or not 1 <= len(candidate["draft_body"].strip()) <= 3000
            or not context.get("snapshot_sha256") or not policy.get("revision")):
        raise ValueError("source_bound_route_registration_evidence_missing")
    external = candidate.get("external_source_key")
    if external and not literal(external, 200):
        raise ValueError("external_source_key_invalid")
    source_key = external or "ashbel-opportunity:" + ident
    lead_id = "ASH-OP-" + ident[:24]
    marker = "[ashbel-opportunity:" + ident + "]"
    packet = {k: candidate[k] for k in ("event_id", "opportunity_id", "material_sha256", "qa_task_id",
              "project_name", "city", "source_url", "draft_body", "revenue_axis")}
    packet.update(contact_route=route, source_key=source_key, lead_id=lead_id,
                  source_revision=policy["revision"], canonical_snapshot_sha256=context["snapshot_sha256"],
                  transport_authorized=False, channel="verified_public_inquiry_route",
                  contact_permission="unverified_for_transport")
    review_hash = digest(packet)
    row = [""] * len(HEADERS)
    note = (marker + " רישום הזדמנות ממקור מאומת לאחר סקירת בעלים; אין ראיית פנייה, הסכמה או עסקה. "
            + "material:" + candidate["material_sha256"] + " | qa:" + candidate["qa_task_id"]
            + " | review:" + review_hash)
    scope = candidate.get("scope_evidence")
    fields = {1:"חדש",5:candidate["city"],6:scope if literal(scope,1000) else "נדרש בירור מפרט/צורך",
              7:candidate["project_name"],10:"אימות מחדש לאחר רישום; בירור ערוץ מורשה והסכמה לפני פנייה",
              11:note,12:lead_id,28:candidate["source_url"],29:candidate["city"],30:candidate["project_name"],
              31:"שותף" if axis=="referral_partners" else "פרויקט",32:"מחקר מקור מאומת",
              33:dt.datetime.now(ZoneInfo("Asia/Jerusalem")).date().isoformat(),
              34:AXES[axis],35:scope if literal(scope,1000) else "",
              38:"נדרש אישור לפנייה",39:"מקור והזמנה לבירור נבדקו; אין הסכמה לערוץ שליחה",
              41:source_key,42:"רישום בלבד; HOLD לפנייה",43:candidate["event_id"]}
    for idx, val in fields.items():
        row[idx] = val
    return {"row":row, "identity":ident, "source_key":source_key, "lead_id":lead_id,
            "opportunity_marker":marker, "review_packet":packet, "review_digest":review_hash}


def _approval_id(review_hash):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "ashbel:phase2-route-draft:" + review_hash))


def _approval_matches(row, prepared):
    return bool(row and row.action==APPROVAL_ACTION and row.status=="approved"
                and row.requested_by=="canonical_phase2_route_review" and row.resolved_by=="owner"
                and row.resolved_at and row.details==prepared["review_packet"])


def record_route_review(prepared):
    """Exact owner-reviewed draft in the existing approval ledger; no send event."""
    from sqlalchemy.exc import IntegrityError
    from services.storage.db import get_session
    from services.storage.models.approval import ApprovalModel
    approval_id=_approval_id(prepared["review_digest"])
    try:
        with get_session() as session:
            row=session.get(ApprovalModel,approval_id)
            if row is None:
                session.add(ApprovalModel(id=approval_id,action=APPROVAL_ACTION,details=prepared["review_packet"],
                    risk_level=1,requested_by="canonical_phase2_route_review",status="approved",resolved_by="owner",
                    resolved_at=dt.datetime.now(dt.timezone.utc).isoformat(),
                    note="Exact route-only draft review; no external action or CRM write authorized."))
                session.flush()
            elif not _approval_matches(row,prepared):
                raise ValueError("route_review_conflict")
    except IntegrityError:
        pass
    with get_session() as session:
        if not _approval_matches(session.get(ApprovalModel,approval_id),prepared):
            raise ValueError("route_review_readback_unverified")
    return approval_id


def read_route_review(prepared, approval_id):
    from services.storage.db import get_session
    from services.storage.models.approval import ApprovalModel
    if approval_id!=_approval_id(prepared["review_digest"]):
        return False
    with get_session() as session:
        return _approval_matches(session.get(ApprovalModel,approval_id),prepared)


def verified_registration_claim(*, opportunity_id, lead_id, source_key, project_name, city, source_url, source_history, revenue_axis=None):
    """Exact owner review + durable claim + canonical provenance; no marker-only bypass."""
    from services.business_events.runtime import get_source_event
    from services.storage.db import get_session
    from services.storage.models.approval import ApprovalModel
    from services.integrations.verified_lead_intake import norm
    try:
        if not isinstance(opportunity_id,str) or not re.fullmatch(r"[0-9a-f]{64}",opportunity_id):
            return False
        if lead_id!="ASH-OP-"+opportunity_id[:24]:
            return False
        event=get_source_event("canonical_phase2_registration",opportunity_id)
        facts=(event or {}).get("facts") or {}
        if (not event or event.get("status")!="write_claimed" or event.get("source_ref")!=source_url
                or event.get("event_type")!="opportunity.discovered" or event.get("source_event_id")!=opportunity_id
                or facts.get("opportunity_id")!=opportunity_id or facts.get("lead_id")!=lead_id
                or facts.get("no_outreach") is not True or not re.fullmatch(r"[0-9a-f]{64}",str(facts.get("review_digest") or ""))
                or facts.get("approval_id")!=_approval_id(facts["review_digest"])):
            return False
        with get_session() as session:
            approval=session.get(ApprovalModel,facts["approval_id"])
            details=dict(approval.details or {}) if approval else {}
            if (not approval or approval.action!=APPROVAL_ACTION or approval.status!="approved"
                    or approval.requested_by!="canonical_phase2_route_review" or approval.resolved_by!="owner"
                    or not approval.resolved_at or digest(details)!=facts["review_digest"]):
                return False
        if (details.get("opportunity_id")!=opportunity_id or details.get("lead_id")!=lead_id
                or details.get("source_key")!=source_key or details.get("source_url")!=source_url
                or norm(details.get("project_name"))!=norm(project_name) or norm(details.get("city"))!=norm(city)
                or details.get("event_id")!=facts.get("phase1_event_id")
                or details.get("material_sha256")!=facts.get("material_sha256")
                or details.get("qa_task_id")!=facts.get("qa_task_id")
                or details.get("transport_authorized") is not False
                or (revenue_axis is not None and details.get("revenue_axis")!=revenue_axis)):
            return False
        marker="[ashbel-opportunity:"+opportunity_id+"]"
        lines=[line for line in str(source_history or "").splitlines() if line.startswith(marker+" ")]
        return bool(str(source_history or "").count(marker)==1 and len(lines)==1
            and "material:"+str(facts["material_sha256"]) in lines[0]
            and "qa:"+str(facts["qa_task_id"]) in lines[0]
            and "review:"+facts["review_digest"] in lines[0])
    except Exception:
        # Missing/old/inconsistent receipt is never permission to reclassify a
        # duplicate as a current registered opportunity.
        return False


def registered_continuation_identity(row, *, records, project_name, city, source_url, revenue_axis, external_source_key=None):
    """Verify a unique exact canonical registration, including external IDs.

    Merely sharing a name, URL, marker or a public listing ID cannot bypass
    duplicate detection. Caller still must revalidate live source and QA.
    """
    from services.business_events.owner_decisions import opportunity_identity
    from services.integrations.business_source import contact_permission_state
    from services.integrations.verified_lead_intake import contact_suppressed, norm
    try:
        source_key=row.get("external_source_key")
        if not isinstance(source_key,str) or not source_key:
            return None
        external=None if source_key.startswith("ashbel-opportunity:") else source_key
        if external_source_key is not None and external!=external_source_key:
            return None
        ident=opportunity_identity({"project_name":project_name,"city":city,
            "revenue_axis":revenue_axis,"external_source_key":external})
        if not external and source_key!="ashbel-opportunity:"+ident:
            return None
        marker="[ashbel-opportunity:"+ident+"]"
        if (row.get("id")!="ASH-OP-"+ident[:24] or row.get("source_url")!=source_url
                or norm(row.get("name"))!=norm(project_name) or norm(row.get("city"))!=norm(city)
                or sum(r.get("id")==row["id"] for r in records)!=1
                or sum(r.get("external_source_key")==source_key for r in records)!=1
                or sum(str(r.get("source_history") or "").count(marker) for r in records)!=1
                or row.get("status") in {"סגור","נסגר","לא רלוונטי","סגר אצל אחר"}
                or contact_suppressed(row.get("source_history"))
                or contact_permission_state(row.get("contact_permission"),row.get("status"))=="blocked"
                or not verified_registration_claim(opportunity_id=ident,lead_id=row["id"],source_key=source_key,
                    project_name=project_name,city=city,source_url=source_url,source_history=row.get("source_history"),
                    revenue_axis=revenue_axis)):
            return None
        return {"opportunity_id":ident,"registered_crm_lead_id":row["id"],"new_discovery":False,
                **({"external_source_key":external} if external else {})}
    except (TypeError,KeyError,ValueError):
        return None


def registration_enabled():
    return all(os.getenv(flag,"").lower()=="true" for flag in (
        "ASHBEL_PHASE1_BUSINESS_ACCEPTED","ASHBEL_PHASE2_OUTREACH_ENABLED","ASHBEL_CRM_WRITEBACK_ENABLED"))


def review_preview(prepared):
    return {"status":"route_draft_preview_only","approval_required":True,"can_send":False,
            "sent_outreach":False,"crm_written":False,"registration_enabled":registration_enabled(),
            "review_digest":prepared["review_digest"],"review_details":prepared["review_packet"],
            "next_action":"approve_route_draft_then_register_if_activated; verify channel-specific consent before transport"}


def register_verified_candidate(prepared, read_rows, append_row, claim):
    # The existing intake helper detects same name/city, stable ID or external
    # source key and never retries an uncertain append. Verify our provenance
    # on replay too; do not merge/overwrite an unrelated inbound CRM row.
    result=intake(prepared,read_rows,append_row,claim)
    if result.get("status")!="verified":
        return {**result,"next_action":"review_canonical_identity_or_reconcile_without_retry"}
    try:
        rows=read_rows()
        actual=rows[result["row"]-1]
        if (len(actual)<=41 or actual[12]!=prepared["lead_id"] or actual[41]!=prepared["source_key"]
                or actual[28]!=prepared["review_packet"]["source_url"]
                or actual[11].count(prepared["opportunity_marker"])!=1):
            raise ValueError("canonical_registration_provenance_unverified")
    except Exception:
        return {**blocked("canonical_registration_provenance_unverified"),"crm_written":None,
                "next_action":"reconcile_without_retry"}
    return {**result,"status":"registered_hold","opportunity_id":prepared["identity"],
            "phase2_disposition":"HOLD","transport_authorized":False,"send_ready":False,
            "revalidation_required":True,"next_action":"refresh_phase1_snapshot_and_revalidate_exact_route_then_verify_contact_consent"}


def _canonical_register(data, initial, context, policy, load_current):
    """Actual existing spreadsheet writer, independently verified before one append."""
    if not registration_enabled():
        return {**blocked("phase2_registration_not_activated"),"next_action":"await_stage1_acceptance_and_owner_activation"}
    from google.oauth2.service_account import Credentials
    from google.auth.transport.requests import AuthorizedSession
    from urllib.parse import quote
    from sqlalchemy import text
    from services.storage.db import engine
    from services.business_events.runtime import ingest_event
    if engine.url.get_backend_name()!="postgresql":
        return blocked("durable_production_serialization_unavailable")
    workbook=os.getenv("ASHBEL_SOURCE_SPREADSHEET_ID","")
    if (not re.fullmatch(r"[A-Za-z0-9_-]{20,150}",workbook)
            or context.get("spreadsheet_id")!=workbook):
        return blocked("canonical_source_or_policy_unverified")
    info=json.loads(os.getenv("ASHBEL_CRM_WRITEBACK_SERVICE_ACCOUNT_JSON",""))
    if info.get("type")!="service_account" or info.get("token_uri")!="https://oauth2.googleapis.com/token":
        return blocked("writer_credentials_untrusted")
    credentials=Credentials.from_service_account_info(info,scopes=["https://www.googleapis.com/auth/spreadsheets"])
    values_url="https://sheets.googleapis.com/v4/spreadsheets/"+workbook+"/values/"+quote("'לידים'!A:AR",safe="")
    with engine.begin() as connection:
        if not connection.execute(text("SELECT pg_try_advisory_xact_lock(41926357)")).scalar():
            return blocked("crm_intake_busy_retry_readback")
        # Recheck live policy, approved material, snapshot and exact owner review
        # inside the shared writer lock. Registration itself changes the snapshot.
        fresh, fresh_context, fresh_policy=load_current()
        prepared=registration_candidate(fresh,fresh_context,fresh_policy)
        if (prepared["review_digest"]!=initial["review_digest"]
                or fresh_context.get("spreadsheet_id")!=workbook
                or not read_route_review(prepared,data.get("approval_id"))
                or not registration_enabled()):
            return blocked("registration_review_or_current_material_changed")
        with AuthorizedSession(credentials) as session:
            def read_rows():
                response=session.get(values_url,params={"valueRenderOption":"FORMATTED_VALUE"},
                                     timeout=(5,15),allow_redirects=False)
                response.raise_for_status()
                rows=response.json().get("values")
                if not isinstance(rows,list) or len(rows)>10000:
                    raise ValueError("bounded_source_required")
                return rows
            def append_row(row):
                response=session.post(values_url+":append",params={"valueInputOption":"RAW","insertDataOption":"INSERT_ROWS"},
                                      json={"values":[row]},timeout=(5,15),allow_redirects=False)
                response.raise_for_status()
            def claim(item):
                stamp=dt.datetime.now(dt.timezone.utc).isoformat()
                event=ingest_event({"source":"canonical_phase2_registration","source_event_id":item["identity"],
                    "source_ref":item["review_packet"]["source_url"],"event_type":"opportunity.discovered",
                    "occurred_at":stamp,"facts":{"lead_id":item["lead_id"],"opportunity_id":item["identity"],
                    "phase1_event_id":item["review_packet"]["event_id"],"material_sha256":item["review_packet"]["material_sha256"],
                    "qa_task_id":item["review_packet"]["qa_task_id"],"review_digest":item["review_digest"],
                    "approval_id":data["approval_id"],"no_outreach":True}},intake_claim=True)
                return event.get("status")=="write_claimed" and event.get("duplicate") is False
            return register_verified_candidate(prepared,read_rows,append_row,claim)


def owner_route_registration(data):
    """No Meta/network transport in any path. Read-only preview uses current source/QA."""
    from services.business_events.phase2_handoff import load_verified_candidate
    from services.integrations.business_source import load_business_context
    from services.integrations.governing_spec import load_governing_spec
    try:
        def load_current():
            context=load_business_context()
            policy=load_governing_spec()
            candidate=load_verified_candidate(data["event_id"],data["opportunity_id"],context,policy)
            return candidate,context,policy
        candidate,context,policy=load_current()
        prepared=registration_candidate(candidate,context,policy)
        if data["action"]=="preview":
            return review_preview(prepared)
        if data.get("review_digest")!=prepared["review_digest"]:
            return blocked("exact_route_draft_review_digest_required")
        if data["action"]=="approve_draft":
            approval_id=record_route_review(prepared)
            return {**review_preview(prepared),"status":"route_draft_approved_only",
                    "approval_id":approval_id,"approval_required":False}
        if (data["action"]!="register" or data.get("confirm_registration") is not True
                or not read_route_review(prepared,data.get("approval_id"))):
            return blocked("exact_owner_registration_approval_required")
        return _canonical_register(data,prepared,context,policy,load_current)
    except ValueError as exc:
        # Known gate codes, never provider credentials/details.
        reason=str(exc)
        return blocked(reason if re.fullmatch(r"[a-z0-9_]{1,100}",reason) else "registration_source_or_policy_unverified")
    except Exception:
        return blocked("registration_source_or_policy_unverified")
