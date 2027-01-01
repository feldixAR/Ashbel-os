"""Isolated business cases for the existing owner/CRM approval workflow."""
import datetime as dt
from unittest.mock import Mock
import pytest

from services.business_events.owner_decisions import opportunity_identity, phase1_material_digest
from services.business_events.phase2_handoff import verified_candidate, bind_canonical_target
from services.integrations.verified_lead_intake import (
    HEADERS, BUSINESS_PHONE, prepare_first_contact_preview, approve_first_contact_draft,
    record_reply, contact_suppressed, classify_verified_reply, prepare_reply_approval,
)
from services.integrations.business_source import canonical_contact_permission


def evidence():
    row = {"project_name": "Fixture project", "city": "Fixture city",
        "revenue_axis": "private_homes", "source_url": "https://example.invalid/project",
        "source_checked_at": "2027-01-01T07:30:00+02:00",
        "phase1_decision": "READY_FOR_APPROVAL", "ready_for_approval": True,
        "phase1_qa_outcome": "approved", "phase1_missing_gates": [],
        "contact_route": {"permission_verified": True, "public_invitation_evidence": "request proposals"},
        "approval_draft": "Fixture-only tailored draft", "commercial_evidence": {"scenario": "fixture"},
        "phase1_qa_task_id": "qa-task", "phase1_qa_source_event_id": "event", "phase1_qa_packet_sha256": "packet"}
    ident = opportunity_identity(row)
    row["opportunity_id"] = ident
    digest = phase1_material_digest(row, "1.19")
    row["phase1_qa_material_sha256"] = digest
    task = {"id":"qa-task","type":"business_event_ai_qa","status":"done",
        "input_data":{"event_id":"event","phase1_packet_sha256":"packet","phase1_material_digests":{ident:digest}},
        "output_data":{"phase1_packet_sha256":"packet","status":"provider_checked","provider":"openai",
            "provider_response_id":"fixture-only","phase1_candidate_verdicts":{ident:{"material_sha256":digest,"passed":True}}}}
    event = {"id":"event","status":"analyzed","output":{"source_fingerprint":"sheet",
        "independent_auditor":{"passed":True},"public_opportunity_research":{
            "status":"screened_read_only","projection_audit":{"passed":True},
            "canonical_snapshot_sha256":"sheet","source_revision":"1.19","candidates":[row]}}}
    context = {"health":"read_ok","source_freshness":"verified_same_version","snapshot_sha256":"sheet"}
    policy = {"health":"read_ok","revision":"1.19"}
    return event, ident, context, policy, task


def validate(args, decision=None):
    return verified_candidate(*args, decision, today="2027-01-01")


def matching_rows(candidate):
    row = [""] * len(HEADERS)
    row[7],row[12],row[15] = candidate["project_name"], "fixture-lead", "0500000001"
    row[28],row[5] = candidate["source_url"],candidate["city"]
    return [list(HEADERS), row]


def test_exact_source_bound_approval_only():
    candidate = validate(evidence())
    rows = matching_rows(candidate)
    target = bind_canonical_target(rows, candidate)
    data = {**target, "template_name":"fixture_template","template_language":"he"}
    binding = {k: candidate[k] for k in ("event_id","opportunity_id","material_sha256","qa_task_id")}
    preview = prepare_first_contact_preview(rows, data, phone_id="123456789",
        existing_outbound=lambda *_:False, phase1_binding=binding)
    assert not preview["sent_outreach"] and not preview["can_send"]
    record = Mock(return_value="11111111-2222-3333-4444-555555555555")
    confirm = {**data, "confirm_first_contact_draft":True, "approval_digest":preview["approval_digest"]}
    for bad in ({**binding,"event_id":"changed"}, {**binding,"material_sha256":"changed"}):
        assert approve_first_contact_draft(rows,confirm,phone_id="123456789",existing_outbound=lambda *_:False,
            record_approval=record, phase1_binding=bad)["status"]=="blocked"
    record.assert_not_called()
    result = approve_first_contact_draft(rows, confirm, phone_id="123456789",
        existing_outbound=lambda *_:False, record_approval=record, phase1_binding=binding)
    assert result["status"]=="first_contact_draft_approval_recorded"
    assert not result["transport_authorized"] and not result["sent_outreach"]
    assert record.call_args.args[0]["phase1_binding"]==binding


@pytest.mark.parametrize("failure", ["rejected","stale","modified","qa_absent","ambiguous","spec_changed","wrong_snapshot","hold"])
def test_no_handoff_on_stale_or_invalid_evidence(failure):
    args = list(evidence())
    research = args[0]["output"]["public_opportunity_research"]
    row = research["candidates"][0]
    decision=None
    if failure=="rejected": decision="REJECT"
    elif failure=="stale": row["source_checked_at"]="2026-12-31T07:30:00+02:00"
    elif failure=="modified": row["approval_draft"]="changed"
    elif failure=="qa_absent": args[4]=None
    elif failure=="ambiguous": research["candidates"].append(dict(row))
    elif failure=="spec_changed": args[3]["revision"]="1.20"
    elif failure=="wrong_snapshot": args[2]["snapshot_sha256"]="other"
    elif failure=="hold": row["phase1_decision"]="HOLD"
    with pytest.raises(ValueError):
        validate(args,decision)


@pytest.mark.parametrize("failure", ["wrong_project","wrong_city","wrong_url","ambiguous","missing_phone"])
def test_no_target_inference_from_public_source(failure):
    candidate=validate(evidence())
    rows=matching_rows(candidate)
    row=rows[1]
    if failure=="wrong_project": row[7]="other"
    elif failure=="wrong_city": row[5]="other"
    elif failure=="wrong_url": row[28]="other"
    elif failure=="ambiguous": rows.append(list(row))
    elif failure=="missing_phone": row[15]=""
    with pytest.raises(ValueError):
        bind_canonical_target(rows,candidate)


@pytest.mark.parametrize("body, disposition", [
    ("לא מעוניין. אל תפנו אליי יותר.","opt_out"),
    ("לא מעוניין כרגע","refused"),
    ("אם הוא אמר שאל תפנו אליי","contact_hold"),
    ("בואו נקבע פגישה","meeting_proposed"),
    ("שלחו לי את המפרט","spec_requested"),
    ("מצורף מפרט","spec_reported"),
    ("אשמח לקבל פרטים","needs_details"),
    ("אני מעוניין","interested"),
    ("לא ברור","unknown"),
    ("בבקשה תפסיקו לפנות אליי","opt_out"),
    ("תורידו אותי מהרשימה","opt_out"),
    ("אם אפשר, אל תפנו אליי יותר","opt_out"),
    ("Please don't contact me again","opt_out"),
    ("לא רוצה שיפנו אליי יותר","opt_out"),
    ("לא מעוניינת, בבקשה אל תשלחו לי הודעות נוספות","opt_out"),
    ("אפשר לקבוע פגישה ביום שני","meeting_proposed"),
    ("תשלחו לי את כתב הכמויות","spec_requested"),
    ("תודה, יום טוב","unknown"),
])
def test_signed_inbound_disposition(body, disposition):
    assert classify_verified_reply(body)["disposition"]==disposition


def test_optout_durable_canonical_note_stops_current_and_future_drafts():
    candidate=validate(evidence())
    rows=matching_rows(candidate)
    row=rows[1]
    row[38]="הסכמה מתועדת"
    receipt={"id":"fixture-signed","sender":"972500000001","channel":"whatsapp",
        "display_phone":BUSINESS_PHONE,"verified":True,"body":"לא מעוניין. אל תפנו אליי יותר."}
    def replace(number, old, updated, expected):
        assert rows[number-1]==expected
        rows[number-1][11]=updated
    result=record_reply(receipt,row[12],"התקבלה תשובה",lambda:rows,replace)
    assert result["contact_suppressed"] and result["crm_written"]
    assert contact_suppressed(row[11])
    assert canonical_contact_permission({"סיכום ומעקב":row[11],"הרשאת פנייה":row[38]})=="בוטלה"
    assert record_reply(receipt,row[12],"התקבלה תשובה",lambda:rows,replace)["replayed"]
    assert prepare_reply_approval(receipt,row[12],"draft",rows,{})["reason"]=="contact_permission_revoked"
    assert prepare_first_contact_preview(rows,{**bind_canonical_target(rows,candidate),"template_name":"fixture","template_language":"he"},
        phone_id="123456789",existing_outbound=lambda *_:False)["status"]=="blocked"


def test_authenticated_owner_draft_route(monkeypatch):
    from flask import Flask
    from api.routes import owner_web
    from services.integrations import verified_lead_intake
    app = Flask(__name__)
    app.register_blueprint(owner_web.bp,url_prefix="/api")
    auth = Mock(return_value=False)
    intake = Mock(return_value={"status":"first_contact_preview_only","sent_outreach":False})
    monkeypatch.setattr(owner_web,"_auth",auth)
    monkeypatch.setattr(verified_lead_intake,"canonical_whatsapp_intake",intake)
    client = app.test_client()
    data = {"event_id":"fixture-event","opportunity_id":"fixture-id","action":"preview"}
    assert client.post("/api/owner/opportunity-outreach-draft",json=data).status_code==401
    auth.return_value=True
    assert client.post("/api/owner/opportunity-outreach-draft",json={**data,"action":"send"}).status_code==400
    assert client.post("/api/owner/opportunity-outreach-draft",json={**data,"recipient":"0500000001"}).status_code==400
    assert client.post("/api/owner/opportunity-outreach-draft",json={**data,"action":"approve"}).status_code==400
    intake.assert_not_called()
    assert client.post("/api/owner/opportunity-outreach-draft",json=data).status_code==200
    assert intake.call_args.kwargs=={"first_contact":True,"first_contact_approval":False,"phase1_handoff":True}
    assert client.post("/api/owner/opportunity-outreach-draft",json={**data,"action":"approve","approval_digest":"fixture"}).status_code==200
    assert intake.call_args.kwargs["first_contact_approval"] is True
    old="11111111-2222-3333-4444-555555555555"
    assert client.post("/api/owner/opportunity-outreach-draft",json={**data,"action":"approve","approval_digest":"fixture",
        "supersedes_approval_id":old}).status_code==200
    assert intake.call_args.args[0]["supersedes_approval_id"]==old
    assert client.post("/api/owner/opportunity-outreach-draft",json={**data,"action":"approve","approval_digest":"fixture",
        "supersedes_approval_id":"invalid"}).status_code==400
    assert client.post("/api/owner/opportunity-outreach-draft",json={**data,"supersedes_approval_id":old}).status_code==400


def test_typed_disposition_requires_matching_canonical_note():
    from services.business_events.departments import verified_reply_lead
    candidate=validate(evidence())
    rows=matching_rows(candidate)
    row=rows[1]
    receipt={"id":"fixture-signed","sender":"972500000001","channel":"whatsapp",
        "display_phone":BUSINESS_PHONE,"verified":True,"body":"בואו נקבע פגישה"}
    def replace(number, old, updated, expected):
        assert rows[number-1]==expected
        rows[number-1][11]=updated
    result=record_reply(receipt,row[12],"התקבלה תשובה",lambda:rows,replace)
    event={"source":"canonical_whatsapp_reply","event_type":"message.received","source_event_id":result["marker"],
        "facts":{"lead_id":row[12],"reply_marker":result["marker"],"reply_disposition":"meeting_proposed",
            "reply_next_action":"review_meeting_request"}}
    context={"prospect_records":[{"id":row[12],"reply_receipts":[result["marker"]],
        "source_history":row[11],"range":"fixture"}]}
    linked=verified_reply_lead(event,context)
    assert linked["reply_next_action"]=="review_meeting_request"
    event["facts"]["reply_disposition"]="spec_received"
    assert verified_reply_lead(event,context) is None


@pytest.mark.parametrize("permission",["בוטלה","לא מעוניין","לא לפנות","do not contact","revoked"])
def test_explicit_crm_refusal_blocks_first_contact_draft(permission):
    candidate=validate(evidence())
    rows=matching_rows(candidate)
    rows[1][38]=permission
    result=prepare_first_contact_preview(rows,{**bind_canonical_target(rows,candidate),"template_name":"fixture","template_language":"he"},
        phone_id="123456789",existing_outbound=lambda *_:False)
    assert result["reason"]=="contact_permission_revoked"


def test_plain_refusal_or_ambiguous_stop_holds_contact_without_claiming_optout():
    candidate=validate(evidence())
    for body in ("לא מעוניין כרגע","הוא אמר לדוגמה אל תפנו אליי"):
        rows=matching_rows(candidate)
        row=rows[1]
        row[38]="הסכמה מתועדת"
        receipt={"id":"fixture-signed","sender":"972500000001","channel":"whatsapp",
            "display_phone":BUSINESS_PHONE,"verified":True,"body":body}
        def replace(number,old,updated,expected):
            assert rows[number-1]==expected
            rows[number-1][11]=updated
        result=record_reply(receipt,row[12],"התקבלה תשובה",lambda:rows,replace)
        assert result["contact_suppressed"]
        assert canonical_contact_permission({"סיכום ומעקב":row[11],"הרשאת פנייה":row[38]})=="לא לפנות עד בדיקת בעלים"
        assert "[ashbel-contact-hold:" in row[11] and "[ashbel-no-contact:" not in row[11]
