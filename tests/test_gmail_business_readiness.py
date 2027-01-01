import os
import unittest
from unittest.mock import MagicMock, patch
from services.integrations.gmail_listener import _review, scan_inbox, BUSINESS_ACCOUNT

class TestGmailBusinessReadiness(unittest.TestCase):
    def test_wrong_mailbox_blocks_before_messages(self):
        service=MagicMock()
        users=service.users.return_value
        users.getProfile.return_value.execute.return_value={"emailAddress":"other@example.com"}
        result=_review(service,20)
        self.assertEqual(result["reason"],"gmail_business_mailbox_mismatch")
        users.messages.assert_not_called()

    def test_verified_profile_only_returns_candidates(self):
        service=MagicMock()
        users=service.users.return_value
        users.getProfile.return_value.execute.return_value={"emailAddress":BUSINESS_ACCOUNT}
        messages=users.messages.return_value
        messages.list.return_value.execute.return_value={"messages":[{"id":"test1"}]}
        messages.get.return_value.execute.return_value={"id":"test1","snippet":"הצעת מחיר לחלון",
            "payload":{"headers":[{"name":"Subject","value":"Synthetic"}]}}
        result=_review(service,20)
        self.assertEqual(result["candidate_message_ids"],["test1"])
        self.assertEqual(result["leads_created"],0)
        self.assertFalse(result["crm_written"])
        self.assertFalse(result["sent_outreach"])
        messages.send.assert_not_called()
        messages.modify.assert_not_called()

    def test_no_authorization_or_wrong_credential_type(self):
        with patch.dict(os.environ,{"GMAIL_CREDENTIALS_JSON":""}):
            self.assertEqual(scan_inbox()["reason"],"gmail_server_authorization_unavailable")
        with patch.dict(os.environ,{"GMAIL_CREDENTIALS_JSON":'{"type":"service_account"}'}):
            self.assertEqual(scan_inbox()["reason"],"gmail_existing_user_oauth_required")

    def test_exact_inbound_message_only(self):
        from services.integrations.gmail_listener import _message_receipt
        service=MagicMock()
        users=service.users.return_value
        users.getProfile.return_value.execute.return_value={"emailAddress":BUSINESS_ACCOUNT}
        messages=users.messages.return_value
        msg={"id":"test1","labelIds":["INBOX"],"snippet":"בקשת מחיר 050-000-0001",
             "payload":{"headers":[{"name":"From","value":"Synthetic <test@example.com>"}]}}
        messages.get.return_value.execute.return_value=msg
        result=_message_receipt(service,"test1")
        self.assertEqual(result["status"],"verified")
        self.assertEqual(result["email"],"test@example.com")
        self.assertEqual(result["phone"],"972500000001")
        messages.send.assert_not_called()
        messages.modify.assert_not_called()
        msg["labelIds"]=["SENT"]
        self.assertEqual(_message_receipt(service,"test1")["reason"],"gmail_inbound_receipt_unverified")

    def test_wrong_profile_blocks_receipt_before_get(self):
        from services.integrations.gmail_listener import _message_receipt
        service=MagicMock()
        users=service.users.return_value
        users.getProfile.return_value.execute.return_value={"emailAddress":"other@example.com"}
        self.assertEqual(_message_receipt(service,"test1")["reason"],"gmail_business_mailbox_mismatch")
        users.messages.assert_not_called()
