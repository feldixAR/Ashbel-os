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
