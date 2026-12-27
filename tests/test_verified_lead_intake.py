import datetime
import unittest
from services.integrations.verified_lead_intake import HEADERS, BUSINESS_PHONE, prepare, intake

class TestVerifiedLeadIntake(unittest.TestCase):
    def setUp(self):
        self.receipt={"id":"synthetic-message-1","sender":"972500000001",
                      "channel":"whatsapp","display_phone":BUSINESS_PHONE,"verified":True}
        self.candidate=prepare(self.receipt,"Synthetic Name","Synthetic City","בקשת מחיר",datetime.date(2026,12,27))
        self.rows=[list(HEADERS)]
        self.claimed=set()
        self.writes=0

    def claim(self,candidate):
        identity=candidate["identity"]
        if identity in self.claimed: return False
        self.claimed.add(identity)
        return True

    def append(self,row):
        self.writes+=1
        self.rows.append(list(row))

    def call(self,append=None):
        return intake(self.candidate,lambda:self.rows,append or self.append,self.claim)

    def test_append_readback_replay(self):
        result=self.call()
        self.assertEqual(result["status"],"verified")
        self.assertTrue(result["crm_written"])
        self.assertFalse(result["sent_outreach"])
        result=self.call()
        self.assertTrue(result["replayed"])
        self.assertEqual(self.writes,1)

    def test_ambiguous_transport_commit_recovered(self):
        def append(row):
            self.append(row)
            raise TimeoutError()
        self.assertEqual(self.call(append)["status"],"verified")
        self.assertTrue(self.call()["replayed"])
        self.assertEqual(self.writes,1)

    def test_no_repeat_on_uncertain_missing_row(self):
        def append(row):
            self.writes+=1
            raise TimeoutError()
        result=self.call(append)
        self.assertIsNone(result["crm_written"])
        self.assertEqual(self.call()["reason"],"claim_exists_no_verified_row")
        self.assertEqual(self.writes,1)

    def test_existing_name_city_or_phone_is_not_overwritten(self):
        row=list(self.candidate["row"])
        row[12]="existing-id"
        row[41]=""
        self.rows.append(row)
        self.assertEqual(self.call()["reason"],"existing_or_ambiguous_lead_requires_review")
        self.assertEqual(self.writes,0)
        self.assertFalse(self.claimed)

    def test_wrong_phone_and_unverified_receipt_rejected(self):
        for changes in ({"display_phone":"972500000000"},{"verified":False},{"sender":"invalid"}):
            with self.assertRaises(ValueError):
                prepare({**self.receipt,**changes},"Synthetic","City","Request",datetime.date(2026,12,27))

    def test_wrong_header_fail_closed(self):
        self.rows[0][41]="incorrect"
        self.assertEqual(self.call()["reason"],"crm_schema_unverified")
        self.assertEqual(self.writes,0)

if __name__=="__main__":
    unittest.main()
