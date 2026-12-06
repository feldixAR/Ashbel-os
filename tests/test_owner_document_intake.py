"""Read-only owner Telegram document transport: no real sends or customer data."""
from unittest.mock import Mock

import pytest
from flask import Flask

from api.middleware import ok
from api.routes import telegram
from memory.memory_store import MemoryStore
from services import telegram_owner


def _doc(name="מפרט.txt", data=b"7000 1200x1400", caption="בדוק מפרט"):
    return {"file_name": name, "file_id": "safe-file-id", "file_size": len(data)}


def test_owner_document_text_extraction_is_local_and_not_a_lead_import(monkeypatch):
    content = "7000 מונובלוק בידודית 1200x1400 פתח 1".encode("utf-8")
    monkeypatch.setattr(telegram_owner, "_download_owner_document",
                        lambda fid, size: content)
    result = telegram_owner.owner_document_as_text(_doc(data=content), "תמחר בזהירות")
    assert "תמחר בזהירות" in result
    assert "1200x1400" in result
    assert "טקסט שחולץ מקומית" in result
    assert "אין לבצע ממנו כתיבת CRM" in result


def test_owner_document_large_and_unreadable_fail_before_price(monkeypatch):
    download = Mock(side_effect=AssertionError("must not download too-large docs"))
    monkeypatch.setattr(telegram_owner, "_download_owner_document", download)
    with pytest.raises(ValueError, match="5MB"):
        telegram_owner.owner_document_as_text(
            {"file_name": "plan.pdf", "file_size": 6 * 1024 * 1024,
             "file_id": "safe-file-id"})
    download.assert_not_called()

    from skills import document_intelligence
    parsed = document_intelligence.ParsedDocument(
        file_name="plan.pdf", format="pdf", row_count=0, records=[],
        raw_tables=[], text_blocks=[])
    monkeypatch.setattr(telegram_owner, "_download_owner_document", lambda *a: b"PDF")
    monkeypatch.setattr(document_intelligence, "parse_document", lambda *a: parsed)
    with pytest.raises(ValueError, match="בדיקה חזותית"):
        telegram_owner.owner_document_as_text(_doc("plan.pdf", b"PDF"))


def test_long_document_is_not_silently_priced_from_first_lines(monkeypatch):
    content = ("חלון 1200x1400\n" * 200).encode("utf-8")
    monkeypatch.setattr(telegram_owner, "_download_owner_document", lambda *a: content)
    with pytest.raises(ValueError, match="לא נוצר תמחור חלקי"):
        telegram_owner.owner_document_as_text(_doc(data=content))
    # A malicious caption should also be bounded.
    with pytest.raises(ValueError, match="לקצר"):
        telegram_owner.owner_document_as_text(_doc(data=content), "x" * 231)


def test_telegram_document_enters_same_owner_chat_without_automatic_write(monkeypatch):
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_TELEGRAM_CEO_CHAT_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "TEST_BOT_TOKEN")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    state = {}
    monkeypatch.setattr(MemoryStore, "read", lambda *args, **kw: dict(state))
    monkeypatch.setattr(MemoryStore, "write", lambda _ns, _key, value, updated_by: state.update(value))
    monkeypatch.setattr(telegram_owner, "owner_document_as_text",
                        lambda doc, caption: f"מסמך לבדיקה: 7000 מונובלוק בידודית 1200x1400. {caption}")
    reply = Mock(return_value=73)
    monkeypatch.setattr(telegram_owner, "reply", reply)
    from api.routes import owner_chat
    app = Flask("owner-document-acceptance")
    app.register_blueprint(telegram.bp, url_prefix="/api")
    with app.app_context():
        result = ok({"message": "המפרט התקבל לבדיקה. אין מחיר מאומת.",
                     "intent": "business_pricing", "pricing_status": "blocked"})
    ceo = Mock(return_value=(result, 200))
    monkeypatch.setattr(owner_chat, "respond", ceo)
    client = app.test_client()
    body = {"message": {
        "chat": {"id": 123, "type": "private"},
        "from": {"id": 123, "is_bot": False},
        "message_id": 18,
        "document": {"file_id": "safe-file-id", "file_name": "מפרט.txt", "file_size": 150},
        "caption": "בדוק"
    }}
    headers = {telegram_owner.SECRET_HEADER: telegram_owner.webhook_secret()}
    first = client.post(telegram_owner.WEBHOOK_PATH, json=body, headers=headers)
    assert first.status_code == 200
    assert ceo.call_count == 1
    assert ceo.call_args.args[1]["read_only_document"] is True
    assert ceo.call_args.args[1]["delivery_id"] == "telegram-owner-123-18"
    assert reply.call_count == 1
    duplicate = client.post(telegram_owner.WEBHOOK_PATH, json=body, headers=headers)
    assert duplicate.json["data"]["status"] == "duplicate"
    assert ceo.call_count == 1


def test_document_only_cannot_write_customer_crm(monkeypatch):
    from api.routes import owner_chat
    from api.routes import commands
    writer = Mock(side_effect=AssertionError("CRM must never be written from uploaded text"))
    monkeypatch.setattr(commands, "_record_owner_update", writer)
    fact = "דיווחתי שהלקוח אישר והתקשר"
    plan = {"intent": "update", "fact": fact}
    with Flask("owner-document-write-guard").app_context():
        result, status = owner_chat._execute_plan(
            plan, "owner_internal", {}, [{"subject": "לקוח",
            "history": "", "kind": "customer"}],
            {"subject": "לקוח", "history": "", "kind": "customer"},
            {"read_only_document": True}, fact)
    assert status == 403
    writer.assert_not_called()
