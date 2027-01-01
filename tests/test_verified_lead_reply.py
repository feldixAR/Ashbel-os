import unittest
from services.integrations.verified_lead_intake import HEADERS, BUSINESS_PHONE, record_reply

class TestVerifiedLeadReply(unittest.TestCase):
    def setUp(self):
        self.receipt={"id":"synthetic-reply-1","sender":"972500000001","channel":"whatsapp",
                      "display_phone":BUSINESS_PHONE,"verified":True,"body":"Synthetic customer asks for plans"}
        self.rows=[list(HEADERS),[""]*len(HEADERS)]
        row=self.rows[1]
        row[1]="מעקב"; row[3]="שלד"; row[7]="Synthetic customer"; row[11]="Existing history"
        row[12]="BIL-TEST-001"; row[15]="0500000001"; row[22]="הצעה נשלחה"
        self.writes=0

    def replace(self,row,old,new,expected):
        self.assertEqual(self.rows[row-1],expected)
        self.assertEqual(self.rows[row-1][11],old)
        self.rows[row-1][11]=new
        self.writes+=1
        return True

    def call(self, **kwargs):
        return record_reply(kwargs.get("receipt",self.receipt),kwargs.get("lead_id","BIL-TEST-001"),
                            kwargs.get("summary","לקוח מבקש תכניות"),lambda:self.rows,
                            kwargs.get("replace",self.replace))

    def test_preserves_stage_and_all_other_cells_replay(self):
        before=list(self.rows[1])
        result=self.call()
        self.assertTrue(result["crm_written"]); self.assertFalse(result["sent_outreach"])
        self.assertEqual(self.rows[1][:11],before[:11])
        self.assertEqual(self.rows[1][12:],before[12:])
        self.assertTrue(self.rows[1][11].startswith(before[11]))
        self.assertTrue(self.call()["replayed"])
        self.assertEqual(self.writes,1)

    def test_ambiguous_phone_and_wrong_id_block(self):
        self.assertEqual(self.call(lead_id="BIL-WRONG-1")["status"],"blocked")
        other=list(self.rows[1]); other[12]="BIL-TEST-002"; self.rows.append(other)
        self.assertEqual(self.call()["reason"],"reply_lead_missing_or_ambiguous")
        self.assertEqual(self.writes,0)

    def test_lost_provider_response_recovers_by_readback(self):
        def lost(row,old,new,expected):
            self.replace(row,old,new,expected)
            raise TimeoutError()
        self.assertEqual(self.call(replace=lost)["status"],"verified")
        self.assertTrue(self.call()["replayed"])
        self.assertEqual(self.writes,1)

    def test_failed_write_not_claimed(self):
        result=self.call(replace=lambda *args:False)
        self.assertIsNone(result["crm_written"])
        self.assertEqual(self.writes,0)

    def test_conflicting_summary_and_foreign_scope(self):
        self.call()
        self.assertEqual(self.call(summary="different")["reason"],"reply_receipt_conflict")
        self.assertEqual(self.call(receipt={**self.receipt,"display_phone":"972500000000"})["status"],"blocked")
        self.assertEqual(self.writes,1)

    def test_other_row_with_same_receipt_blocks(self):
        self.call()
        self.rows[1][15]="0500000002"
        other=list(self.rows[1]); other[15]="0500000001"; other[11]="New history"; other[12]="BIL-TEST-002"
        self.rows.append(other)
        self.assertEqual(self.call(lead_id="BIL-TEST-002")["reason"],"reply_receipt_already_linked_elsewhere")
        self.assertEqual(self.writes,1)

    def test_blank_note_uses_same_identity_bound_write(self):
        self.rows[1][11]=""
        before=list(self.rows[1])
        result=self.call()
        self.assertEqual(result["status"],"verified")
        self.assertEqual(self.rows[1][:11],before[:11])
        self.assertEqual(self.rows[1][12:],before[12:])
        self.assertTrue(self.call()["replayed"])
        self.assertEqual(self.writes,1)

    def test_other_row_change_after_write_is_not_verified(self):
        def changed(row,old,new,expected):
            self.replace(row,old,new,expected)
            self.rows[row-1][3]="changed independently"
        result=self.call(replace=changed)
        self.assertIsNone(result["crm_written"])
        self.assertEqual(result["status"],"blocked")

    def test_draft_requires_audited_event_and_exact_current_recipient(self):
        from services.integrations.verified_lead_intake import prepare_reply_approval
        saved=self.call()
        event={"id":"synthetic-event","source":"canonical_whatsapp_reply","source_event_id":saved["marker"],
               "status":"analyzed","facts":{"lead_id":saved["lead_id"],"reply_marker":saved["marker"]},
               "output":{"external_execution":False,"independent_auditor":{"passed":True},
                         "ceo_decision":{"requires_owner_approval":True,"next_action":{"verified_reply_lead":{
                             "lead_id":saved["lead_id"],"receipt":saved["marker"]}}}}}
        draft=prepare_reply_approval(self.receipt,saved["lead_id"],"טיוטה לבדיקה",self.rows,event)
        self.assertEqual(draft["status"],"draft_ready")
        self.assertEqual(draft["details"]["phone"],self.receipt["sender"])
        self.assertEqual(draft["details"]["business_phone"],BUSINESS_PHONE)
        self.assertFalse(draft["sent_outreach"])
        self.assertEqual(prepare_reply_approval(self.receipt,saved["lead_id"],"text",self.rows,
                                               {**event,"status":"pending"})["status"],"blocked")
        self.rows[1][15]="0500000003"
        self.assertEqual(prepare_reply_approval(self.receipt,saved["lead_id"],"text",self.rows,event)["status"],"blocked")


class TestOutboundCRMNote(unittest.TestCase):
    setUp=TestVerifiedLeadReply.setUp
    replace=TestVerifiedLeadReply.replace
    call=TestVerifiedLeadReply.call

    def accepted(self):
        return {"status":"accepted","sent_outreach":True,"delivery_verified":False,
                "lead_id":"BIL-TEST-001","message_record_id":"11111111-1111-1111-1111-111111111111",
                "provider_message_id":"wamid.synthetic-outbound","draft_sha256":"a"*64,
                "crm_written":False}

    def test_only_accepted_provider_result_recorded_once_in_existing_note(self):
        from services.integrations.verified_lead_intake import record_accepted_reply
        self.call()
        before=list(self.rows[1])
        accepted=self.accepted()
        call=lambda result:record_accepted_reply(self.receipt,result,lambda:self.rows,self.replace)
        self.assertEqual(call({**accepted,"status":"outcome_unverified","sent_outreach":None})["crm_note_status"],"not_verified")
        self.assertEqual(self.writes,1)
        result=call(accepted)
        self.assertTrue(result["sent_outreach"])
        self.assertFalse(result["delivery_verified"])
        self.assertTrue(result["crm_written"])
        self.assertEqual(result["crm_note_status"],"verified")
        self.assertIn("Meta קיבלה",self.rows[1][11])
        self.assertEqual(self.rows[1][:11],before[:11])
        self.assertEqual(self.rows[1][12:],before[12:])
        self.assertEqual(call(accepted)["crm_note_status"],"verified")
        self.assertEqual(self.writes,2)

    def test_lost_note_response_readback_and_failed_note_preserve_provider_acceptance(self):
        from services.integrations.verified_lead_intake import record_accepted_reply
        self.call()
        result=record_accepted_reply(self.receipt,self.accepted(),lambda:self.rows,lambda *args:False)
        self.assertTrue(result["sent_outreach"])
        self.assertIsNone(result["crm_written"])
        self.assertEqual(result["crm_note_status"],"unverified")
        def lost(row,old,new,expected):
            self.replace(row,old,new,expected)
            raise TimeoutError()
        result=record_accepted_reply(self.receipt,self.accepted(),lambda:self.rows,lost)
        self.assertEqual(result["crm_note_status"],"verified")
        self.assertEqual(self.writes,2)


class TestApprovedReplyExecution(unittest.TestCase):
    def setUp(self):
        import hashlib
        import uuid
        from contextlib import contextmanager
        from unittest.mock import patch
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from services.storage.models.message import MessageModel
        from services.storage.models.approval import ApprovalModel
        from services.integrations.verified_lead_intake import prepare_reply_approval
        self.engine = create_engine("sqlite:///:memory:")
        self.addCleanup(self.engine.dispose)
        for model in (MessageModel, ApprovalModel):
            model.__table__.create(self.engine)
        self.message, self.approval_model = MessageModel, ApprovalModel
        Session = sessionmaker(bind=self.engine, expire_on_commit=False)
        @contextmanager
        def isolated():
            session = Session()
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()
        self.db = isolated
        patcher = patch("services.storage.db.get_session", new=isolated)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = 1780001000
        self.receipt = {"id":"synthetic-inbound","channel":"whatsapp","sender":"972500000001",
                        "display_phone":BUSINESS_PHONE,"verified":True,"provider_timestamp":self.now-60}
        marker = "[ashbel-wa-reply:"+hashlib.sha256(self.receipt["id"].encode()).hexdigest()+"]"
        row = [""]*len(HEADERS)
        row[1],row[7],row[11],row[12],row[15],row[38] = (
            "מעקב","Synthetic customer",marker,"SYNTHETIC-1","0500000001","נדרש אישור לפנייה")
        self.rows = [list(HEADERS),row]
        self.event = {"id":"synthetic-event","source":"canonical_whatsapp_reply","source_event_id":marker,
                      "status":"analyzed","facts":{"lead_id":row[12],"reply_marker":marker},
                      "output":{"external_execution":False,"independent_auditor":{"passed":True},
                                "ceo_decision":{"requires_owner_approval":True,"next_action":{
                                    "verified_reply_lead":{"lead_id":row[12],"receipt":marker}}}}}
        self.details = prepare_reply_approval(self.receipt,row[12],"טיוטה מדויקת",self.rows,self.event)["details"]
        self.approval_id = str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:canonical_reply_draft:"
                                     +self.event["id"]+":"+self.details["draft_sha256"]))
        with self.db() as session:
            session.add(ApprovalModel(id=self.approval_id, action="canonical_whatsapp_reply_draft",
                details=self.details,risk_level=2,requested_by="canonical_reply_review",status="approved",
                resolved_by="owner",resolved_at="2026-05-28T00:00:00Z"))
        self.data = {"approval_id":self.approval_id,"action":"send","confirm_send":True,
                     "confirm_customer_consent":True,"draft_sha256":self.details["draft_sha256"]}
        self.calls = []

    def send(self, recipient, body):
        # Provider boundary is synthetic; verify the durable claim exists before any POST.
        with self.db() as session:
            row = session.query(self.message).one()
            self.assertEqual(row.status,"send_claimed")
            self.assertEqual(row.body,body)
        self.calls.append((recipient,body))
        return "wamid.synthetic-outbound"

    def execute(self, *, data=None, receipt=None, send=None):
        from services.integrations.verified_lead_intake import execute_verified_reply
        return execute_verified_reply(data or self.data,receipt or self.receipt,self.rows,self.event,
                                     "12345678",send or self.send,now=lambda:self.now)

    def test_exact_confirmed_action_and_readback_single_attempt(self):
        result = self.execute()
        self.assertEqual(result["status"],"accepted")
        self.assertTrue(result["sent_outreach"])
        self.assertFalse(result["delivery_verified"])
        self.assertEqual(self.calls,[(self.details["phone"],self.details["draft_body"])])
        self.assertEqual(self.execute(),result)
        self.assertEqual(len(self.calls),1)
        with self.db() as session:
            row = session.query(self.message).one()
            row.status = "delivered"
        # A naked row status is not a signed delivery receipt.
        self.assertFalse(self.execute()["delivery_verified"])
        import json,time
        with self.db() as session:
            row=session.query(self.message).one()
            meta=json.loads(row.raw_payload)
            meta["signed_provider_status"]={"provider_message_id":row.provider_message_id,
                "recipient":"972500000002","phone_id":"12345678","status":"delivered",
                "provider_timestamp":int(time.time())}
            row.raw_payload=json.dumps(meta)
        self.assertFalse(self.execute()["delivery_verified"])
        with self.db() as session:
            row=session.query(self.message).one()
            meta=json.loads(row.raw_payload)
            meta["signed_provider_status"]["recipient"]=self.details["phone"]
            row.raw_payload=json.dumps(meta)
        self.assertTrue(self.execute()["delivery_verified"])
        self.assertEqual(len(self.calls),1)

    def test_uncertain_provider_response_never_retries(self):
        def lost(recipient,body):
            self.calls.append((recipient,body))
            raise TimeoutError()
        self.assertIsNone(self.execute(send=lost)["sent_outreach"])
        self.assertEqual(self.execute()["status"],"outcome_unverified")
        self.assertEqual(len(self.calls),1)

    def test_missing_confirmation_expired_or_future_timestamp_no_claim(self):
        for data in ({**self.data,"confirm_send":False},{**self.data,"confirm_customer_consent":False},
                     {**self.data,"draft_sha256":"0"*64}):
            self.assertEqual(self.execute(data=data)["status"],"blocked")
        for stamp in (None,self.now+1,self.now-86400):
            self.assertEqual(self.execute(receipt={**self.receipt,"provider_timestamp":stamp})["status"],"blocked")
        self.assertEqual(self.calls,[])
        with self.db() as session:
            self.assertEqual(session.query(self.message).count(),0)

    def test_changed_recipient_permission_or_pending_approval_fails_closed(self):
        self.rows[1][15]="0500000002"
        self.assertEqual(self.execute()["status"],"blocked")
        self.rows[1][15]="0500000001"
        self.rows[1][38]="אסור לפנות"
        self.assertEqual(self.execute()["status"],"blocked")
        self.rows[1][38]="נדרש אישור לפנייה"
        with self.db() as session:
            session.get(self.approval_model,self.approval_id).status="pending"
        self.assertEqual(self.execute()["status"],"blocked")
        self.assertEqual(self.calls,[])

    def test_later_signed_refusal_blocks_previously_approved_reply_before_post(self):
        import json, uuid
        provider_id="wamid.fixture-later-stop"
        ident=str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:whatsapp:inbound:"+provider_id))
        with self.db() as session:
            session.add(self.message(id=ident,lead_id="",channel="whatsapp",direction="inbound",
                body="אם אפשר, אל תפנו אליי יותר",status="received",provider_message_id=provider_id,
                raw_payload=json.dumps({"sender":self.receipt["sender"],"phone_id":"12345678",
                    "display_phone":BUSINESS_PHONE,"provider_timestamp":self.now-1})))
        result=self.execute()
        self.assertEqual(result["reason"],"later_signed_contact_stop_or_history_unverified")
        self.assertEqual(self.calls,[])

    def test_default_off_before_any_source_or_external_io(self):
        from unittest.mock import patch
        from services.integrations.verified_lead_intake import canonical_whatsapp_intake
        with patch.dict("os.environ",{"ASHBEL_CANONICAL_WHATSAPP_SEND_ENABLED":""}):
            self.assertEqual(canonical_whatsapp_intake({**self.data,"reviewed":True},reply=True,send=True)["reason"],
                             "canonical_send_disabled_or_confirmation_required")

    def test_reconcile_has_no_send_path_and_reuses_metadata_after_crm_readback(self):
        import json
        reconciliation={**self.data,"action":"reconcile"}
        self.assertEqual(self.execute(data=reconciliation)["reason"],"no_existing_outbound_receipt_to_reconcile")
        self.assertEqual(self.calls,[])
        result=self.execute()
        with self.db() as session:
            row=session.query(self.message).one()
            meta=json.loads(row.raw_payload)
            meta.update(crm_note_status="verified",crm_note_marker="[fixture-proof]")
            row.raw_payload=json.dumps(meta)
        # Reconciliation is still read-only with respect to Meta even when the
        # original provider timestamp has now expired.
        self.now+=90000
        self.assertEqual(self.execute(data=reconciliation),result)
        self.assertEqual(len(self.calls),1)
