from unittest.mock import Mock

import pytest
from flask import Flask

from api.middleware import ok
from api.routes import commands, telegram
from memory.memory_store import MemoryStore
from services import telegram_owner


@pytest.fixture
def webhook(monkeypatch):
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-only")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    app = Flask(__name__)
    app.register_blueprint(telegram.bp, url_prefix="/api")
    client = app.test_client()
    state = {}

    def read(namespace, key, default):
        return state.copy()

    def write(namespace, key, value, updated_by):
        state.update(value)
        for field in state.keys() - value.keys():
            del state[field]

    monkeypatch.setattr(MemoryStore, "read", read)
    monkeypatch.setattr(MemoryStore, "write", write)
    monkeypatch.setattr(telegram_owner, "reply", Mock(return_value=100))
    headers = {telegram_owner.SECRET_HEADER: telegram_owner.webhook_secret()}
    return client, headers, state


def message(text="מה המשימות שלי להיום?", message_id=1):
    return {"message": {"chat": {"id": 123, "type": "private"},
                        "from": {"id": 123, "is_bot": False},
                        "text": text, "message_id": message_id}}


def test_owner_review_and_replay(webhook, monkeypatch):
    client, headers, state = webhook
    engine = Mock(side_effect=lambda *args, **kwargs: ok({
        "message": "עדכון מאומת", "event_id": "event", "intent": "business_review",
        "context_event_id": "review",
    }))
    monkeypatch.setattr(commands, "_business_update", engine)
    assert client.post(telegram_owner.WEBHOOK_PATH, json=message(), headers=headers).status_code == 200
    assert client.post(telegram_owner.WEBHOOK_PATH, json=message(), headers=headers).json["data"]["status"] == "duplicate"
    assert client.post(telegram_owner.WEBHOOK_PATH, json=message("ומה עכשיו?", 2), headers=headers).status_code == 200
    assert engine.call_args.args == ("ומה עכשיו?", "review", None)
    assert engine.call_args.kwargs["source_ref"] == "ashbelos:owner-telegram"
    assert state["last_message_id"] == 2
    assert telegram_owner.reply.call_count == 2


def test_unauthorized_updates_do_not_reach_engine(webhook, monkeypatch):
    client, headers, _ = webhook
    engine = Mock()
    monkeypatch.setattr(commands, "_business_update", engine)
    assert client.post(telegram_owner.WEBHOOK_PATH, json=message()).status_code == 401
    assert client.post("/api/telegram/webhook", json=message(), headers=headers).status_code == 404
    data = message()
    data["message"]["chat"]["type"] = "group"
    assert client.post(telegram_owner.WEBHOOK_PATH, json=data, headers=headers).json["data"]["status"] == "ignored"
    data = message()
    data["message"]["from"]["id"] = 456
    assert client.post(telegram_owner.WEBHOOK_PATH, json=data, headers=headers).json["data"]["status"] == "ignored"
    engine.assert_not_called()
    telegram_owner.reply.assert_not_called()


def test_provider_failure_can_retry_same_delivery_id(webhook, monkeypatch):
    client, headers, state = webhook
    engine = Mock(side_effect=lambda *args, **kwargs: ok({
        "message": "נרשם", "event_id": "event", "intent": "business_update", "crm_cell": "F16",
    }))
    monkeypatch.setattr(commands, "_business_update", engine)
    telegram_owner.reply.side_effect = [None, 100]
    data = message("עדכון פנימי")
    assert client.post(telegram_owner.WEBHOOK_PATH, json=data, headers=headers).status_code == 503
    assert not state
    assert client.post(telegram_owner.WEBHOOK_PATH, json=data, headers=headers).status_code == 200
    assert engine.call_args_list[0].kwargs["delivery_id"] == engine.call_args_list[1].kwargs["delivery_id"]


def test_registration_preserves_other_webhook(webhook, monkeypatch):
    api = Mock(side_effect=[{"username": "testbot"}, {"id": 123, "type": "private"},
                           {"url": "https://other.example/telegram"}])
    monkeypatch.setattr(telegram_owner, "_api", api)
    with pytest.raises(ValueError, match="outside"):
        telegram_owner.register_webhook("app.example")
    assert [call.args[0] for call in api.call_args_list] == ["getMe", "getChat", "getWebhookInfo"]


@pytest.mark.parametrize("text", [
    "מה המשימות שלי היום",
    "מה המשימות שלי להיום?",
    "מה יש לי לעשות היום?",
    "מה כדאי לעשות היום?",
])
def test_daily_work_review_ignores_pending_project_clarification(webhook, monkeypatch, text):
    from services.business_events import runtime
    from services.integrations import business_source

    client, headers, state = webhook
    state["pending_message"] = "מה המשימות שלי היום"
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE", "owner_internal")
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_ENABLED", "false")
    monkeypatch.setattr(runtime, "enabled", lambda: True)
    context = {"health": "read_ok", "snapshot_sha256": "snapshot", "actions": []}
    monkeypatch.setattr(business_source, "load_business_context", lambda: context)

    review = Mock(side_effect=lambda *args: ok({
        "message": "המשימה הראשונה מתור העבודה",
        "event_id": "review-event",
        "intent": "business_review",
    }))
    monkeypatch.setattr(commands, "_business_review", review)

    response = client.post(telegram_owner.WEBHOOK_PATH, json=message(text), headers=headers)
    assert response.status_code == 200
    review.assert_called_once_with(runtime, "owner_internal", context, None, "portfolio", "ashbelos:owner-telegram")
    telegram_owner.reply.assert_called_once_with(123, 1, "המשימה הראשונה מתור העבודה")
    assert "pending_message" not in state


def test_chat_keeps_project_writes_only_owner_reports_and_reuses_draft(webhook, monkeypatch):
    from api.routes import owner_chat

    client, headers, state = webhook
    monkeypatch.setenv("ASHBEL_TELEGRAM_CEO_CHAT_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE", "owner_internal")
    monkeypatch.setattr(owner_chat.runtime, "enabled", lambda: True)
    item = {
        "subject": "זוג סינתטי · דוגמה",
        "kind": "customer", "disposition": "actionable", "blocked_reasons": [],
        "due_date": "2026-11-19", "owner": "רכז מכירות",
        "status": "ממתינים לבחירת פרופילים",
        "action": "לבדוק את בחירת הפרופילים. " + ("פרט משני " * 60),
        "history": "",
    }
    context = {"health": "read_ok", "actions": [item], "decisions": [], "capacity_state": "confirmed"}
    monkeypatch.setattr(owner_chat, "load_business_context", lambda: context)
    review = Mock(return_value={"intent": "business_review", "event_id": "review"})
    monkeypatch.setattr(owner_chat, "_review", review)

    def write(runtime, source, ctx, target, text, ref, delivery_id=None):
        assert delivery_id == "telegram-owner-123-3"
        target["history"] += "\nעדכון בעלים: " + text + " | החלטת מנכ״ל: בדיקה"
        return ok({"intent": "business_update", "event_id": "write", "crm_cell": "F4"})

    writer = Mock(side_effect=write)
    monkeypatch.setattr(owner_chat, "_record_owner_update", writer)
    model = Mock(side_effect=[
        {"intent": "tasks"},
        {"intent": "project"},
        {"intent": "update", "fact": "החלון העליון חשמלי"},
        {"intent": "update", "fact": "החלון העליון חשמלי"},
        {"intent": "draft", "answer": "שלום, אשמח לעדכון על בחירת הפרופילים."},
        {"intent": "revision", "answer": "היי, יש עדכון על הפרופילים?"},
        {"intent": "external_action"},
    ])
    monkeypatch.setattr(owner_chat, "_model_answer", model)

    messages = [
        "מה המשימות שלי היום",
        "ומה עם זוג סינתטי?",
        "אמרתי לו כבר שהחלון העליון חשמלי",
        "אמרתי לו כבר שהחלון העליון חשמלי",
        "תכין לי הודעת WhatsApp קצרה",
        "תנסח את זה אחרת פחות רשמי",
        "שלח אותה",
    ]
    for index, text in enumerate(messages, 1):
        assert client.post(telegram_owner.WEBHOOK_PATH, json=message(text, index), headers=headers).status_code == 200
    replies = [call.args[2] for call in telegram_owner.reply.call_args_list]
    assert len(replies[0]) < 250
    assert "פרט משני" not in replies[0]
    assert "ממתינים לבחירת פרופילים" in replies[1]
    assert "נרשם ואומת" in replies[2]
    assert "כבר מופיע" in replies[3]
    assert "יש עדכון" in replies[5]
    assert "צריך אישור" in replies[6]
    assert model.call_args_list[5].args[1]["subject"] == item["subject"]
    writer.assert_called_once()
    assert writer.call_args.args[3] is item


def test_queue_conversation_handles_followups_and_semantic_routes(webhook, monkeypatch):
    from api.routes import owner_chat

    client, headers, state = webhook
    monkeypatch.setenv("ASHBEL_TELEGRAM_CEO_CHAT_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE", "owner_internal")
    monkeypatch.setattr(owner_chat.runtime, "enabled", lambda: True)
    task = {"kind": "customer", "disposition": "actionable", "blocked_reasons": [],
            "owner": "מכירות", "due_date": "2026-11-19", "status": "מוכן לקידום",
            "contact_permission":"הסכמה מתועדת", "evidence":{"range":"fixture", "snapshot_sha256":"fixture"}}
    tasks = [dict(task, subject=f"לקוח {n}", action="להכין אומדן") for n in range(1, 7)]
    tasks[2]["action"] = "לחייג ולאמת את הצורך"
    tasks[3]["action"] = "לא לחייג. שיחת מעקב רק אם המפרט יתקבל"
    tasks[5]["action"] = "להתקשר לתיאום ביקור"
    context = {"health": "read_ok", "actions": tasks, "decisions": [], "capacity_state": "confirmed"}
    monkeypatch.setattr(owner_chat, "load_business_context", lambda: context)
    monkeypatch.setattr(owner_chat, "_review", Mock(return_value={"intent": "business_review", "event_id": "review"}))
    writer = Mock()
    monkeypatch.setattr(owner_chat, "_record_owner_update", writer)
    model = Mock(side_effect=[{"intent": intent} for intent in ("tasks", "more", "more", "calls", "calls")])
    monkeypatch.setattr(owner_chat, "_model_answer", model)
    state["subject"] = "לקוח 3"

    messages = ["מה המשימות שלי היום?", "יש אבל עוד משימות", "יש עוד?",
                "מי השיחות הבאות", "איפה להרים את השפופרת קודם?"]
    for index, text in enumerate(messages, 1):
        assert client.post(telegram_owner.WEBHOOK_PATH, json=message(text, index), headers=headers).status_code == 200
    replies = [call.args[2] for call in telegram_owner.reply.call_args_list]
    assert "1. לקוח 1" in replies[0]
    assert "4. לקוח 4" in replies[1] and "1. לקוח 1" not in replies[1]
    assert "אין עוד משימות" in replies[2]
    assert replies[3] == replies[4]
    assert "לקוח 3" in replies[3] and "לקוח 6" in replies[3] and "לקוח 4" not in replies[3]
    assert model.call_args.args[0] == messages[-1]
    assert model.call_count == len(messages)
    writer.assert_not_called()


def test_conversation_provider_timeout_does_not_retry_or_switch_provider(monkeypatch):
    from api.routes import owner_chat
    from services.business_events import openai_responses

    class APITimeoutError(Exception):
        pass

    provider = Mock(side_effect=APITimeoutError())
    monkeypatch.setattr(openai_responses, "invoke_owner", provider)
    result = owner_chat._model_answer("איפה להרים את השפופרת?", {}, {"as_of_date_il": "2026-11-19"}, [], None)
    assert result is None
    provider.assert_called_once()
    assert provider.call_args.kwargs["output_schema"] == owner_chat._OWNER_PLAN_SCHEMA


def test_owner_dialogue_keeps_clarification_and_older_turn_after_retry(webhook, monkeypatch):
    from copy import deepcopy
    from api.middleware import _error
    from api.routes import owner_chat

    client, headers, state = webhook
    monkeypatch.setenv("ASHBEL_TELEGRAM_CEO_CHAT_ENABLED", "true")
    state.update(last_request="השווה שתי חלופות", last_answer="החלופה השנייה תלויה במדידה.")
    seen = []

    def respond(text, memory):
        seen.append(deepcopy(memory["turns"]))
        if text == "ואם נחכה?":
            return _error("לאיזו חלופה התכוונת?", 422)
        return ok({"intent": "business_answer", "message": "המדידה היא התנאי הבא."})

    monkeypatch.setattr(owner_chat, "respond", respond)
    telegram_owner.reply.side_effect = [None, 100, 101]
    payload = message("ואם נחכה?", 4)
    assert client.post(telegram_owner.WEBHOOK_PATH, json=payload, headers=headers).status_code == 503
    assert "turns" not in state
    client.post(telegram_owner.WEBHOOK_PATH, json=payload, headers=headers)
    client.post(telegram_owner.WEBHOOK_PATH, json=message("לשנייה", 5), headers=headers)
    assert seen[0] == seen[1]
    assert seen[2] == [seen[0][0], {"user": "ואם נחכה?", "assistant": "לאיזו חלופה התכוונת?"}]


def test_owner_compares_live_tool_results_and_exposes_a_failed_check(webhook, monkeypatch):
    import json

    from api.routes import owner_chat
    from services.business_events import openai_responses

    client, headers, state = webhook
    state["turns"] = [{"user": "יש לי שעה פנויה", "assistant": "נתעדף לפי מה שיכול להזיז עסקה."}]
    monkeypatch.setenv("ASHBEL_TELEGRAM_CEO_CHAT_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE", "owner_internal")
    monkeypatch.setattr(owner_chat.runtime, "enabled", lambda: True)
    rows = [
        {"subject": name, "kind": "customer", "disposition": "actionable", "blocked_reasons": [],
         "status": status, "action": "לברר את החסם", "due_date": None}
        for name, status in [("מעוז", "ממתין לבחירת פרופיל"), ("מנדל", "אפשר לבדוק פתחים")]
    ]
    monkeypatch.setattr(owner_chat, "load_business_context", lambda: {
        "health": "read_ok", "actions": rows, "decisions": [], "capacity_state": "confirmed",
    })
    review = Mock(side_effect=[{"intent": "business_review", "event_id": "review-1"}, None])
    monkeypatch.setattr(owner_chat, "_review", review)
    monkeypatch.setattr(owner_chat.runtime, "get_event", lambda event: {
        "output": {"departments": {"engineering": {"summary": "נדרשת בחירת פרופיל", "status": "missing_data"}}},
    })
    writeback = Mock(side_effect=AssertionError("Unexpected writeback"))
    monkeypatch.setattr(owner_chat, "_record_owner_update", writeback)

    def provider(system, prompt, *_args, **_kwargs):
        context = json.loads(prompt)
        assert "שעה פנויה" in context["recent_turns"][0]["user"]
        results = context["tool_results"]
        if results is None:
            return json.dumps({"intent": "investigate", "steps": [
                {"intent": "project", "subject": "מעוז", "departments": ["engineering", "auditor"]},
                {"intent": "project", "subject": "מנדל"},
            ]})
        assert "ממתין לבחירת פרופיל" in results[0]["detail"]
        assert results[0]["findings"]["engineering"]["status"] == "missing_data"
        assert results[1]["status"] == "unverified"
        return json.dumps({"intent": "answer", "answer": "במעוז בחירת הפרופיל היא התנאי. מצב מנדל טרם אומת."})

    monkeypatch.setattr(openai_responses, "invoke_owner", provider)
    response = client.post(telegram_owner.WEBHOOK_PATH,
                           json=message("בצע השוואה: איפה השעה הזאת תשבור את צוואר הבקבוק?"), headers=headers)
    assert response.status_code == 200
    assert review.call_args_list[0].kwargs["roles"] == ("engineering",)
    assert "מצב מנדל טרם אומת" in telegram_owner.reply.call_args.args[2]
    writeback.assert_not_called()


@pytest.mark.parametrize("verified", [True, False])
def test_owner_update_and_next_step_in_one_message(webhook, monkeypatch, verified):
    import json

    from api.middleware import _error
    from api.routes import owner_chat
    from services.business_events import openai_responses

    client, headers, state = webhook
    monkeypatch.setenv("ASHBEL_TELEGRAM_CEO_CHAT_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE", "owner_internal")
    monkeypatch.setattr(owner_chat.runtime, "enabled", lambda: True)
    row = {"subject": "מעוז", "kind": "customer", "disposition": "actionable", "blocked_reasons": [],
           "status": "ממתין לבחירת פרופיל", "action": "לברר מה נבחר", "due_date": None}
    monkeypatch.setattr(owner_chat, "load_business_context", lambda: {
        "health": "read_ok", "actions": [row], "decisions": [], "capacity_state": "confirmed",
    })
    fact = "מעוז בחרו פרופיל בלגי"
    synthesis = "תיאום נוסח קצר לאישור הפרופיל."
    monkeypatch.setattr(owner_chat.runtime, "get_event", lambda _: {})
    writer = Mock(side_effect=lambda *args, **kwargs: (
        ok({"intent": "business_update", "crm_cell": "F2", "event_id": "write"})
        if verified else _error("הקריאה החוזרת נכשלה", 409)
    ))
    monkeypatch.setattr(owner_chat, "_record_owner_update", writer)

    def provider(system, prompt, *_args, **_kwargs):
        evidence = json.loads(prompt)["tool_results"]
        if evidence is None:
            return json.dumps({"intent": "investigate", "steps": [
                {"intent": "update", "subject": "מעוז", "fact": fact},
                {"intent": "external_action"},
            ]})
        assert evidence[0]["status"] == ("verified" if verified else "unverified")
        assert evidence[1]["status"] == "unverified"
        assert "צריך אישור" in evidence[1]["detail"]
        return json.dumps({"intent": "answer", "answer": synthesis})

    monkeypatch.setattr(openai_responses, "invoke_owner", provider)
    payload = message(f"{fact}. תעד. מה כדאי לכתוב להם? שלח אם אפשר.")
    assert client.post(telegram_owner.WEBHOOK_PATH, json=payload, headers=headers).status_code == 200
    assert client.post(telegram_owner.WEBHOOK_PATH, json=payload, headers=headers).json["data"]["status"] == "duplicate"
    writer.assert_called_once()
    assert writer.call_args.args[3:5] == (row, fact)
    assert synthesis in telegram_owner.reply.call_args.args[2]


@pytest.mark.parametrize("eligible", [True, False])
def test_call_brief_uses_current_customer_followup_and_excludes_overdue_leads(webhook, monkeypatch, eligible):
    from api.routes import owner_chat

    client, headers, _ = webhook
    monkeypatch.setenv("ASHBEL_TELEGRAM_CEO_CHAT_ENABLED", "true")
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE", "owner_internal")
    monkeypatch.setattr(owner_chat.runtime, "enabled", lambda: True)
    today = "2026-11-22"
    due = {"subject": "הלקוח הנוכחי", "action": "לחייג ולבדוק אם יש תוכנית פתחים", "phone": "0501234567",
           "contact_permission": "הסכמה מתועדת", "contact_gate": "actionable",
           "evidence":{"range":"fixture", "snapshot_sha256":"fixture"},
           "due_date": today if eligible else "2026-11-12", "disposition": "actionable"}
    old = {**due, "subject": "ליד ישן", "due_date": "2026-11-10", "disposition": "needs_review"}
    monkeypatch.setattr(owner_chat, "load_business_context", lambda: {
        "health": "read_ok", "actions": [], "lead_followups": [old, due], "as_of_date_il": today,
        "decisions": [], "capacity_state": "confirmed",
    })
    monkeypatch.setattr(owner_chat, "_model_answer", lambda *args: {"intent": "call_brief"})
    assert client.post(telegram_owner.WEBHOOK_PATH, headers=headers, json=message(
        "תבחר מישהו אחד לחזור אליו ותכין פתיח קצר",
    )).status_code == 200
    reply = telegram_owner.reply.call_args.args[2]
    assert "ליד ישן" not in reply
    if eligible:
        assert "\n0501234567\n" in reply and "פתיחה מוצעת" in reply
    else:
        assert "לא מצאתי" in reply and "0501234567" not in reply


@pytest.mark.parametrize("pricing_status", ["blocked", "reference_only"])
def test_compound_pricing_preserves_tool_evidence_without_model_promotion(monkeypatch, pricing_status):
    from api.routes import owner_chat

    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE", "owner_internal")
    monkeypatch.setenv("ASHBEL_LIVE_SPEC_REQUIRED", "false")
    monkeypatch.setattr(owner_chat.runtime, "enabled", lambda: True)
    monkeypatch.setattr(owner_chat, "load_business_context", lambda: {
        "health": "read_ok", "actions": [], "decisions": [], "capacity_state": "confirmed",
    })
    model = Mock(return_value={"intent": "investigate", "steps": [
        {"intent": "pricing"}, {"intent": "tasks"},
    ]})
    monkeypatch.setattr(owner_chat, "_model_answer", model)
    pricing_detail = "מחיר חסר — אין הצעה" if pricing_status == "blocked" else "אומדן השוואה בלבד — אין הצעה"
    execute = Mock()
    monkeypatch.setattr(owner_chat, "_execute_plan", execute)
    with Flask(__name__).app_context():
        execute.side_effect = [
            ok({"message": pricing_detail, "pricing_status": pricing_status}),
            ok({"message": "בדיקת משימה פנימית"}),
        ]
        response, status = owner_chat.respond("קיבלתי מפרט חדש, תמחור ומה המשימות שלי?", {})
    assert status == 200
    assert response.get_json()["data"]["pricing_status"] == pricing_status
    assert pricing_detail in response.get_json()["data"]["message"]
    assert "בדיקת משימה פנימית" in response.get_json()["data"]["message"]
    assert model.call_count == 1
    assert execute.call_count == 2


def test_compound_pricing_cannot_omit_live_pricing_step(monkeypatch):
    from api.routes import owner_chat

    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE", "owner_internal")
    monkeypatch.setenv("ASHBEL_LIVE_SPEC_REQUIRED", "false")
    monkeypatch.setattr(owner_chat.runtime, "enabled", lambda: True)
    monkeypatch.setattr(owner_chat, "load_business_context", lambda: {
        "health": "read_ok", "actions": [], "decisions": [], "capacity_state": "confirmed",
    })
    monkeypatch.setattr(owner_chat, "_model_answer", Mock(return_value={
        "intent": "investigate", "steps": [{"intent": "tasks"}],
    }))
    execute = Mock()
    monkeypatch.setattr(owner_chat, "_execute_plan", execute)
    with Flask(__name__).app_context():
        response, status = owner_chat.respond("קיבלתי מפרט חדש, תמחור ומה המשימות שלי?", {})
    assert status == 200
    assert response.get_json()["data"]["pricing_status"] == "blocked"
    execute.assert_not_called()


def _owner_priority_fixture():
    before = {"subject": "לקוח בדיקה א", "kind": "customer", "disposition": "actionable",
              "action": "לבדוק את הצעת המחיר הקודמת", "due_date": "2026-11-19",
              "status": "ממתין", "blocked_reasons": []}
    after = {**before, "subject": "לקוח בדיקה ב", "action": "להכין מפרט עדכני"}
    base = {"health": "read_ok", "decisions": [], "capacity_state": "confirmed"}
    return {**base, "actions": [before]}, {**base, "actions": [after]}


@pytest.mark.parametrize("fresh_read", [True, False])
def test_ceo_reloads_priorities_after_verified_write(monkeypatch, fresh_read):
    from api.routes import owner_chat

    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE", "owner_internal")
    monkeypatch.setenv("ASHBEL_LIVE_SPEC_REQUIRED", "false")
    monkeypatch.setattr(owner_chat.runtime, "enabled", lambda: True)
    before, after = _owner_priority_fixture()
    read = Mock(side_effect=[before, after if fresh_read else {"health": "unavailable"}])
    monkeypatch.setattr(owner_chat, "load_business_context", read)
    model = Mock(side_effect=[
        {"intent": "investigate", "steps": [{"intent": "tasks"}, {"intent": "update"}]},
        {"intent": "answer", "answer": "לקוח בדיקה ב — להכין מפרט עדכני"},
    ])
    monkeypatch.setattr(owner_chat, "_model_answer", model)
    def execute(plan, source, context, items, item, state, message):
        if plan["intent"] == "update":
            assert context is before
            return ok({"message": "העדכון אומת", "crm_cell": "F2", "subject": "לקוח בדיקה א"})
        assert context is after
        assert items[0]["subject"] == "לקוח בדיקה ב"
        return ok({"message": "לקוח בדיקה ב"})
    runner = Mock(side_effect=execute)
    monkeypatch.setattr(owner_chat, "_execute_plan", runner)
    with Flask(__name__).app_context():
        response, status = owner_chat.respond("לקוח בדיקה א סגר, מה הבא?", {})
    data = response.get_json()["data"]
    assert status == 200
    assert data["crm_cell"] == "F2"
    assert read.call_count == 2
    assert runner.call_args_list[0].args[0]["intent"] == "update"
    if fresh_read:
        assert runner.call_count == 2
        assert model.call_args_list[1].args[2] is after
        assert "לקוח בדיקה ב" in data["message"]
    else:
        assert runner.call_count == model.call_count == 1
        assert data["priority_status"] == "blocked"
        assert "העדכון אומת" in data["message"]
        assert "לא נקבעה עדיפות חדשה" in data["message"]


def test_ceo_single_update_recomputes_priority_from_live_records(monkeypatch):
    from api.routes import owner_chat

    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE", "owner_internal")
    monkeypatch.setenv("ASHBEL_LIVE_SPEC_REQUIRED", "false")
    monkeypatch.setattr(owner_chat.runtime, "enabled", lambda: True)
    before, after = _owner_priority_fixture()
    read = Mock(side_effect=[before, after])
    monkeypatch.setattr(owner_chat, "load_business_context", read)
    monkeypatch.setattr(owner_chat, "_model_answer", Mock(return_value={"intent": "update"}))
    def execute(*args):
        return ok({"message": "העדכון אומת", "crm_cell": "F2", "subject": "לקוח בדיקה א"})
    monkeypatch.setattr(owner_chat, "_execute_plan", execute)
    with Flask(__name__).app_context():
        response, status = owner_chat.respond("לקוח בדיקה א סגר", {})
    data = response.get_json()["data"]
    assert status == 200
    assert data["priority_status"] == "recomputed"
    assert "לקוח בדיקה ב" in data["message"]
    assert "הצעת המחיר הקודמת" not in data["message"]
    assert read.call_count == 2

