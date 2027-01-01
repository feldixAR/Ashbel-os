"""Stage 2 business acceptance on synthetic, isolated current source receipts.

All three revenue axes use the real Phase1->approval->transport->signed
provider->canonical readback->CEO/auditor path. No real account/file/contact.
"""
import base64
import datetime as dt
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
from services.integrations import first_contact_transport as tr, stage2_progression as sp
from services.integrations.verified_lead_intake import (
    HEADERS, BUSINESS_PHONE, record_reply, register_reply_review, classify_verified_reply,
    prepare_first_contact_preview, approve_first_contact_draft, contact_suppressed,
    canonical_whatsapp_intake, prepare_reply_approval, execute_verified_reply,
)
from services.business_events.owner_decisions import opportunity_identity, phase1_material_digest
from services.business_events.phase2_handoff import verified_candidate, bind_canonical_target
from services.business_events import runtime as rt
from services.integrations.business_source import interpret_snapshot, WORK_HEADERS
from services.storage import db
from services.storage.models.approval import ApprovalModel
from services.storage.models.message import MessageModel
from services.storage.repositories.approval_repo import ApprovalRepository

PHONE="123456789"
RECIPIENT="972500000001"
SECRET="synthetic-stage2-secret"
CONSENT="wamid.synthetic-axis-consent"
FIRST="wamid.synthetic-axis-first"
REPLY="wamid.synthetic-axis-reply"
BODY=b"%PDF-1.4\nsynthetic specification bytes\n"
DOC={"id":"12345678901","mime_type":"application/pdf","sha256":base64.b64encode(hashlib.sha256(BODY).digest()).decode(),
    "filename":"מפרט בדיקה.pdf"}
AXES=("private_homes","residential_buildings","referral_partners")


class Response:
    def __init__(self, data=None, chunks=None, code=200):
        self.data=data;self.chunks=chunks;self.status_code=code
    def json(self): return self.data
    def __enter__(self): return self
    def __exit__(self,*args): return False
    def iter_content(self,**kwargs): return iter(self.chunks or [])


def verified_document(document, phone_id, token, *, chunks=None, host="lookaside.fbsbx.com"):
    calls=[]
    def get(url,**kw):
        calls.append((url,kw))
        assert kw["allow_redirects"] is False
        if len(calls)==1:
            assert kw["params"]=={"phone_number_id":PHONE}
            return Response({"id":DOC["id"],"mime_type":DOC["mime_type"],"sha256":DOC["sha256"],
                             "messaging_product":"whatsapp","file_size":len(BODY),"url":"https://"+host+"/fixture-media"})
        assert kw["stream"]
        return Response(chunks=chunks if chunks is not None else [BODY])
    return sp.read_verified_document(document,phone_id,token,get=get)


@pytest.fixture
def pipeline(monkeypatch):
    engine=create_engine("sqlite://",poolclass=StaticPool,connect_args={"check_same_thread":False})
    monkeypatch.setattr(db,"engine",engine)
    monkeypatch.setattr(db,"SessionLocal",sessionmaker(bind=engine,expire_on_commit=False))
    db.create_all_tables()
    for flag in ("ASHBEL_PHASE1_BUSINESS_ACCEPTED","ASHBEL_PHASE2_OUTREACH_ENABLED",
                 "ASHBEL_CANONICAL_WHATSAPP_SEND_ENABLED","ASHBEL_CRM_WRITEBACK_ENABLED","ASHBEL_BUSINESS_EVENTS_ENABLED"):
        monkeypatch.setenv(flag,"true")
    monkeypatch.setenv("WA_PHONE_NUMBER_ID",PHONE)
    monkeypatch.delenv("WHATSAPP_PHONE_NUMBER_ID",raising=False)
    monkeypatch.setenv("ASHBEL_WHATSAPP_EXPECTED_DISPLAY_PHONE",BUSINESS_PHONE)
    monkeypatch.setenv("META_APP_SECRET",SECRET)
    monkeypatch.setenv("WA_VERIFY_TOKEN","fixture-verify-token")
    monkeypatch.delenv("WEBHOOK_VERIFY_TOKEN",raising=False)
    monkeypatch.setenv("BUSINESS_ID","ashbel")
    app=Flask(__name__)
    app.register_blueprint(webhooks.bp,url_prefix="/api")
    app.register_blueprint(owner_web.bp,url_prefix="/api")
    monkeypatch.setattr(owner_web,"_auth",lambda **_:True)
    from services.integrations.calendar import calendar_service
    monkeypatch.setattr(calendar_service,"create_event",Mock(side_effect=AssertionError("no calendar write")))
    monkeypatch.setattr(sp,"read_verified_document",lambda *args,**kwargs: _verified_read(*args,**kwargs))
    def webhook(*,ref=REPLY,body=None,doc=None,status=None,stamp=None,sender=RECIPIENT,quoted=None):
        stamp=stamp or int(time.time())
        if status:
            item={"statuses":[{"id":ref,"recipient_id":sender,"status":status,"timestamp":str(stamp)}]}
        else:
            message={"id":ref,"from":sender,"timestamp":str(stamp),"type":"document" if doc else "text"}
            if doc:
                message["document"]={**doc,"caption":body or ""}
            else:
                message["text"]={"body":body}
            if quoted:
                message["context"]={"id":quoted}
            item={"messages":[message]}
        payload={"object":"whatsapp_business_account","entry":[{"changes":[{"field":"messages","value":{
            "metadata":{"phone_number_id":PHONE,"display_phone_number":BUSINESS_PHONE},**item}}]}]}
        raw=json.dumps(payload,ensure_ascii=False).encode()
        sig="sha256="+hmac.new(SECRET.encode(),raw,hashlib.sha256).hexdigest()
        return app.test_client().post("/api/webhooks/whatsapp",data=raw,content_type="application/json",
                                      headers={"X-Hub-Signature-256":sig})
    def read_receipt(ref=REPLY):
        with db.get_session() as session:
            row=session.get(MessageModel,str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:whatsapp:inbound:"+ref)))
            meta=json.loads(row.raw_payload)
            return {"id":ref,"sender":meta["sender"],"phone_id":meta["phone_id"],"channel":"whatsapp",
                "display_phone":BUSINESS_PHONE,"verified":True,"body":row.body,
                "provider_timestamp":meta["provider_timestamp"],"document":meta.get("document"),"in_reply_to":meta.get("in_reply_to")}
    # Preserve injectable document transport. No real requests.
    # monkeypatch above wraps a saved original below using temporary fixture helper.
    def _verified_read(doc, phone, token):
        from services.integrations.whatsapp_client import WHATSAPP_READ_API_URL
        def get(url,**kw):
            if url.startswith(WHATSAPP_READ_API_URL):
                return Response({"id":DOC["id"],"sha256":DOC["sha256"],"mime_type":DOC["mime_type"],
                                 "file_size":len(BODY),"messaging_product":"whatsapp","url":"https://lookaside.fbsbx.com/fixture"})
            return Response(chunks=[BODY])
        return _REAL_READ(doc,phone,token,get=get)

    def initial(axis, draft):
        now=dt.datetime.now(sp.IL)
        today=now.date().isoformat()
        title="Synthetic "+axis
        candidate={"project_name":title,"city":"Fixture city","revenue_axis":axis,
                   "source_url":"https://example.invalid/"+axis,"source_checked_at":now.isoformat(),
                   "phase1_decision":"READY_FOR_APPROVAL","ready_for_approval":True,"phase1_qa_outcome":"approved",
                   "phase1_missing_gates":[],"contact_route":{"permission_verified":True,"public_invitation_evidence":"fixture only"},
                   "approval_draft":draft,"commercial_evidence":{"fixture":True},"phase1_qa_task_id":"qa-task",
                   "phase1_qa_source_event_id":"phase1-event","phase1_qa_packet_sha256":"packet"}
        ident=opportunity_identity(candidate);candidate["opportunity_id"]=ident
        digest=phase1_material_digest(candidate,"1.20");candidate["phase1_qa_material_sha256"]=digest
        task={"id":"qa-task","type":"business_event_ai_qa","status":"done","input_data":{
            "event_id":"phase1-event","phase1_packet_sha256":"packet","phase1_material_digests":{ident:digest}},
            "output_data":{"phase1_packet_sha256":"packet","status":"provider_checked","provider":"openai",
                "provider_response_id":"isolated-only","phase1_candidate_verdicts":{ident:{"material_sha256":digest,"passed":True}}}}
        event={"id":"phase1-event","status":"analyzed","output":{"source_fingerprint":"sheet","independent_auditor":{"passed":True},
            "public_opportunity_research":{"status":"screened_read_only","projection_audit":{"passed":True},"canonical_snapshot_sha256":"sheet",
                "source_revision":"1.20","candidates":[candidate]}}}
        context={"health":"read_ok","source_freshness":"verified_same_version","snapshot_sha256":"sheet"}
        policy={"health":"read_ok","revision":"1.20"}
        verified=verified_candidate(event,ident,context,policy,task,None,today=today)
        lead=[ ""]*len(HEADERS)
        lead[1],lead[5],lead[7],lead[12],lead[15],lead[28],lead[38],lead[39]=(
            "מעקב","Fixture city",title,"fixture-"+axis,RECIPIENT,candidate["source_url"],"הסכמה מפורשת מתועדת","מאומת")
        rows=[list(HEADERS),lead]
        def writer(n,old,new,expected):
            assert rows[n-1]==expected and rows[n-1][11]==old
            rows[n-1][11]=new
        consent_body="אני מאשר לקבל הודעות בוואטסאפ מאשבל בנוגע לפרויקט "+title
        assert webhook(ref=CONSENT,body=consent_body).status_code==200
        assert record_reply(read_receipt(CONSENT),lead[12],"הסכמה מתועדת",lambda:rows,writer)["status"]=="verified"
        target=bind_canonical_target(rows,verified)
        data={**target,"template_name":"fixture","template_language":"he"}
        binding={k:verified[k] for k in ("event_id","opportunity_id","material_sha256","qa_task_id")}
        preview=prepare_first_contact_preview(rows,data,phone_id=PHONE,existing_outbound=lambda *_:False,phase1_binding=binding)
        approval=approve_first_contact_draft(rows,{**data,"confirm_first_contact_draft":True,"approval_digest":preview["approval_digest"]},
            phone_id=PHONE,existing_outbound=lambda *_:False,record_approval=ApprovalRepository().record_canonical_first_contact_draft,
            phase1_binding=binding)
        data.update(approval_id=approval["approval_id"],consent_provider_message_id=CONSENT)
        transport=tr.prepare_transport(rows,data,phone_id=PHONE,phase1_binding=binding,candidate=verified,
            existing_outbound=lambda *_:False,verify_template=lambda *_:{"phone_id":PHONE,"name":"fixture","language":"he","status":"APPROVED",
                "template_id":"987654321","waba_id":"567890123","body":draft})
        assert transport["status"]=="first_contact_transport_preview"
        post=Mock(return_value={"status":"accepted","provider_message_id":FIRST})
        result=tr.execute_transport(transport,{"confirm_send":True,"transport_digest":transport["transport_digest"]},
            send_template=post,recheck_current=lambda *_:True,record_approval=ApprovalRepository().record_canonical_first_contact_transport)
        assert result["status"]=="accepted" and not result["delivery_verified"]
        assert webhook(ref=FIRST,status="delivered").status_code==200
        status=tr.record_transport_outcome(data["approval_id"],lambda:rows,writer)
        assert status["delivery_verified"] and status["crm_note_status"]=="verified"
        post.assert_called_once()
        packet=transport["transport_details"]
        def review(ref=REPLY):
            receipt=sp.bind_reply_evidence(read_receipt(ref),lead[12],"fixture-token")
            saved=record_reply(receipt,lead[12],"תיעוד אוטומטי של אסמכתה חתומה",lambda:rows,writer)
            assert saved["status"]=="verified"
            registered=register_reply_review(saved,"fixture-workbook",rt.ingest_event,rt.get_event)
            assert registered["review_event_readback_verified"]
            context=interpret_snapshot({"valueRanges":[{"values":[list(HEADERS[:31]),lead[:31]]},
                {"values":[list(WORK_HEADERS),["ספק סינתטי","הכשרת ספק","2026-11-16","טרם הוכשרה חלופה","בעלים","","fixture","תפעול"],["מעקבי לידים"]]}]},
                "fixture-workbook",dt.datetime.now(dt.timezone.utc).isoformat())
            processed=rt.process_event(registered["review_event_id"],context=context)
            assert processed["status"]=="analyzed"
            decision=rt.get_event(registered["review_event_id"])["output"]
            assert decision["independent_auditor"]["passed"] and not decision["external_execution"]
            return receipt,saved,registered,decision,context
        return data,lead,rows,packet,status,review,post
    yield initial,webhook,read_receipt,app
    engine.dispose()


_REAL_READ=sp.read_verified_document


@pytest.mark.parametrize("axis",AXES)
@pytest.mark.parametrize("case",["requested","received","proposed","agreed","wrong","refused","opt_out","no_response","old"])
def test_three_axis_business_transition(pipeline,axis,case):
    initial,webhook,read_receipt,app=pipeline
    day=(dt.datetime.now(sp.IL).date()+dt.timedelta(days=2)).isoformat()
    draft="מציע פגישה בתאריך "+day+" בשעה 13:00" if case=="agreed" else "נשמח לקבל מפרט לפרויקט"
    data,lead,rows,packet,status,review,post=initial(axis,draft)
    stamp=int(time.time())+1
    if case in {"no_response","old"}:
        if case=="old":
            assert webhook(body="אני מעוניין",stamp=int(status["accepted_timestamp"])-3600).status_code==200
        observation=sp.inbox_after_delivery(packet,status["accepted_timestamp"],status["delivery_timestamp"],clock=lambda:time.time()+4*86400)
        assert observation["reply_disposition"]=="no_response_recorded"
        assert observation["next_action"]=="review_no_response_hold" and observation["contact_permission"]=="unchanged"
        assert observation["internal_due"] and observation["action_owner"]=="sales"
        return
    bodies={"requested":"שלחו לי את המפרט","received":"מצורף מפרט","proposed":"בואו נקבע פגישה",
            "agreed":"אני מאשר פגישה בתאריך "+day+" בשעה 13:00","wrong":"לא אני האחראי",
            "refused":"לא מעוניין כרגע","opt_out":"אני מעוניין לקבל מידע אבל אל תכתבו לי יותר"}
    expected={"requested":"spec_requested","received":"spec_received","proposed":"meeting_proposed",
              "agreed":"meeting_agreed","wrong":"wrong_contact","refused":"refused","opt_out":"opt_out"}[case]
    assert webhook(body=bodies[case],doc=DOC if case=="received" else None,
                   quoted=FIRST if case=="agreed" else None,stamp=stamp).status_code==200
    pending=tr.read_transport_status(data["approval_id"])
    assert pending["inbound_provider_message_id"]==REPLY
    receipt,saved,registered,out,context=review()
    assert saved["disposition"]==expected
    nxt=out["ceo_decision"]["next_action"]
    assert nxt["reply_disposition"]==expected and nxt["internal_due"]
    assert nxt["execution"]=="internal_review_only" and out["ceo_decision"]["requires_owner_approval"]
    final=tr.read_transport_status(data["approval_id"])
    assert final["canonical_reply_review_verified"] and final["reply_disposition"]==expected
    if case=="received":
        assert nxt["owner"]=="engineering" and nxt["document_evidence"]["sha256"]==hashlib.sha256(BODY).hexdigest()
        assert nxt["spec_approved"] is False
    else:
        assert nxt["owner"]=="sales"
    if case=="agreed":
        calendar=nxt["calendar_draft"]
        assert calendar["meeting_date"]==day and calendar["meeting_time"]=="13:00"
        assert calendar["needs_approval"] and not calendar["event_created"]
        # Product owner explicitly approves the internal event, and only the
        # existing calendar provider boundary is injected. Calendar API
        # creation and readback are separate observations.
        from services.integrations.calendar import EventResult
        assert final.get("calendar_digest")
        context={**context,"source_freshness":"verified_same_version","snapshot_sha256":"verified-fixture"}
        calendar_write=Mock(return_value=EventResult(success=True,mode="api",event_id="fixture-calendar"))
        start=dt.datetime.fromisoformat(day+"T13:00").replace(tzinfo=sp.IL)
        end=start+dt.timedelta(minutes=calendar["duration_min"])
        day_view={"status":"read_ok","events":[{"event_id":"fixture-calendar","title":calendar["meeting_title"],
                      "start":start.isoformat(),"end":end.isoformat(),"all_day":False}]}
        options={"recheck":lambda:tr.read_transport_status(data["approval_id"]),"load_context":lambda:context,
                 "load_policy":lambda:{"health":"read_ok","revision":"1.20"},"write":calendar_write,
                 "read_day":lambda _:day_view}
        denied=sp.sync_agreed_calendar(final,data["approval_id"],"changed",**options)
        assert denied["status"]=="blocked"
        calendar_write.assert_not_called()
        synced=sp.sync_agreed_calendar(final,data["approval_id"],final["calendar_digest"],**options)
        assert synced["status"]=="calendar_verified" and not synced["sent_outreach"]
        calendar_write.assert_called_once()
        assert calendar_write.call_args.args[0].task_id=="phase2-meeting:"+lead[12]
        mismatch=sp.sync_agreed_calendar(final,data["approval_id"],final["calendar_digest"],**{
            **options,"read_day":lambda _:{"status":"read_ok","events":[{**day_view["events"][0],"start":end.isoformat()}]}})
        assert mismatch["status"]=="calendar_unverified" and mismatch["calendar_written"] is None
    else:
        assert "calendar_draft" not in nxt
    if case in {"wrong","refused","opt_out"}:
        assert contact_suppressed(lead[11]) and "draft_suggestion" not in final
    if case in {"requested","proposed"}:
        assert final["draft_suggestion"]
        route=app.test_client()
        payload={"action":"draft","approval_id":data["approval_id"],"provider_message_id":REPLY,"draft_body":final["draft_suggestion"]}
        with pytest.MonkeyPatch.context() as mp:
            intake=Mock(return_value={"status":"draft_ready","sent_outreach":False})
            mp.setattr("services.integrations.verified_lead_intake.canonical_whatsapp_intake",intake)
            assert route.post("/api/owner/opportunity-response",json={**payload,"provider_message_id":"wamid.wrong"}).json["data"]["status"]=="blocked"
            intake.assert_not_called()
            assert route.post("/api/owner/opportunity-response",json=payload).json["data"]["status"]=="draft_ready"
            assert intake.call_args.kwargs=={"reply":True,"draft":True}
        # An actual first-contact relationship with actionable signed consent
        # can progress through the existing exact reply approval, never
        # downgraded to the old inbound-only permission gate.
        event=rt.get_event(registered["review_event_id"])
        approved_draft=prepare_reply_approval(receipt,lead[12],final["draft_suggestion"],rows,event)
        assert approved_draft["status"]=="draft_ready"
        approval=ApprovalRepository().create_canonical_reply_draft(approved_draft["details"])
        ApprovalRepository().resolve(approval.id,status="approved",resolved_by="owner")
        reply_data={"action":"send","approval_id":approval.id,"draft_sha256":approved_draft["details"]["draft_sha256"],
                    "confirm_send":True,"confirm_customer_consent":True}
        send=Mock(return_value="wamid.synthetic-followup")
        old_permission=lead[38]
        lead[38]="נדרש אישור לפנייה"
        denied=execute_verified_reply(reply_data,receipt,rows,event,PHONE,send,now=lambda:time.time()+2)
        assert denied["status"]=="blocked"
        send.assert_not_called()
        lead[38]=old_permission
        result=execute_verified_reply(reply_data,receipt,rows,event,PHONE,send,now=lambda:time.time()+2)
        assert result["status"]=="accepted" and not result["delivery_verified"]
        assert execute_verified_reply(reply_data,receipt,rows,event,PHONE,send,now=lambda:time.time()+2)==result
        send.assert_called_once()
    # Provider replays never produce a second canonical note or send.
    assert webhook(body=bodies[case],doc=DOC if case=="received" else None,
                   quoted=FIRST if case=="agreed" else None,stamp=stamp).status_code==200
    assert lead[11].count(saved["marker"])==1
    post.assert_called_once()


@pytest.mark.parametrize("body",[
    "לא רוצה לקבל עוד הודעות","נא לא לשלוח לי יותר הודעות","אל תתקשרו אליי שוב",
    "אני מעוניין לקבל מידע אבל אל תכתבו לי יותר",
])
def test_stop_overrides_positive(body):
    assert classify_verified_reply(body)["disposition"]=="opt_out"


def test_actual_document_bytes_verified_vs_report_and_hash_mismatch():
    doc=sp.normalize_signed_document({"type":"document","document":DOC})
    assert doc and doc["sha256"]==hashlib.sha256(BODY).hexdigest()
    assert verified_document(doc,PHONE,"fixture-token")["byte_count"]==len(BODY)
    assert verified_document(doc,PHONE,"fixture-token",chunks=[b"bad"]) is None
    assert verified_document(doc,PHONE,"fixture-token",host="not-meta.example") is None
    from services.integrations.verified_lead_intake import classify_reply_evidence
    receipt={"verified":True,"body":"מצורף מפרט","document":doc}
    assert classify_reply_evidence(receipt)["disposition"]=="spec_reported"
    assert classify_reply_evidence({**receipt,"verified_document":{"sha256":"0"*64,"media_id":doc["id"],"byte_count":1}})["disposition"]=="spec_reported"


def test_meeting_acceptance_requires_exact_pair_and_date():
    day=(dt.datetime.now(sp.IL).date()+dt.timedelta(days=2)).isoformat()
    accepted="אני מאשר פגישה בתאריך "+day+" בשעה 13:00"
    proposal="מציע פגישה בתאריך "+day+" בשעה 13:00"
    stamp=int(time.time())
    assert sp.agreed_meeting(accepted,proposal,received_at=stamp,proposal_at=stamp-1)
    for bad in ("אפשר לתאם פגישה בתאריך "+day+" בשעה 13:00", accepted+" אולי", accepted.replace("13:00","14:00")):
        assert sp.agreed_meeting(bad,proposal,received_at=stamp,proposal_at=stamp-1) is None
    assert sp.agreed_meeting(accepted,proposal.replace("מציע","מציע לבטל"),received_at=stamp,proposal_at=stamp-1) is None


def test_stage2_followup_send_requires_both_activation_gates(monkeypatch):
    monkeypatch.setenv("ASHBEL_CANONICAL_WHATSAPP_SEND_ENABLED","true")
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_ENABLED","true")
    for flag in ("ASHBEL_PHASE1_BUSINESS_ACCEPTED","ASHBEL_PHASE2_OUTREACH_ENABLED"):
        monkeypatch.delenv(flag,raising=False)
        result=canonical_whatsapp_intake({"action":"send","confirm_send":True,"confirm_customer_consent":True,"reviewed":True},
                                        reply=True,send=True)
        assert result["reason"]=="phase2_transport_not_activated"


def test_inactive_stage2_reconciliation_never_reads_or_writes_crm(monkeypatch):
    monkeypatch.setenv("ASHBEL_CANONICAL_WHATSAPP_SEND_ENABLED","true")
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_ENABLED","true")
    monkeypatch.setenv("ASHBEL_PHASE2_OUTREACH_ENABLED","true")
    monkeypatch.delenv("ASHBEL_PHASE1_BUSINESS_ACCEPTED",raising=False)
    result=canonical_whatsapp_intake({"action":"reconcile","approval_id":"fixture","reviewed":True},
                                    first_contact=True,first_contact_reconcile=True)
    assert result["reason"]=="phase2_transport_not_activated"
    assert result["crm_written"] is False and result["sent_outreach"] is False
    monkeypatch.setenv("ASHBEL_PHASE1_BUSINESS_ACCEPTED","true")
    monkeypatch.delenv("ASHBEL_PHASE2_OUTREACH_ENABLED",raising=False)
    result=canonical_whatsapp_intake({"action":"reconcile","approval_id":"fixture","reviewed":True},
                                    first_contact=True,first_contact_reconcile=True)
    assert result["reason"]=="phase2_transport_not_activated"
    assert result["crm_written"] is False and result["sent_outreach"] is False
    result=canonical_whatsapp_intake({"action":"reconcile","approval_id":"fixture","reviewed":True},
                                    reply=True,send=True)
    assert result["reason"]=="phase2_transport_not_activated"
    assert result["crm_written"] is False and result["sent_outreach"] is False


def test_generic_approval_cannot_mint_exact_calendar_review():
    from services.storage.repositories.approval_repo import ApprovalRepository
    with pytest.raises(ValueError):
        ApprovalRepository().create("canonical_agreed_meeting_calendar",{},2,requested_by="owner")


def test_existing_followup_sweep_reconciles_signed_reply_once(pipeline):
    initial,webhook,read_receipt,app=pipeline
    data,lead,rows,packet,status,review,post=initial("private_homes","נשמח לקבל מפרט לפרויקט")
    assert webhook(body="שלחו לי את המפרט",stamp=int(time.time())+1).status_code==200
    context={"health":"read_ok","source_freshness":"verified_same_version","snapshot_sha256":"fixture",
             "prospect_records":[{"id":lead[12],"reply_receipts":[],"source_history":lead[11]}]}
    def process(payload,**kwargs):
        assert payload["provider_message_id"]==REPLY and payload["lead_id"]==lead[12] and kwargs=={"reply":True}
        _,_,event,_,_=review()
        return event
    processor=Mock(side_effect=process)
    first=sp.reconcile_pending_stage2_replies(context,process=processor)
    assert first["status"]=="verified" and first["reviewed"]==1 and first["crm_write_attempted"]
    assert sp.reconcile_pending_stage2_replies(context,process=processor)["attempted"]==0
    processor.assert_called_once()
    post.assert_called_once()


def _owner_context(lead, *, day=None):
    day=day or dt.datetime.now(sp.IL).date().isoformat()
    note=lead[11]
    import re
    return {"health":"read_ok","source_freshness":"verified_same_version","snapshot_sha256":"fixture",
        "spreadsheet_id":"fixture-workbook","as_of_date_il":day,
        "prospect_records":[{"id":lead[12],"name":lead[7],"range":"'לידים'!A2:AE2","status":lead[1],
            "contact_permission":"לא לפנות עד בדיקת בעלים" if contact_suppressed(note) else "הסכמה מפורשת מתועדת",
            "source_verification_status":"מאומת","source_history":note,
            "reply_receipts":re.findall(r"\[ashbel-wa-reply:[a-f0-9]{64}\]",note)}]}


def test_owner_next_day_no_response_is_one_internal_due_task_not_refusal_or_fresh_lead(pipeline):
    from services.business_events.stage2_owner_tasks import stage2_owner_task_projection
    from services.business_events.owner_decisions import owner_tasks
    initial,_,_,_=pipeline
    data,lead,_,packet,status,_,post=initial("private_homes","נשמח לקבל מפרט")
    clock=lambda:time.time()+4*86400
    day=dt.datetime.fromtimestamp(clock(),sp.IL).date().isoformat()
    ctx=_owner_context(lead,day=day)
    ctx["lead_followups"]=[{"lead_id":lead[12],"subject":lead[7],"action":"לחייג ללקוח","due_date":day,"status":"מעקב",
        "disposition":"actionable","owner":"owner","evidence":{"snapshot_sha256":"fixture","range":"'לידים'!A2:AE2"}}]
    ctx["actions"]=[{"subject":lead[7],"action":"לחייג ללקוח","due_date":day,"status":"מעקב","kind":"customer",
        "disposition":"actionable","owner":"owner","evidence":{"snapshot_sha256":"fixture","range":"'תור עבודה'!A2:H2",
            "source_reference":"'לידים'!A2"}}]
    stage1=[{"ref":"phase1-task","opportunity_id":packet["phase1_binding"]["opportunity_id"],"due_date":day,
        "subject":"stale prospecting","next_action":"research"}]
    projection=stage2_owner_task_projection(ctx,clock=clock)
    assert projection["status"]=="read_ok" and len(projection["items"])==1
    task=projection["items"][0]
    assert task["next_action_code"]=="review_no_response_hold" and task["reply_disposition"]=="no_response_recorded"
    assert task["due_date"]==sp.action_deadline(status["delivery_timestamp"],days=sp.FOLLOWUP_DAYS)
    assert task["owner_code"]=="sales" and task["delivery_verified"] and not task["outreach_authorized"]
    groups=owner_tasks(ctx,outstanding=stage1,stage2=projection["items"])
    assert len(groups["overdue"])==1 and sum(map(len,groups.values()))==1
    assert groups["overdue"][0]["ref"]==task["ref"]
    # Reopening the next day cannot reset the original due or create another task.
    later=stage2_owner_task_projection(ctx,clock=lambda:clock()+86400)
    assert later["items"][0]["ref"]==task["ref"] and later["items"][0]["due_date"]==task["due_date"]
    post.assert_called_once()


def test_owner_tasks_keep_signed_refusal_over_later_positive_or_duplicate_crm_followup(pipeline):
    from services.business_events.stage2_owner_tasks import stage2_owner_task_projection
    from services.business_events.owner_decisions import owner_tasks
    initial,webhook,_,_=pipeline
    _,lead,_,packet,status,review,post=initial("referral_partners","נשמח לקבל פרטים")
    stamp=int(status["accepted_timestamp"])+1
    assert webhook(body="לא מעוניין כרגע",stamp=stamp).status_code==200
    _,_,_,_,context=review()
    assert webhook(ref="wamid.later-positive",body="אני מעוניין",stamp=stamp+1).status_code==200
    ctx={**context,**_owner_context(lead)}
    ctx["lead_followups"]=[{"lead_id":lead[12],"subject":lead[7],"action":"לחייג שוב","due_date":ctx["as_of_date_il"],
        "status":"מעקב","disposition":"actionable","evidence":{"range":"'לידים'!A2:AE2","snapshot_sha256":"fixture"}}]
    ctx["actions"]=[]
    report=stage2_owner_task_projection(ctx)
    assert report["status"]=="read_ok"
    item=report["items"][0]
    assert item["reply_disposition"]=="refused" and item["next_action_code"]=="record_refusal_review"
    assert not item["outreach_authorized"] and item["canonical_reply_review_verified"]
    groups=owner_tasks(ctx,stage2=report["items"])
    assert sum(map(len,groups.values()))==1
    assert not any("לחייג שוב" in task["next_action"] for group in groups.values() for task in group)
    post.assert_called_once()


def test_owner_tasks_unknown_delivery_never_becomes_no_response_or_success(pipeline):
    from services.business_events.stage2_owner_tasks import stage2_owner_task_projection
    initial,_,_,_=pipeline
    _,lead,_,packet,status,_,post=initial("residential_buildings","נשמח לקבל מפרט")
    # Simulate legacy/tampered status with no matching signed provider evidence.
    with db.get_session() as session:
        row=session.get(MessageModel,status["message_record_id"])
        metadata=json.loads(row.raw_payload); metadata.pop("signed_provider_status")
        row.raw_payload=json.dumps(metadata)
    report=stage2_owner_task_projection(_owner_context(lead),clock=lambda:time.time()+4*86400)
    item=report["items"][0]
    assert not item["delivery_verified"] and item["next_action_code"]=="verify_provider_status"
    assert item["reply_disposition"]!="no_response_recorded" and not item["outreach_authorized"]
    assert item["due_date"]==sp.action_deadline(status["accepted_timestamp"])
    post.assert_called_once()


def test_signed_followup_delivery_readback_and_new_cycle_never_resuggests_prior_reply(pipeline):
    from services.business_events.stage2_owner_tasks import stage2_owner_task_projection
    initial,webhook,_,_=pipeline
    _,lead,rows,packet,status,review,first_post=initial("private_homes","נשמח לקבל מפרט")
    stamp=int(status["accepted_timestamp"])+1
    assert webhook(body="אני מעוניין",stamp=stamp).status_code==200
    receipt,_,registered,_,_=review()
    event=rt.get_event(registered["review_event_id"])
    details=prepare_reply_approval(receipt,lead[12],"תודה, נשמח לקבל מפרט",rows,event)["details"]
    repo=ApprovalRepository()
    approval=repo.create_canonical_reply_draft(details)
    assert repo.resolve(approval.id,"approved",resolved_by="owner")
    request={"approval_id":approval.id,"action":"send","confirm_send":True,"confirm_customer_consent":True,
        "draft_sha256":details["draft_sha256"]}
    ref="wamid.synthetic-followup"
    def send(*_):
        # Early, signed callback is retained only after the matching provider ID.
        assert webhook(ref=ref,status="delivered").status_code==200
        return ref
    # In the isolated fixture the signed inbound timestamp can be one second
    # ahead of wall clock. Ensure the outgoing response occurs after it.
    time.sleep(max(0,stamp-time.time()+0.05))
    post=Mock(side_effect=send)
    result=execute_verified_reply(request,receipt,rows,event,PHONE,post)
    assert result["delivery_verified"] and result["provider_message_id"]==ref
    replay=execute_verified_reply({**request,"action":"reconcile"},receipt,rows,event,PHONE,post)
    assert replay==result
    assert webhook(ref=ref,status="read").status_code==200
    assert execute_verified_reply({**request,"action":"reconcile"},receipt,rows,event,PHONE,post)["provider_status"]=="read"
    current=tr.read_transport_status(packet["draft_approval_id"])
    assert current["latest_followup_delivery_verified"]
    assert current["reply_disposition"]=="awaiting_response"
    assert "draft_suggestion" not in current and "inbound_provider_message_id" not in current
    projection=stage2_owner_task_projection(_owner_context(lead),clock=lambda:time.time()+4*86400)
    item=projection["items"][0]
    assert item["next_action_code"]=="review_no_response_hold"
    assert item["due_date"]==sp.action_deadline(result["delivery_timestamp"],days=sp.FOLLOWUP_DAYS)
    assert not item["outreach_authorized"]
    post.assert_called_once(); first_post.assert_called_once()
