"""Business acceptance of disabled-by-default first-contact template transport.

All provider traffic is injected and synthetic. The real signed webhook route
and canonical approval/message stores are exercised in isolated SQLite only.
"""
import hashlib
import hmac
import json
import time
import uuid
from unittest.mock import Mock

import pytest
from flask import Flask
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.routes import webhooks, owner_web
from services.integrations import first_contact_transport as transport, whatsapp_client
from services.integrations.verified_lead_intake import (
    HEADERS, BUSINESS_PHONE, approve_first_contact_draft, prepare_first_contact_preview, record_reply,
)
from services.storage import db
from services.storage.models.approval import ApprovalModel
from services.storage.models.message import MessageModel
from services.storage.repositories.approval_repo import ApprovalRepository

PHONE="123456789"
WABA="987654321"
TEMPLATE_ID="678901234"
RECIPIENT="972500000001"
CONSENT_ID="wamid.fixture-consent"
FIRST_ID="wamid.fixture-first"
SECRET="synthetic-test-signature-secret"
FLAGS=("ASHBEL_PHASE1_BUSINESS_ACCEPTED","ASHBEL_PHASE2_OUTREACH_ENABLED",
    "ASHBEL_CANONICAL_WHATSAPP_SEND_ENABLED","ASHBEL_CRM_WRITEBACK_ENABLED")


class Response:
    def __init__(self, data, status=200):
        self.data=data
        self.status_code=status
    def json(self):
        return self.data
    def raise_for_status(self):
        if self.status_code!=200:
            raise RuntimeError("synthetic provider error")


@pytest.fixture
def fixture(monkeypatch):
    engine=create_engine("sqlite://",poolclass=StaticPool,connect_args={"check_same_thread":False})
    for model in (ApprovalModel,MessageModel):
        model.__table__.create(engine)
    monkeypatch.setattr(db,"SessionLocal",sessionmaker(bind=engine,expire_on_commit=False))
    for flag in FLAGS:
        monkeypatch.setenv(flag,"true")
    monkeypatch.setenv("WA_PHONE_NUMBER_ID",PHONE)
    monkeypatch.delenv("WHATSAPP_PHONE_NUMBER_ID",raising=False)
    monkeypatch.setenv("ASHBEL_WHATSAPP_EXPECTED_DISPLAY_PHONE",BUSINESS_PHONE)
    monkeypatch.setenv("META_APP_SECRET",SECRET)
    app=Flask(__name__)
    app.register_blueprint(webhooks.bp,url_prefix="/api")
    app.register_blueprint(owner_web.bp,url_prefix="/api")
    row=[""]*len(HEADERS)
    row[7]="Fixture project"; row[12]="fixture-lead"; row[15]=RECIPIENT
    row[38]="הסכמה מפורשת מתועדת"; row[39]="מאומת"
    rows=[list(HEADERS),row]
    binding={"event_id":"fixture-event","opportunity_id":"fixture-opportunity",
        "material_sha256":"fixture-material","qa_task_id":"fixture-qa"}
    draft="שלום Fixture project, נשמח לקבל מפרט."
    data={"lead_id":row[12],"recipient":RECIPIENT,"draft_body":draft,
        "template_name":"fixture_template","template_language":"he"}
    repo=ApprovalRepository()

    def webhook(*, body=None, provider_id=CONSENT_ID, status=None, recipient=RECIPIENT, signed=True, timestamp=None):
        stamp=str(int(timestamp or time.time()))
        item=({"messages":[{"from":recipient,"id":provider_id,"timestamp":stamp,"type":"text","text":{"body":body}}]}
            if status is None else {"statuses":[{"id":provider_id,"status":status,"timestamp":stamp,"recipient_id":recipient}]})
        payload={"object":"whatsapp_business_account","entry":[{"changes":[{"field":"messages","value":{
            "metadata":{"phone_number_id":PHONE,"display_phone_number":BUSINESS_PHONE},**item}}]}]}
        raw=json.dumps(payload,ensure_ascii=False).encode()
        signature="sha256="+hmac.new(SECRET.encode(),raw,hashlib.sha256).hexdigest() if signed else "sha256="+"0"*64
        return app.test_client().post("/api/webhooks/whatsapp",data=raw,content_type="application/json",
            headers={"X-Hub-Signature-256":signature})

    consent_body="אני מאשר לקבל הודעות בוואטסאפ מאשבל בנוגע לפרויקט Fixture project"
    assert webhook(body=consent_body).status_code==200
    receipt={"id":CONSENT_ID,"sender":RECIPIENT,"channel":"whatsapp","display_phone":BUSINESS_PHONE,
        "verified":True,"body":consent_body}
    def replace(n,old,new,expected):
        assert rows[n-1]==expected and rows[n-1][11]==old
        rows[n-1][11]=new
    assert record_reply(receipt,row[12],"הסכמה מפורשת מתועדת",lambda:rows,replace)["status"]=="verified"
    existing=lambda *_:False
    pre=prepare_first_contact_preview(rows,data,phone_id=PHONE,existing_outbound=existing,phase1_binding=binding)
    approved=approve_first_contact_draft(rows,{**data,"confirm_first_contact_draft":True,
        "approval_digest":pre["approval_digest"]},phone_id=PHONE,existing_outbound=existing,phase1_binding=binding,
        record_approval=repo.record_canonical_first_contact_draft)
    data.update(approval_id=approved["approval_id"],consent_provider_message_id=CONSENT_ID)
    template_body="שלום {{1}}, נשמח לקבל מפרט."
    calls=[]
    def get(url,**kwargs):
        calls.append((url,kwargs))
        if url.endswith("/phone_numbers"):
            return Response({"data":[{"id":PHONE,"display_phone_number":BUSINESS_PHONE}]})
        if url.endswith("/message_templates"):
            return Response({"data":[{"id":TEMPLATE_ID,"name":"fixture_template","language":"he",
                "status":"APPROVED","components":[{"type":"BODY","text":template_body}]}]})
        raise AssertionError("unexpected fixture Meta read")
    def verify(name,language):
        return whatsapp_client.verify_first_contact_template(WABA,PHONE,"fixture-token",TEMPLATE_ID,name,language,get=get)
    def preview(**overrides):
        return transport.prepare_transport(rows,data,phone_id=PHONE,phase1_binding=binding,
            candidate={"project_name":"Fixture project"},existing_outbound=existing,
            verify_template=overrides.get("verify",verify),
            read_consent=overrides.get("consent",transport.read_verified_consent))
    posts=[]
    def post(url,**kwargs):
        with db.get_session() as session:
            claimed=session.get(MessageModel,str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:whatsapp:first-contact:"+RECIPIENT)))
            assert claimed.status=="send_claimed"
            assert session.get(ApprovalModel,transport._transport_id(RECIPIENT,data["approval_id"])).status=="approved"
        posts.append((url,kwargs))
        return Response({"messaging_product":"whatsapp","contacts":[{"wa_id":RECIPIENT}],"messages":[{"id":FIRST_ID}]})
    def execute(preview, *, send=None, recheck=lambda *_:True, **overrides):
        return transport.execute_transport(preview,{"confirm_send":True,"transport_digest":preview.get("transport_digest"),**overrides},
            send_template=send or (lambda recipient,name,language,parameters:
                whatsapp_client.send_verified_first_contact_template(PHONE,"fixture-token",recipient,name,language,parameters,post=post)),
            recheck_current=recheck,record_approval=repo.record_canonical_first_contact_transport)
    yield {"data":data,"rows":rows,"repo":repo,"preview":preview,"execute":execute,"webhook":webhook,
        "posts":posts,"gets":calls,"app":app,"verify":verify,"binding":binding}
    engine.dispose()


def test_exact_template_approval_claim_provider_acceptance_and_signed_delivery(fixture):
    f=fixture
    preview=f["preview"]()
    assert preview["status"]=="first_contact_transport_preview" and not preview["can_send"]
    assert preview["transport_details"]["parameters"]==["Fixture project"]
    result=f["execute"](preview)
    assert result["status"]=="accepted" and not result["delivery_verified"]
    assert len(f["posts"])==1
    _,call=f["posts"][0]
    assert call["json"]=={"messaging_product":"whatsapp","recipient_type":"individual","to":RECIPIENT,
        "type":"template","template":{"name":"fixture_template","language":{"code":"he"},
            "components":[{"type":"body","parameters":[{"type":"text","text":"Fixture project"}]}]}}
    assert call["allow_redirects"] is False
    assert f["execute"](preview)==result and len(f["posts"])==1
    assert f["webhook"](provider_id=FIRST_ID,status="delivered",signed=False).status_code==401
    assert not transport.read_transport_status(f["data"]["approval_id"])["delivery_verified"]
    assert f["webhook"](provider_id=FIRST_ID,status="delivered",recipient="972500000002").status_code==503
    assert not transport.read_transport_status(f["data"]["approval_id"])["delivery_verified"]
    assert f["webhook"](provider_id=FIRST_ID,status="delivered").status_code==200
    status=transport.read_transport_status(f["data"]["approval_id"])
    assert status["delivery_verified"] and status["provider_status"]=="delivered"
    assert status["next_action"]=="review_customer_response"
    assert f["webhook"](provider_id=FIRST_ID,status="sent").status_code==200
    assert transport.read_transport_status(f["data"]["approval_id"])["delivery_verified"]
    assert len(f["posts"])==1


@pytest.mark.parametrize("flag",FLAGS)
def test_activation_is_off_without_each_explicit_gate(fixture,monkeypatch,flag):
    monkeypatch.delenv(flag)
    result=fixture["preview"]()
    assert result["reason"]=="phase2_transport_not_activated"
    assert not fixture["gets"] and not fixture["posts"]


@pytest.mark.parametrize("permission",["","בוטלה","לא מעוניין","לא לפנות","נדרש אישור לפנייה"])
def test_transport_requires_documented_actual_signed_channel_specific_consent(fixture,permission):
    fixture["rows"][1][38]=permission
    assert fixture["preview"]()["status"]=="blocked"
    assert not fixture["posts"]


def test_valid_public_route_or_owner_boolean_does_not_replace_signed_consent(fixture):
    fixture["data"]["consent_provider_message_id"]="wamid.nonexistent"
    assert fixture["preview"]()["reason"]=="signed_current_customer_consent_unverified"
    assert not fixture["posts"]


def test_later_signed_refusal_blocks_even_before_crm_note_sync(fixture):
    assert fixture["webhook"](body="אם אפשר, אל תפנו אליי יותר",provider_id="wamid.fixture-refusal",
        timestamp=time.time()+1).status_code==200
    assert fixture["preview"]()["reason"]=="signed_current_customer_consent_unverified"


def test_changed_template_or_unapproved_status_blocks(fixture):
    template=fixture["verify"]("fixture_template","he")
    assert fixture["preview"](verify=lambda *_:{**template,"status":"PENDING"})["status"]=="blocked"
    assert fixture["preview"](verify=lambda *_:{**template,"body":"Different {{1}} text"})["status"]=="blocked"
    assert not fixture["posts"]


def test_exact_send_confirmation_required_and_uncertain_outcome_never_retries(fixture):
    preview=fixture["preview"]()
    assert fixture["execute"](preview,confirm_send=False)["reason"]=="exact_transport_confirmation_required"
    assert fixture["execute"](preview,transport_digest="changed")["reason"]=="exact_transport_confirmation_required"
    send=Mock(side_effect=TimeoutError)
    result=fixture["execute"](preview,send=send)
    assert result["status"]=="outcome_unverified" and result["sent_outreach"] is None
    assert fixture["execute"](preview,send=send)["status"]=="outcome_unverified"
    send.assert_called_once()


def test_revocation_between_claim_and_transport_never_posts(fixture):
    preview=fixture["preview"]()
    send=Mock()
    result=fixture["execute"](preview,send=send,recheck=lambda *_:False)
    assert result["status"]=="outcome_unverified"
    fixture["execute"](preview,send=send)
    send.assert_not_called()


def test_provider_rejection_and_failure_not_delivery(fixture):
    preview=fixture["preview"]()
    send=Mock(return_value={"status":"rejected","error_code":131000})
    result=fixture["execute"](preview,send=send)
    assert result["status"]=="provider_rejected" and result["sent_outreach"] is False
    assert not result["delivery_verified"]
    fixture["execute"](preview,send=send)
    send.assert_called_once()


def test_signed_failure_after_acceptance_does_not_become_delivery(fixture):
    preview=fixture["preview"]()
    assert fixture["execute"](preview)["status"]=="accepted"
    assert fixture["webhook"](provider_id=FIRST_ID,status="failed").status_code==200
    result=transport.read_transport_status(fixture["data"]["approval_id"])
    assert result["status"]=="provider_failed" and not result["delivery_verified"]
    assert fixture["webhook"](provider_id=FIRST_ID,status="sent").status_code==200
    assert transport.read_transport_status(fixture["data"]["approval_id"])["status"]=="provider_failed"


def test_owner_transport_route_no_auth_no_action_or_transport(fixture,monkeypatch):
    auth=Mock(return_value=False)
    monkeypatch.setattr(owner_web,"_auth",auth)
    route=fixture["app"].test_client()
    data={"event_id":"fixture","opportunity_id":"fixture","approval_id":fixture["data"]["approval_id"],
        "consent_provider_message_id":CONSENT_ID,"action":"preview"}
    assert route.post("/api/owner/opportunity-outreach-transport",json=data).status_code==401
    auth.return_value=True
    assert route.post("/api/owner/opportunity-outreach-transport",json={**data,"action":"send"}).status_code==400
    assert route.post("/api/owner/opportunity-outreach-transport",json={"action":"status","approval_id":data["approval_id"]}).json["data"]["status"]=="draft_only"
    assert not fixture["posts"]


def test_auto_resolve_current_signed_consent_without_manual_provider_id(fixture):
    fixture["data"]["consent_provider_message_id"]=""
    result=fixture["preview"]()
    assert result["status"]=="first_contact_transport_preview"
    assert result["transport_details"]["consent"]["provider_message_id"]==CONSENT_ID


def test_early_signed_delivery_before_http_response_is_bound_only_to_accepted_provider_id(fixture):
    f=fixture
    preview=f["preview"]()
    def send(recipient,name,language,parameters):
        assert f["webhook"](provider_id="wamid.unrelated",status="read").status_code==200
        assert f["webhook"](provider_id=FIRST_ID,status="delivered").status_code==200
        return {"status":"accepted","provider_message_id":FIRST_ID}
    result=f["execute"](preview,send=send)
    assert result["delivery_verified"] and result["provider_status"]=="delivered"
    assert result["provider_message_id"]==FIRST_ID


def test_early_signed_delivery_unknown_http_response_is_not_claimed_as_delivery(fixture):
    f=fixture
    preview=f["preview"]()
    def send(*args):
        assert f["webhook"](provider_id=FIRST_ID,status="delivered").status_code==200
        raise TimeoutError()
    result=f["execute"](preview,send=send)
    assert result["status"]=="outcome_unverified" and not result["delivery_verified"]
    assert transport.read_transport_status(f["data"]["approval_id"])["status"]=="outcome_unverified"


def test_status_reconciliation_writes_only_verified_canonical_notes_and_no_duplicate(fixture):
    f=fixture
    assert f["execute"](f["preview"]())["status"]=="accepted"
    writes=[]
    def writer(row,old,new,expected):
        assert f["rows"][row-1]==expected and f["rows"][row-1][11]==old
        f["rows"][row-1][11]=new
        writes.append(new)
    accepted=transport.record_transport_outcome(f["data"]["approval_id"],lambda:f["rows"],writer)
    assert accepted["crm_note_status"]=="verified" and not accepted["delivery_verified"]
    assert "אין בכך ראיית מסירה" in f["rows"][1][11]
    assert len(writes)==1
    assert transport.record_transport_outcome(f["data"]["approval_id"],lambda:f["rows"],writer)["crm_written"] is False
    assert f["webhook"](provider_id=FIRST_ID,status="delivered").status_code==200
    delivered=transport.record_transport_outcome(f["data"]["approval_id"],lambda:f["rows"],writer)
    assert delivered["delivery_verified"] and delivered["crm_note_status"]=="verified"
    assert len(writes)==2 and "אסמכתת מסירה חתומה" in f["rows"][1][11]
    assert transport.record_transport_outcome(f["data"]["approval_id"],lambda:f["rows"],writer)["crm_written"] is False
    assert len(writes)==2 and len(f["posts"])==1


def test_unknown_outcome_never_written_as_delivery(fixture):
    f=fixture
    f["execute"](f["preview"](),send=Mock(return_value={"status":"unknown"}))
    writer=Mock()
    result=transport.record_transport_outcome(f["data"]["approval_id"],lambda:f["rows"],writer)
    assert result["status"]=="outcome_unverified" and not result["delivery_verified"]
    writer.assert_not_called()


@pytest.mark.parametrize("body,expected",[
    ("אני מסכים שהמחיר גבוה. קיבלתי הודעות וואטסאפ מאשבל על ברושים",False),
    ("הלקוח אמר אני מסכים לקבל הודעות וואטסאפ מאשבל על ברושים",False),
    ("אני מסכים עם ההצעה של המתחרה; אשבל שלחו הודעות וואטסאפ על ברושים",False),
    ("אני מסכים לקבל הודעות וואטסאפ מאשבל על ברושים 2",False),
    ("אני מסכים לקבל הודעות וואטסאפ מאשבל על ברושים. אבל אל תפנו אליי",False),
    ("אני מסכים לקבל הודעות וואטסאפ מאשבל על ברושים",True),
    ("אני מאשרת לקבל הודעות בוואטסאפ מאשבל אלומיניום בנוגע לפרויקט ברושים.",True),
    ("I consent to receive WhatsApp messages from Ashbel regarding project ברושים",True),
    ("I agree with the quote. I received WhatsApp messages from Ashbel about ברושים",False),
    ("He said I consent to receive WhatsApp messages from Ashbel regarding project ברושים",False),
    ("I consent to receive WhatsApp messages from Ashbel regarding project ברושים 2",False),
])
def test_explicit_opt_in_requires_one_complete_company_channel_project_clause(body,expected):
    assert transport._explicit_project_consent(body,"ברושים") is expected


@pytest.mark.parametrize("body",[
    "אני מסכים שהמחיר גבוה. קיבלתי הודעות וואטסאפ מאשבל על Fixture project",
    "הלקוח אמר אני מסכים לקבל הודעות וואטסאפ מאשבל על Fixture project",
    "אני מסכים עם ההצעה של המתחרה; אשבל שלחו הודעות וואטסאפ על Fixture project",
    "אני מסכים לקבל הודעות וואטסאפ מאשבל על Fixture project 2",
])
def test_signed_and_canonically_recorded_but_unrelated_optin_never_authorizes_transport(fixture,body):
    f=fixture
    ref="wamid.fixture-ambiguous-optin"
    assert f["webhook"](body=body,provider_id=ref).status_code==200
    receipt={"id":ref,"sender":RECIPIENT,"channel":"whatsapp","display_phone":BUSINESS_PHONE,
        "verified":True,"body":body}
    def replace(n,old,new,expected):
        assert f["rows"][n-1]==expected
        f["rows"][n-1][11]=new
    assert record_reply(receipt,f["data"]["lead_id"],"הסכמה נטענת",lambda:f["rows"],replace)["status"]=="verified"
    f["data"]["consent_provider_message_id"]=ref
    assert f["preview"]()["reason"]=="signed_current_customer_consent_unverified"
    assert not f["posts"]


def _draft_revision(f, *, body=None, binding=None, supersedes=None):
    """An explicit owner review must replace exactly the version it saw."""
    data=dict(f["data"])
    data.pop("approval_id",None)
    if body is not None:
        data["draft_body"]=body
    binding=binding or f["binding"]
    draft=prepare_first_contact_preview(f["rows"],data,phone_id=PHONE,
        existing_outbound=lambda *_:False,phase1_binding=binding)
    if draft.get("status")!="first_contact_preview_only":
        return draft,data,binding
    result=approve_first_contact_draft(f["rows"],{**data,"confirm_first_contact_draft":True,
        "approval_digest":draft["approval_digest"]},phone_id=PHONE,existing_outbound=lambda *_:False,
        phase1_binding=binding,record_approval=lambda details:f["repo"].record_canonical_first_contact_draft(
            details,supersedes_approval_id=supersedes))
    if result.get("approval_id"):
        data["approval_id"]=result["approval_id"]
    return result,data,binding


def _revision_transport(f,data,binding):
    return transport.prepare_transport(f["rows"],data,phone_id=PHONE,
        phase1_binding=binding,candidate={"project_name":"Fixture project"},
        existing_outbound=lambda *_:False,verify_template=f["verify"])


def test_corrected_unsent_draft_requires_explicit_current_predecessor_and_prevents_stale_send(fixture):
    f=fixture
    old=f["data"]["approval_id"]
    old_packet=f["preview"]()
    body="שלום Fixture project revised, נשמח לקבל מפרט."
    assert _draft_revision(f,body=body)[0]["status"]=="blocked"
    corrected,data,binding=_draft_revision(f,body=body,supersedes=old)
    assert corrected["status"]=="first_contact_draft_approval_recorded"
    assert corrected["approval_id"]!=old
    assert corrected["duplicate_attempt_id"]==transport._attempt_id(RECIPIENT)
    assert f["repo"].current_canonical_first_contact_draft(RECIPIENT)["id"]==corrected["approval_id"]
    assert transport.read_transport_status(old)=={"status":"draft_superseded",
        "current_approval_id":corrected["approval_id"],"sent_outreach":False,"delivery_verified":False}
    assert f["preview"]()["status"]=="blocked"
    assert f["execute"](old_packet)["status"]=="blocked" and not f["posts"]
    # Exact replay of a superseded digest cannot resurrect it, even with the
    # current ID supplied. The newly reviewed version remains idempotent.
    assert _draft_revision(f,supersedes=corrected["approval_id"])[0]["status"]=="blocked"
    assert _draft_revision(f,body=body)[0]["approval_id"]==corrected["approval_id"]
    assert _revision_transport(f,data,binding)["status"]=="first_contact_transport_preview"
    with db.get_session() as session:
        assert session.get(ApprovalModel,old).status=="superseded"
        assert session.get(ApprovalModel,old).details["draft_body"]==f["data"]["draft_body"]
        assert session.query(MessageModel).filter_by(direction="outbound").count()==0


def test_fresh_event_and_qa_reopen_unsent_draft_and_existing_unsent_transport_review(fixture):
    f=fixture
    old=f["data"]["approval_id"]
    old_packet=f["preview"]()
    old_transport=f["repo"].record_canonical_first_contact_transport(old_packet["transport_details"])
    assert transport.read_transport_status(old)["status"]=="transport_approved_without_attempt"
    refreshed={**f["binding"],"event_id":"next-day-event","qa_task_id":"fresh-qa","material_sha256":"fresh-material"}
    fresh,data,binding=_draft_revision(f,binding=refreshed,supersedes=old)
    assert fresh["status"]=="first_contact_draft_approval_recorded"
    assert fresh["approval_id"]!=old
    assert not f["posts"]
    with db.get_session() as session:
        assert session.get(ApprovalModel,old_transport).status=="superseded"
    assert f["execute"](old_packet)["status"]=="blocked"
    latest=_revision_transport(f,data,binding)
    assert latest["status"]=="first_contact_transport_preview"
    post=Mock(return_value={"status":"accepted","provider_message_id":FIRST_ID})
    assert f["execute"](latest,send=post)["status"]=="accepted"
    assert f["execute"](latest,send=post)["status"]=="accepted"
    post.assert_called_once()
    assert _draft_revision(f,binding={**refreshed,"event_id":"newer-event"},
                           supersedes=fresh["approval_id"])[0]["status"]=="blocked"


def test_same_predecessor_cas_does_not_allow_another_stale_owner_tab(fixture):
    f=fixture
    first=f["data"]["approval_id"]
    second,_,_=_draft_revision(f,binding={**f["binding"],"event_id":"review-2"},supersedes=first)
    assert second["status"]=="first_contact_draft_approval_recorded"
    assert _draft_revision(f,binding={**f["binding"],"event_id":"stale-review-tab"},
                           supersedes=first)[0]["status"]=="blocked"
    with db.get_session() as session:
        assert session.query(ApprovalModel).filter_by(status="approved").count()==1


def test_supersession_between_transport_approval_and_claim_blocks_stale_packet(fixture):
    f=fixture
    old=f["data"]["approval_id"]
    old_packet=f["preview"]()
    def record_then_supersede(packet):
        transport_id=f["repo"].record_canonical_first_contact_transport(packet)
        updated,_,_=_draft_revision(f,binding={**f["binding"],"event_id":"racing-review"},supersedes=old)
        assert updated["status"]=="first_contact_draft_approval_recorded"
        return transport_id
    post=Mock()
    result=transport.execute_transport(old_packet,{"confirm_send":True,"transport_digest":old_packet["transport_digest"]},
        send_template=post,recheck_current=lambda *_:True,record_approval=record_then_supersede)
    assert result["status"]=="blocked"
    post.assert_not_called()
    with db.get_session() as session:
        assert session.query(MessageModel).filter_by(direction="outbound").count()==0


@pytest.mark.parametrize("outcome",["uncertain","rejected","delivered"])
def test_any_outbound_claim_freezes_first_contact_versions(fixture,outcome):
    f=fixture
    post=Mock(return_value=({"status":"rejected","error_code":131000} if outcome=="rejected" else
                            {"status":"accepted","provider_message_id":FIRST_ID} if outcome=="delivered" else
                            {"status":"unknown"}))
    f["execute"](f["preview"](),send=post)
    if outcome=="delivered":
        assert f["webhook"](provider_id=FIRST_ID,status="delivered").status_code==200
    assert _draft_revision(f,binding={**f["binding"],"event_id":"fresh"},
        supersedes=f["data"]["approval_id"])[0]["status"]=="blocked"
    post.assert_called_once()


def test_signed_stop_even_before_canonical_crm_sync_freezes_draft_supersession(fixture):
    f=fixture
    stop=f["webhook"](body="אל תפנו אליי יותר",provider_id="wamid.fixture-stop",timestamp=time.time()+1)
    assert stop.status_code==200
    assert _draft_revision(f,binding={**f["binding"],"event_id":"fresh"},
        supersedes=f["data"]["approval_id"])[0]["status"]=="blocked"
    assert not f["posts"]


def test_legacy_unsent_draft_id_can_be_read_and_explicitly_superseded(fixture):
    f=fixture
    new_id=f["data"]["approval_id"]
    legacy_id=transport._draft_id(RECIPIENT)
    with db.get_session() as session:
        row=session.get(ApprovalModel,new_id)
        row.id=legacy_id
    f["data"]["approval_id"]=legacy_id
    assert f["preview"]()["status"]=="first_contact_transport_preview"
    assert transport.read_transport_status(legacy_id)["status"]=="draft_only"
    revised,_,_=_draft_revision(f,binding={**f["binding"],"event_id":"fresh"},supersedes=legacy_id)
    assert revised["status"]=="first_contact_draft_approval_recorded"
    assert transport.read_transport_status(legacy_id)["status"]=="draft_superseded"
    assert not f["posts"]
