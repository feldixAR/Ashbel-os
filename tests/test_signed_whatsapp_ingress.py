"""Signed WhatsApp ingress boundaries. Synthetic provider messages, no external IO."""
import hashlib
import hmac
import json
import os
import unittest
from contextlib import contextmanager
from unittest.mock import patch

SECRET = "synthetic-app-secret"
PHONE = "123456789"
VERIFY = "synthetic-verify-token"
DISPLAY = "+972 50-000-0000"
SENDER = "972500000000"
MID = "wamid.synthetic-inbound"
ENV = {"META_APP_SECRET": SECRET, "WA_PHONE_NUMBER_ID": PHONE,
       "WA_VERIFY_TOKEN": VERIFY, "WHATSAPP_PHONE_NUMBER_ID": "",
       "ASHBEL_WHATSAPP_EXPECTED_DISPLAY_PHONE": DISPLAY,
       "WEBHOOK_VERIFY_TOKEN": "", "OS_API_KEY": "synthetic-api-key"}


def payload(message=None, status=None, phone=PHONE, display_phone=DISPLAY):
    value = {"metadata": {"phone_number_id": phone, "display_phone_number": display_phone}, "messaging_product": "whatsapp"}
    if message is not None:
        value["messages"] = [{"from": SENDER, "id": MID, "timestamp": "1780000000",
                              "type": "text", "text": {"body": message}}]
    if status is not None:
        value["statuses"] = [{"recipient_id": SENDER, "id": "wamid.synthetic-outbound",
                              "status": status}]
    return {"object": "whatsapp_business_account",
            "entry": [{"id": "synthetic-business", "changes": [{"field": "messages", "value": value}]}]}


def signed(data):
    raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    return raw, "sha256=" + hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()


class TestSignedWhatsAppIngress(unittest.TestCase):
    def setUp(self):
        try:
            from flask import Flask
            from sqlalchemy import create_engine
            from sqlalchemy.orm import sessionmaker
        except ImportError:
            self.skipTest("Flask/SQLAlchemy not installed")
        from api.routes.webhooks import bp as signed_bp
        from api.routes.whatsapp import whatsapp_bp
        from services.storage.models.message import MessageModel

        self.engine = create_engine("sqlite:///:memory:")
        MessageModel.__table__.create(self.engine)
        Session = sessionmaker(bind=self.engine)

        @contextmanager
        def isolated_session():
            s = Session()
            try:
                yield s
                s.commit()
            except Exception:
                s.rollback()
                raise
            finally:
                s.close()

        self.db = isolated_session
        self.model = MessageModel
        for patcher in (
            patch.dict(os.environ, ENV, clear=False),
            patch("services.storage.db.get_session", new=isolated_session),
            patch("services.integrations.whatsapp_business.wa_business.mark_read",
                  side_effect=AssertionError("external mark-read prohibited")),
            patch("services.integrations.whatsapp_business.wa_business.send_text",
                  side_effect=AssertionError("external send prohibited")),
            patch("services.integrations.whatsapp_business.wa_business.send_template",
                  side_effect=AssertionError("external send prohibited")),
            patch("orchestration.orchestrator.orchestrator.handle_command",
                  side_effect=AssertionError("customer message must not be an owner command")),
        ):
            resource = patcher.start()
            self.addCleanup(patcher.stop)
            if hasattr(resource, "assert_not_called"):
                self.addCleanup(resource.assert_not_called)
        app = Flask(__name__)
        app.register_blueprint(signed_bp, url_prefix="/api")
        app.register_blueprint(whatsapp_bp, url_prefix="/api/whatsapp")
        self.client = app.test_client()
        self.addCleanup(self.engine.dispose)

    def post(self, data, endpoint="/api/webhooks/whatsapp", signature=None):
        raw, signature_value = signed(data)
        return self.client.post(endpoint, data=raw, content_type="application/json",
                                headers={"X-Hub-Signature-256": signature if signature is not None else signature_value})

    def test_no_secret_bad_signature_foreign_phone_no_receipt(self):
        with patch.dict(os.environ, {"META_APP_SECRET": ""}):
            self.assertEqual(self.post(payload("test")).status_code, 503)
        with patch.dict(os.environ, {"ASHBEL_WHATSAPP_EXPECTED_DISPLAY_PHONE": ""}):
            self.assertEqual(self.post(payload("test")).status_code, 503)
        self.assertEqual(self.post(payload("test"), signature="").status_code, 401)
        self.assertEqual(self.post(payload("test"), signature="sha256=" + "0" * 64).status_code, 401)
        self.assertEqual(self.post(payload("test", phone="999999999")).status_code, 400)
        self.assertEqual(self.post(payload("test", display_phone="+972 51-000-0000")).status_code, 400)
        with self.db() as session:
            self.assertEqual(session.query(self.model).count(), 0)

    def test_verify_challenge_and_status_no_secret_exposure(self):
        for endpoint in ("/api/webhooks/whatsapp", "/api/whatsapp/webhook"):
            params = {"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "123abc"}
            result = self.client.get(endpoint, query_string=params)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.data.decode(), "123abc")
            params["hub.verify_token"] = "bad"
            self.assertEqual(self.client.get(endpoint, query_string=params).status_code, 403)
            with patch.dict(os.environ, {"WA_VERIFY_TOKEN": "ashbel_webhook_token"}):
                params["hub.verify_token"] = "ashbel_webhook_token"
                self.assertEqual(self.client.get(endpoint, query_string=params).status_code, 403)
        status = self.client.get("/api/whatsapp/status")
        self.assertEqual(status.status_code, 401)
        status = self.client.get("/api/whatsapp/status", headers={"X-API-Key": "synthetic-api-key"})
        self.assertEqual(status.status_code, 200)
        self.assertNotIn(VERIFY, status.data.decode())
        self.assertNotIn(SECRET, status.data.decode())
        self.assertNotIn(PHONE, status.data.decode())
        self.assertNotIn(DISPLAY, status.data.decode())
        self.assertTrue(status.json["signed_ingress_configured"])

    def test_inbound_customer_text_is_receipt_only_and_idempotent(self):
        data = payload("synthetic customer request")
        for endpoint in ("/api/webhooks/whatsapp", "/api/whatsapp/webhook"):
            result = self.post(data, endpoint)
            self.assertEqual(result.status_code, 200)
            self.assertFalse(result.json["data"]["sent_outreach"])
            self.assertFalse(result.json["data"]["owner_command_executed"])
            self.assertFalse(result.json["data"]["crm_written"])
        with self.db() as session:
            rows = session.query(self.model).all()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].body, "synthetic customer request")
            self.assertEqual(rows[0].lead_id, "")
            self.assertEqual(json.loads(rows[0].raw_payload), {"sender": SENDER, "phone_id": PHONE, "display_phone": "972500000000", "provider_timestamp": 1780000000})
        result = self.post(payload("changed conflicting provider replay"))
        self.assertEqual(result.status_code, 503)
        with self.db() as session:
            self.assertEqual(session.query(self.model).count(), 1)

    def test_timestamp_replay_does_not_extend_window_or_promote_legacy_receipt(self):
        import uuid
        old_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "ashbel:whatsapp:inbound:" + MID))
        legacy = {"sender": SENDER, "phone_id": PHONE, "display_phone": "972500000000"}
        with self.db() as session:
            session.add(self.model(id=old_id, lead_id="", direction="inbound", channel="whatsapp",
                                   provider_message_id=MID, status="received", body="legacy",
                                   raw_payload=json.dumps(legacy)))
        self.assertEqual(self.post(payload("legacy")).status_code, 200)
        with self.db() as session:
            self.assertEqual(json.loads(session.get(self.model, old_id).raw_payload), legacy)
            session.delete(session.get(self.model, old_id))
        initial = payload("new")
        self.assertEqual(self.post(initial).status_code, 200)
        initial["entry"][0]["changes"][0]["value"]["messages"][0]["timestamp"] = "1780000060"
        self.assertEqual(self.post(initial).status_code, 503)
        with self.db() as session:
            self.assertEqual(json.loads(session.get(self.model, old_id).raw_payload)["provider_timestamp"], 1780000000)

    def test_provider_status_never_demotes_existing_outbound_receipt(self):
        with self.db() as session:
            session.add(self.model(id="fixture", lead_id="", direction="outbound", channel="whatsapp",
                                   provider_message_id="wamid.synthetic-outbound", status="sent"))
        for status in ("read", "delivered", "sent", "failed"):
            self.assertEqual(self.post(payload(status=status)).status_code, 200)
        with self.db() as session:
            row = session.get(self.model, "fixture")
            self.assertEqual(row.status, "read")
            self.assertTrue(row.read_at_il)

    def test_malformed_and_oversize_rejected(self):
        malformed = payload("sample")
        malformed["entry"][0]["changes"][0]["value"]["messages"][0]["id"] = ""
        self.assertEqual(self.post(malformed).status_code, 400)
        self.assertEqual(self.post(payload("x" * (300 * 1024))).status_code, 413)

