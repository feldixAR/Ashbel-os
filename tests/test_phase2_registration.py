"""Business cases for all three new public-source opportunities (no provider I/O)."""
import datetime as dt
import json
from unittest.mock import MagicMock, Mock

import pytest
from flask import Flask
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.routes import owner_web, webhooks
from services.business_events import phase2_handoff as handoff, phase2_registration as registration
from services.business_events.owner_decisions import opportunity_identity, phase1_material_digest
from services.integrations import business_source, governing_spec
from services.integrations.verified_lead_intake import HEADERS
from services.storage import db as storage
from services.storage.models.approval import ApprovalModel
from services.storage.models.business_event import BusinessEventModel
from services.storage.models.message import MessageModel
from tests.test_phase2_handoff import evidence


@pytest.fixture
def route(monkeypatch):
    engine=create_engine("sqlite://",poolclass=StaticPool,connect_args={"check_same_thread":False})
    for model in (ApprovalModel,BusinessEventModel,MessageModel):
        model.__table__.create(engine)
    monkeypatch.setattr(storage,"SessionLocal",sessionmaker(bind=engine,expire_on_commit=False))
    app=Flask(__name__)
    app.register_blueprint(owner_web.bp,url_prefix="/api")
    app.register_blueprint(webhooks.bp,url_prefix="/api")
    auth=Mock(return_value=True)
    monkeypatch.setattr(owner_web,"_auth",auth)
    fake_engine=MagicMock()
    fake_engine.url.get_backend_name.return_value="postgresql"
    fake_engine.begin.return_value.__enter__.return_value.execute.return_value.scalar.return_value=True
    monkeypatch.setattr(storage,"engine",fake_engine)
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_ENABLED","true")
    monkeypatch.setenv("ASHBEL_SOURCE_SPREADSHEET_ID","fixture-sheet-key-0123456789")
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SERVICE_ACCOUNT_JSON",
                       '{"type":"service_account","token_uri":"https://oauth2.googleapis.com/token"}')
    monkeypatch.setattr("google.oauth2.service_account.Credentials.from_service_account_info",Mock(return_value=object()))
    rows=[list(HEADERS)]
    session=MagicMock()
    session.__enter__.return_value=session
    def get(url,**kwargs):
        import re
        from urllib.parse import unquote
        r=MagicMock()
        if kwargs.get("params",{}).get("fields"):
            r.json.return_value={"sheets":[{"properties":{"sheetId":42,"title":"לידים"}}]}
        else:
            decoded=unquote(url)
            match=re.search(r"!A(\d+):AR\1$",decoded)
            r.json.return_value={"values":[list(rows[int(match.group(1))-1])] if match else [list(r) for r in rows]}
        return r
    session.get.side_effect=get
    def append(url,**kwargs):
        if url.endswith(":append"):
            assert kwargs["params"]["valueInputOption"]=="RAW"
            rows.extend(kwargs["json"]["values"])
        elif url.endswith(":batchUpdate"):
            for req in kwargs["json"]["requests"]:
                update=req["updateCells"]; index=update["range"]["startRowIndex"];col=update["range"]["startColumnIndex"]
                rows[index][col]=update["rows"][0]["values"][0]["userEnteredValue"]["stringValue"]
        else:
            raise AssertionError("unexpected synthetic write")
        return MagicMock()
    session.post.side_effect=append
    monkeypatch.setattr("google.auth.transport.requests.AuthorizedSession",Mock(return_value=session))
    out={"client":app.test_client(),"rows":rows,"session":session,"auth":auth,
         "fake_engine":fake_engine,"monkeypatch":monkeypatch}
    yield out
    engine.dispose()


def candidate_for(axis):
    event,ident,ctx,policy,task=evidence()
    row=event["output"]["public_opportunity_research"]["candidates"][0]
    row.update(revenue_axis=axis,project_name="New "+axis,source_url="https://example.invalid/"+axis,
        scope_evidence="Fixture scope",contact_route={"status":"independently_verified_business_route",
            "source_url":"https://example.invalid/"+axis+"/inquiries",
            "permission_verified":True,"public_invitation_evidence":"request proposals",
            "decision_maker":"Fixture procurement"})
    ident=opportunity_identity(row); row["opportunity_id"]=ident
    md=phase1_material_digest(row,"1.19");row["phase1_qa_material_sha256"]=md
    task["input_data"]["phase1_material_digests"]={ident:md}
    task["output_data"]["phase1_candidate_verdicts"]={ident:{"material_sha256":md,"passed":True}}
    ctx["spreadsheet_id"]="fixture-sheet-key-0123456789"
    return event,ident,ctx,policy,task


def setup_candidate(route,axis, snapshot=None, event_id=None):
    event,ident,context,policy,task=candidate_for(axis)
    if snapshot:
        context["snapshot_sha256"]=snapshot
        event["output"]["source_fingerprint"]=snapshot
        event["output"]["public_opportunity_research"]["canonical_snapshot_sha256"]=snapshot
    if event_id:
        event["id"]=event_id
    monkeypatch=route["monkeypatch"]
    monkeypatch.setattr(business_source,"load_business_context",lambda:context)
    monkeypatch.setattr(governing_spec,"load_governing_spec",lambda:policy)
    def load(event_id,opportunity_id,ctx,pol):
        assert event_id==event["id"] and opportunity_id==ident
        return handoff.verified_candidate(event,ident,ctx,pol,task,None,today="2027-01-01")
    monkeypatch.setattr(handoff,"load_verified_candidate",load)
    return context,{"event_id":event["id"],"opportunity_id":ident}


def call(route, data, action, **extra):
    response=route["client"].post("/api/owner/opportunity-registration",
                                 json={**data,"action":action,**extra})
    assert response.status_code==200
    return response.json["data"]


@pytest.mark.parametrize("axis",registration.AXES)
def test_new_candidate_draft_review_registration_hold_for_each_axis(route,axis):
    context,request=setup_candidate(route,axis)
    # No Meta token/template and no provider calls; a genuine source-bound
    # route preview still works before activation.
    for key in ("ASHBEL_PHASE1_BUSINESS_ACCEPTED","ASHBEL_PHASE2_OUTREACH_ENABLED",
                "WA_ACCESS_TOKEN","WHATSAPP_ACCESS_TOKEN",
                "ASHBEL_CANONICAL_FIRST_CONTACT_TEMPLATE"):
        route["monkeypatch"].delenv(key,raising=False)
    preview=call(route,request,"preview")
    assert preview["status"]=="route_draft_preview_only" and not preview["registration_enabled"]
    assert not preview["sent_outreach"] and not preview["crm_written"]
    dh=preview["review_digest"]
    assert call(route,request,"approve_draft",review_digest="wrong")["status"]=="blocked"
    approved=call(route,request,"approve_draft",review_digest=dh)
    assert approved["status"]=="route_draft_approved_only"
    assert call(route,request,"approve_draft",review_digest=dh)["approval_id"]==approved["approval_id"]
    consent={"review_digest":dh,"approval_id":approved["approval_id"],"confirm_registration":True}
    assert call(route,request,"register",**consent)["reason"]=="phase2_registration_not_activated"
    assert route["session"].post.call_count==0 and len(route["rows"])==1
    for key in ("ASHBEL_PHASE1_BUSINESS_ACCEPTED","ASHBEL_PHASE2_OUTREACH_ENABLED"):
        route["monkeypatch"].setenv(key,"true")
    assert call(route,request,"register",**{**consent,"approval_id":"other"})["status"]=="blocked"
    result=call(route,request,"register",**consent)
    assert result["status"]=="registered_hold" and result["crm_written"]
    assert result["phase2_disposition"]=="HOLD" and result["revalidation_required"]
    assert not result["transport_authorized"] and not result["sent_outreach"]
    assert route["session"].post.call_count==1 and len(route["rows"])==2
    row=route["rows"][1]
    assert not row[15] and not row[16] and row[38]=="נדרש אישור לפנייה"
    assert row[28]=="https://example.invalid/"+axis and row[34]==registration.AXES[axis]
    assert row[41]=="ashbel-opportunity:"+request["opportunity_id"]
    assert result["lead_id"]==row[12]
    with storage.get_session() as session:
        claim=session.query(BusinessEventModel).one()
        assert claim.source=="canonical_phase2_registration" and claim.status=="write_claimed"
        assert claim.event_type=="opportunity.discovered" and claim.facts["approval_id"]==approved["approval_id"]
    # Even if source context is still cached, read-back is idempotent.
    replay=call(route,request,"register",**consent)
    assert replay["status"]=="registered_hold" and replay["replayed"]
    assert route["session"].post.call_count==1
    # Once source snapshot updates, stale source cannot reauthorize new action.
    context["snapshot_sha256"]="new-canonical-crm-hash"
    assert call(route,request,"register",**consent)["reason"]=="phase1_event_or_current_evidence_unverified"
    assert route["session"].post.call_count==1


def test_missing_route_and_existing_inbound_hold_not_second_crm_row(route):
    _,request=setup_candidate(route,"private_homes")
    for key in ("ASHBEL_PHASE1_BUSINESS_ACCEPTED","ASHBEL_PHASE2_OUTREACH_ENABLED"):
        route["monkeypatch"].setenv(key,"true")
    preview=call(route,request,"preview")
    approved=call(route,request,"approve_draft",review_digest=preview["review_digest"])
    row=[""]*len(HEADERS)
    row[7]="New private_homes";row[5]="Fixture city";row[12]="existing-inbound";row[15]="0500000001"
    route["rows"].append(row)
    result=call(route,request,"register",review_digest=preview["review_digest"],
                approval_id=approved["approval_id"],confirm_registration=True)
    assert result["reason"]=="existing_or_ambiguous_lead_requires_review"
    assert route["session"].post.call_count==0
    assert route["rows"][1][12]=="existing-inbound"


def test_bad_route_unverified_source_and_unauthorized_entry(route):
    _,request=setup_candidate(route,"private_homes")
    route["auth"].return_value=False
    assert route["client"].post("/api/owner/opportunity-registration",json={**request,"action":"preview"}).status_code==401
    route["auth"].return_value=True
    for bad in ({"action":"send"},{ "action":"register" },{"action":"preview","phone":"0500000001"}):
        assert route["client"].post("/api/owner/opportunity-registration",json={**request,**bad}).status_code==400
    def absent(*args):
        return {"opportunity_id":request["opportunity_id"],"revenue_axis":"private_homes"}
    route["monkeypatch"].setattr(handoff,"load_verified_candidate",absent)
    assert call(route,request,"preview")["reason"]=="source_bound_route_registration_evidence_missing"
    assert route["session"].post.call_count==0


def _registration_claim_fixture(project_name,city,source_url,axis,external=None):
    candidate={"event_id":"fixture-original", "material_sha256":"a"*64, "qa_task_id":"fixture-qa",
        "project_name":project_name,"city":city,"source_url":source_url,"draft_body":"Fixture draft",
        "revenue_axis":axis,"external_source_key":external,
        "contact_route":{"status":"independently_verified_business_route","source_url":source_url,
            "permission_verified":True,"public_invitation_evidence":"request proposals"}}
    ident=opportunity_identity(candidate);candidate["opportunity_id"]=ident
    prepared=registration.registration_candidate(candidate,{"snapshot_sha256":"fixture-snapshot"},{"revision":"1.19"})
    approval_id=registration.record_route_review(prepared)
    row=prepared["row"]
    canonical={"id":row[12],"name":row[7],"city":row[5],"source_url":row[28],
        "external_source_key":row[41],"source_history":row[11],"status":row[1],"contact_permission":row[38]}
    def claim():
        from services.business_events.runtime import ingest_event
        return ingest_event({"source":"canonical_phase2_registration","source_event_id":ident,
            "source_ref":source_url,"event_type":"opportunity.discovered",
            "occurred_at":"2027-01-01T07:00:00Z",
            "facts":{"lead_id":row[12],"opportunity_id":ident,"phase1_event_id":candidate["event_id"],
                     "material_sha256":candidate["material_sha256"],"qa_task_id":candidate["qa_task_id"],
                     "review_digest":prepared["review_digest"],"approval_id":approval_id,"no_outreach":True}},
            intake_claim=True)
    return canonical,claim,ident,approval_id


@pytest.mark.parametrize("axis,kind,text",[("private_homes","private_home","בית פרטי"),
        ("residential_buildings","residential_project","פרויקט מגורים"),
        ("referral_partners","referral_partner","פיקוח בנייה ואדריכלים")])
def test_registered_exact_identity_revalidates_not_new_preserving_dedup(route,axis,kind,text):
    from engines.lead_acquisition_engine import review_public_opportunities
    from tests.test_public_opportunities import SIGNAL, AREA, TODAY, context
    signal={**SIGNAL,"kind":kind,"evidence_text":text+" בפתח תקווה בשלב חפירת מרתף"}
    canonical,claim,ident,approval_id=_registration_claim_fixture(signal["project_name"],signal["city"],signal["source_url"],axis)
    # A manual CRM row bearing a marker is not an owner-reviewed registration
    # receipt until the original exact durable claim exists.
    assert review_public_opportunities(context([canonical]),[signal],AREA,today=TODAY)["rejected"][0]["reason"]=="possible_existing_crm_record"
    assert claim()["status"]=="write_claimed"
    result=review_public_opportunities(context([canonical]),[signal],AREA,today=TODAY)
    c=result["candidates"][0]
    assert c["registered_crm_lead_id"]==canonical["id"] and c["new_discovery"] is False
    assert result["verified_new_leads"]==0 and not result["crm_written"] and not result["sent_outreach"]
    for changed in ({**canonical,"source_history":"different"},
                    {**canonical,"contact_permission":"בוטלה"},
                    {**canonical,"id":"wrong"},
                    {**canonical,"source_url":"https://example.test/other"}):
        assert review_public_opportunities(context([changed]),[signal],AREA,today=TODAY)["rejected"][0]["reason"]=="possible_existing_crm_record"
    other={**canonical,"id":"other"}
    assert review_public_opportunities(context([canonical,other]),[signal],AREA,today=TODAY)["rejected"][0]["reason"]=="possible_existing_crm_record"
    with storage.get_session() as session:
        session.get(ApprovalModel,approval_id).status="denied"
    assert review_public_opportunities(context([canonical]),[signal],AREA,today=TODAY)["rejected"][0]["reason"]=="possible_existing_crm_record"


def test_external_source_key_revalidation_precise_existing_identity_and_bonim_hold(route):
    from engines.lead_acquisition_engine import review_public_opportunities
    from tests.test_public_opportunities import SIGNAL, AREA, TODAY, context
    from skills.bonim_public_map import ROOT, review
    external="bonim:1234"
    name="בונים בישראל — פרויקט 1234"
    signal={**SIGNAL,"kind":"private_home","project_name":name,"source_url":ROOT,
            "evidence_text":"בית פרטי בפתח תקווה בשלב חפירת מרתף"}
    canonical,claim,ident,approval_id=_registration_claim_fixture(name,signal["city"],ROOT,"private_homes",external)
    batch={"observed_date":TODAY.isoformat(),"candidates":[{"external_source_key":external,
        "source_updated_date":TODAY.isoformat(),"city":signal["city"],"project_stage":signal["project_stage"],
        "material_sha256":"fixture","material_changed":True}]}
    assert not review(batch,[canonical],TODAY)  # A bare marker is not a registration.
    assert claim()["status"]=="write_claimed"
    regular=review_public_opportunities(context([canonical]),[signal],AREA,today=TODAY)
    c=regular["candidates"][0]
    assert c["external_source_key"]==external and opportunity_identity(c)==ident
    assert c["registered_crm_lead_id"]==canonical["id"] and c["new_discovery"] is False
    bonim=review(batch,[canonical],TODAY)
    assert len(bonim)==1 and bonim[0]["registered_crm_lead_id"]==canonical["id"]
    assert bonim[0]["phase1_decision"]=="HOLD" and bonim[0]["new_discovery"] is False
    assert bonim[0]["ready_for_approval"] is False and not bonim[0]["contact_route"]["permission_verified"]
    assert not review(batch,[canonical,{**canonical,"id":"unrelated"}],TODAY)
    assert not review(batch,[{**canonical,"source_url":"https://example.test/wrong"}],TODAY)
    assert not review(batch,[{**canonical,"city":"רעננה"}],TODAY)
    with storage.get_session() as session:
        session.get(ApprovalModel,approval_id).status="denied"
    assert not review(batch,[canonical],TODAY)


def _register_and_refresh(route,axis="private_homes"):
    context,request=setup_candidate(route,axis)
    for key in ("ASHBEL_PHASE1_BUSINESS_ACCEPTED","ASHBEL_PHASE2_OUTREACH_ENABLED",
                "ASHBEL_CRM_WRITEBACK_ENABLED"):
        route["monkeypatch"].setenv(key,"true")
    preview=call(route,request,"preview")
    approved=call(route,request,"approve_draft",review_digest=preview["review_digest"])
    result=call(route,request,"register",review_digest=preview["review_digest"],approval_id=approved["approval_id"],
                confirm_registration=True)
    assert result["status"]=="registered_hold" and route["session"].post.call_count==1
    old=request
    context["snapshot_sha256"]="after-registration"
    assert call(route,old,"link_preview",provider_message_id="")["reason"]=="phase1_event_or_current_evidence_unverified"
    _,request=setup_candidate(route,axis,snapshot="after-registration",event_id="fresh-event")
    for key,value in (("META_APP_SECRET","fixture-signing-secret"),("WA_PHONE_NUMBER_ID","123456789"),
                      ("WA_VERIFY_TOKEN","fixture-verify-token"),("ASHBEL_WHATSAPP_EXPECTED_DISPLAY_PHONE","972552523454")):
        route["monkeypatch"].setenv(key,value)
    return request


def _signed_inbound(route,body,provider_id="wamid.fixture.inbound",sender="972500000001",signed=True,stamp=None):
    import hashlib,hmac,time
    payload={"object":"whatsapp_business_account","entry":[{"changes":[{"field":"messages","value":{
        "metadata":{"phone_number_id":"123456789","display_phone_number":"972552523454"},
        "messages":[{"from":sender,"id":provider_id,"timestamp":str(int(stamp or time.time())),
            "type":"text","text":{"body":body}}]}}]}]}
    raw=json.dumps(payload,ensure_ascii=False).encode()
    signature="sha256="+hmac.new(b"fixture-signing-secret",raw,hashlib.sha256).hexdigest() if signed else "sha256="+"0"*64
    return route["client"].post("/api/webhooks/whatsapp",data=raw,content_type="application/json",
                                headers={"X-Hub-Signature-256":signature})


@pytest.mark.parametrize("axis",registration.AXES)
def test_new_registration_then_signed_exact_link_and_fresh_qualified_snapshot(route,axis):
    import time
    from services.integrations.first_contact_transport import read_verified_consent
    request=_register_and_refresh(route,axis)
    body="אני מאשר לקבל הודעות בוואטסאפ מאשבל בנוגע לפרויקט New "+axis
    assert _signed_inbound(route,body,signed=False).status_code==401
    assert call(route,request,"link_preview",provider_message_id="")["reason"]=="no_current_signed_receipt_matching_exact_project"
    assert _signed_inbound(route,"אני מאשר לקבל הודעות בוואטסאפ מאשבל בנוגע לפרויקט Other",provider_id="wamid.fixture.other").status_code==200
    assert call(route,request,"link_preview",provider_message_id="wamid.fixture.other")["status"]=="blocked"
    assert _signed_inbound(route,body).status_code==200
    preview=call(route,request,"link_preview",provider_message_id="")
    assert preview["status"]=="signed_contact_link_preview"
    details=preview["link_details"]
    assert details["explicit_signed_opt_in"] and details["permission_after_link"]=="הסכמה מפורשת מתועדת"
    assert not preview["crm_written"] and not preview["transport_authorized"] and route["session"].post.call_count==1
    decision={"provider_message_id":details["provider_message_id"],"link_digest":preview["link_digest"],"confirm_link":True}
    assert call(route,request,"link_confirm",**{**decision,"link_digest":"wrong"})["status"]=="blocked"
    result=call(route,request,"link_confirm",**decision)
    assert result["status"]=="signed_contact_linked_hold" and result["crm_written"]
    assert result["revalidation_required"] and not result["transport_authorized"] and not result["sent_outreach"]
    rows=route["rows"];assert len(rows)==2 and route["session"].post.call_count==2
    assert rows[1][15]=="0500000001" and rows[1][38]=="הסכמה מפורשת מתועדת"
    assert rows[1][11].count(details["receipt_marker"])==1
    consent=read_verified_consent(details["provider_message_id"],details["recipient"],details["phone_id"],
        "New "+axis,rows,rows[1][12],now=time.time)
    assert consent and consent["crm_receipt_marker"]==details["receipt_marker"]
    replay=call(route,request,"link_confirm",**decision)
    assert replay["status"]=="link_already_verified" and route["session"].post.call_count==2


@pytest.mark.parametrize("body,expected",[("New private_homes, Fixture city אל תפנו אליי יותר","בוטלה"),
        ("New private_homes, Fixture city אשמח לפרטים","נדרש אישור לפנייה")])
def test_signed_contact_refusal_or_interest_no_inferred_opt_in(route,body,expected):
    request=_register_and_refresh(route)
    assert _signed_inbound(route,body).status_code==200
    preview=call(route,request,"link_preview",provider_message_id="")
    assert preview["status"]=="signed_contact_link_preview"
    details=preview["link_details"]
    assert details["permission_after_link"]==expected and not details["explicit_signed_opt_in"]
    result=call(route,request,"link_confirm",provider_message_id=details["provider_message_id"],
        link_digest=preview["link_digest"],confirm_link=True)
    assert result["status"]=="signed_contact_linked_hold"
    assert route["rows"][1][38]==expected
    assert not result["sent_outreach"]


def test_current_signed_stop_ambiguous_sender_duplicate_and_expiry_fail_closed(route):
    import time
    request=_register_and_refresh(route)
    project="New private_homes"
    exact="אני מאשר לקבל הודעות בוואטסאפ מאשבל בנוגע לפרויקט "+project
    assert _signed_inbound(route,exact,provider_id="wamid.old",stamp=time.time()-31*86400).status_code==200
    assert call(route,request,"link_preview",provider_message_id="wamid.old")["status"]=="blocked"
    assert _signed_inbound(route,project+", Fixture city אל תפנו אליי יותר",provider_id="wamid.stop",stamp=time.time()-5).status_code==200
    assert _signed_inbound(route,exact).status_code==200
    preview=call(route,request,"link_preview",provider_message_id="")
    assert preview["link_details"]["permission_after_link"]=="לא לפנות עד בדיקת בעלים"
    # Another exact sender prevents even an explicitly selected old match.
    assert _signed_inbound(route,exact,provider_id="wamid.another",sender="972500000002").status_code==200
    assert call(route,request,"link_preview",provider_message_id="wamid.fixture.inbound")["reason"]=="multiple_signed_senders_for_project_require_identity_review"
    assert route["session"].post.call_count==1


def test_link_rejects_existing_contact_and_duplicate_receipt_identity(route):
    request=_register_and_refresh(route)
    exact="אני מאשר לקבל הודעות בוואטסאפ מאשבל בנוגע לפרויקט New private_homes"
    assert _signed_inbound(route,exact).status_code==200
    preview=call(route,request,"link_preview",provider_message_id="")
    assert preview["status"]=="signed_contact_link_preview"
    other=[""]*len(HEADERS);other[7]="Another";other[12]="other";other[15]="0500000001"
    route["rows"].append(other)
    result=call(route,request,"link_confirm",provider_message_id=preview["link_details"]["provider_message_id"],
                link_digest=preview["link_digest"],confirm_link=True)
    assert result["reason"]=="signed_contact_already_linked_to_other_crm_row"
    assert route["session"].post.call_count==1 and not route["rows"][1][15]


def test_signed_link_requires_durable_original_owner_registration_claim(route):
    request=_register_and_refresh(route)
    source_history=route["rows"][1][11]
    route["rows"][1][11]="[ashbel-opportunity:"+request["opportunity_id"]+"] forged marker"
    assert _signed_inbound(route,"אני מאשר לקבל הודעות בוואטסאפ מאשבל בנוגע לפרויקט New private_homes").status_code==200
    assert call(route,request,"link_preview",provider_message_id="")["reason"]=="durable_registration_review_or_claim_unverified"
    route["rows"][1][11]=source_history
    with storage.get_session() as session:
        approval=session.query(ApprovalModel).one()
        approval.status="denied"
    assert call(route,request,"link_preview",provider_message_id="")["reason"]=="durable_registration_review_or_claim_unverified"
    assert route["session"].post.call_count==1


@pytest.mark.parametrize("body",["New private_homes extension https://example.invalid/private_homes",
        "New private_homes. https://example.invalid/private_homes.evil",
        "New private_homes, Fixture city extension",
        "New private_homes, Fixture city, לא אני האחראי"])
def test_contact_identity_rejects_source_prefix_and_wrong_contact(route,body):
    request=_register_and_refresh(route)
    assert _signed_inbound(route,body).status_code==200
    assert call(route,request,"link_preview",provider_message_id="")["reason"]=="no_current_signed_receipt_matching_exact_project"
    assert route["session"].post.call_count==1 and not route["rows"][1][15]
