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

class TestGmailCanonicalIntake(unittest.TestCase):
    def candidate(self, **kwargs):
        from services.integrations.verified_lead_intake import prepare_gmail
        return prepare_gmail({"channel":"gmail","id":"synthetic-mail-1","account":"ashbeloffice@gmail.com",
                              "email":"test@example.com","verified":True,"phone":"972500000001",**kwargs},
                             "Synthetic Gmail","Synthetic City","בקשת מחיר",datetime.date(2026,12,27))

    def test_same_gmail_and_whatsapp_phone_never_create_two_rows(self):
        from services.integrations.verified_lead_intake import inspect
        first=TestVerifiedLeadIntake()
        first.setUp()
        first.rows.append(first.candidate["row"])
        result=inspect(first.rows,self.candidate())
        self.assertEqual(result["status"],"blocked")

    def test_email_only_and_replay(self):
        from services.integrations.verified_lead_intake import inspect
        candidate=self.candidate(phone="")
        rows=[list(HEADERS)]
        claims=set()
        def claim(c):
            identity=c["identity"]
            if identity in claims: return False
            claims.add(identity); return True
        result=intake(candidate,lambda:rows,lambda r:rows.append(r),claim)
        self.assertTrue(result["crm_written"])
        self.assertEqual(len(rows),2)
        self.assertTrue(intake(candidate,lambda:rows,lambda r:rows.append(r),claim)["replayed"])
        second=self.candidate(id="another-id",phone="")
        self.assertEqual(inspect(rows,second)["status"],"blocked")
        self.assertEqual(len(rows),2)

    def test_wrong_mailbox_rejected(self):
        with self.assertRaises(ValueError):
            self.candidate(account="other@example.com")


def test_first_contact_mock_target_approval_digest_and_duplicates():
    from services.integrations.verified_lead_intake import prepare_first_contact_preview
    row = [""] * len(HEADERS)
    row[7], row[12], row[15] = "Fixture only", "fixture-lead", "0500000001"
    rows = [list(HEADERS), row]
    data = {"lead_id": "fixture-lead", "recipient": "0500000001", "draft_body": "Fixture only",
            "template_name": "fixture_template", "template_language": "he"}
    preview = lambda data, existing=False: prepare_first_contact_preview(
        rows, data, phone_id="123456789", existing_outbound=lambda *args: existing)
    initial = preview(data)
    assert initial["status"] == "first_contact_preview_only" and not initial["can_send"]
    assert initial["approval_required"] and not initial["sent_outreach"]
    assert preview({**data, "approval_digest": initial["approval_digest"]})["exact_digest_matches"]
    assert preview({**data, "draft_body": "changed", "approval_digest": initial["approval_digest"]})["status"] == "blocked"
    assert preview({**data, "recipient": "0500000002"})["status"] == "blocked"
    assert preview(data, existing=True)["reason"] == "first_contact_already_attempted_or_followup_required"


class TestFirstContactDraftApproval(unittest.TestCase):
    def setUp(self):
        row = [""] * len(HEADERS)
        row[7], row[12], row[15] = "Fixture only", "fixture-lead", "0500000001"
        self.rows = [list(HEADERS), row]
        self.request = {"lead_id": "fixture-lead", "recipient": "0500000001",
                        "draft_body": "Fixture only", "template_name": "fixture_template",
                        "template_language": "he"}
        from services.integrations.verified_lead_intake import prepare_first_contact_preview
        preview = prepare_first_contact_preview(self.rows, self.request, phone_id="123456789",
                                               existing_outbound=lambda *args: False)
        self.request["approval_digest"] = preview["approval_digest"]
        self.request["confirm_first_contact_draft"] = True

    def approve(self, data=None, *, existing=False, record=None):
        from services.integrations.verified_lead_intake import approve_first_contact_draft
        return approve_first_contact_draft(self.rows, data or self.request, phone_id="123456789",
                                           existing_outbound=lambda *args: existing, record_approval=record)

    def test_exact_confirmation_is_draft_only(self):
        calls = []
        def record(details):
            calls.append(details)
            return "11111111-2222-3333-4444-555555555555"
        result = self.approve(record=record)
        self.assertEqual(result["status"], "first_contact_draft_approval_recorded")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["draft_body"], self.request["draft_body"])
        self.assertEqual(calls[0]["approval_digest"], self.request["approval_digest"])
        self.assertFalse(calls[0]["transport_authorized"])
        for flag in ("sent_outreach", "can_send", "transport_authorized", "crm_written"):
            self.assertFalse(result[flag])

    def test_wrong_target_digest_body_or_confirmation_never_recorded(self):
        def fail(*args):
            self.fail("approval recording must not run")
        for change in ({"confirm_first_contact_draft": False}, {"approval_digest": "wrong"},
                       {"recipient": "0500000002"}, {"draft_body": "changed"},
                       {"template_name": "changed"}, {"template_language": "en"}):
            self.assertEqual(self.approve({**self.request, **change}, record=fail)["status"], "blocked")
        self.assertEqual(self.approve(existing=True, record=fail)["status"], "blocked")
        self.rows[1][1] = "סגור"
        self.assertEqual(self.approve(record=fail)["status"], "blocked")

    def test_persistence_failure_does_not_claim_approval(self):
        def fail(*args):
            raise ValueError("simulated conflicting previous approval")
        self.assertEqual(self.approve(record=fail)["status"], "blocked")
        self.assertEqual(self.approve(record=lambda *args: None)["status"], "blocked")

    def test_existing_approval_repository_readback_and_dedup(self):
        # Isolated DB fixture: uses only the existing approval table and no
        # customer, CRM, provider, event or message service.
        from contextlib import contextmanager
        from unittest.mock import patch
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from services.storage.models.approval import ApprovalModel
        from services.storage.repositories.approval_repo import ApprovalRepository
        from services.integrations.verified_lead_intake import prepare_first_contact_preview
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        from services.storage.models.message import MessageModel
        ApprovalModel.__table__.create(engine)
        MessageModel.__table__.create(engine)
        Session = sessionmaker(bind=engine, expire_on_commit=False)

        @contextmanager
        def isolated():
            with Session() as session:
                try:
                    yield session
                    session.commit()
                except Exception:
                    session.rollback()
                    raise

        with patch("services.storage.repositories.approval_repo.get_session", isolated):
            repo = ApprovalRepository()
            first = self.approve(record=repo.record_canonical_first_contact_draft)
            again = self.approve(record=repo.record_canonical_first_contact_draft)
            self.assertEqual(first["status"], "first_contact_draft_approval_recorded")
            self.assertEqual(first["approval_id"], again["approval_id"])
            self.assertIsNone(repo.resolve(first["approval_id"], "approved"))
            with isolated() as session:
                row = session.query(ApprovalModel).one()
                self.assertEqual(row.action, "canonical_whatsapp_first_contact_draft")
                self.assertFalse(row.details["transport_authorized"])
                self.assertEqual(row.status, "approved")

            revised = {**self.request, "draft_body": "revised"}
            revised.pop("approval_digest")
            revised["approval_digest"] = prepare_first_contact_preview(
                self.rows, revised, phone_id="123456789",
                existing_outbound=lambda *args: False)["approval_digest"]
            self.assertEqual(self.approve(revised, record=repo.record_canonical_first_contact_draft)["status"],
                             "blocked")
            updated=self.approve(revised, record=lambda details: repo.record_canonical_first_contact_draft(
                details, supersedes_approval_id=first["approval_id"]))
            self.assertEqual(updated["status"], "first_contact_draft_approval_recorded")
            self.assertNotEqual(updated["approval_id"],first["approval_id"])
            self.assertEqual(self.approve(record=lambda details: repo.record_canonical_first_contact_draft(
                details,supersedes_approval_id=updated["approval_id"]))["status"], "blocked")
            with isolated() as session:
                self.assertEqual(session.query(ApprovalModel).count(), 2)
                old=session.get(ApprovalModel,first["approval_id"])
                self.assertEqual(old.details["draft_body"], "Fixture only")
                self.assertEqual(old.status,"superseded")
                self.assertEqual(session.get(ApprovalModel,updated["approval_id"]).status,"approved")
