"""Credential-free acceptance of the browser transport, real DB claims and CEO routing."""
from unittest.mock import Mock
import uuid

import pytest
from flask import Flask
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.routes import owner_web, owner_chat
from api.middleware import ok
from memory.memory_store import MemoryStore
from services.storage import db
from services.storage.models.memory import MemoryModel

BASE = "https://owner.test"
AUTH = {"X-API-Key": "isolated-test-only", "Origin": BASE}


@pytest.fixture
def app(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    MemoryModel.__table__.create(engine)
    monkeypatch.setattr(db, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    monkeypatch.setenv("OS_API_KEY", AUTH["X-API-Key"])
    app = Flask(__name__)
    app.register_blueprint(owner_web.bp, url_prefix="/api")
    yield app
    engine.dispose()


def login(client):
    r = client.post("/api/owner/session", base_url=BASE, headers=AUTH)
    assert r.status_code == 200
    cookie = r.headers["Set-Cookie"]
    assert "__Host-ashbel_owner=" in cookie and "Secure" in cookie and "HttpOnly" in cookie
    assert "SameSite=Strict" in cookie and "Path=/" in cookie and AUTH["X-API-Key"] not in cookie
    return {"X-Ashbel-CSRF": r.json["data"]["csrf"], "Origin": BASE}


def new(client, csrf):
    r = client.post("/api/owner/conversations", base_url=BASE, headers=csrf, json={})
    assert r.status_code == 201
    return r.json["data"]["conversation_id"]


def send(client, csrf, cid, text, rid=None, **extra):
    return client.post(f"/api/owner/conversations/{cid}/messages", base_url=BASE,
                       headers=csrf, json={"message": text, "request_id": rid or str(uuid.uuid4()), **extra})


def test_auth_csrf_isolation_rotation_and_logout(app, monkeypatch):
    one, two = app.test_client(), app.test_client()
    assert one.get("/api/owner/session", base_url=BASE).status_code == 401
    assert one.post("/api/owner/session", base_url=BASE, headers={"X-API-Key": "wrong"}).status_code == 401
    assert one.post("/api/owner/session", base_url=BASE,
                    headers={**AUTH, "Origin": "https://evil.test"}).status_code == 401
    csrf1 = login(one)
    csrf2 = login(two)
    cid = new(one, csrf1)
    assert one.post("/api/owner/conversations", base_url=BASE, json={}).status_code == 401
    assert one.post("/api/owner/conversations", base_url=BASE,
                    headers={**csrf1, "Origin": "https://evil.test"}, json={}).status_code == 401
    assert two.get(f"/api/owner/conversations/{cid}", base_url=BASE).status_code == 404
    engine = Mock()
    monkeypatch.setattr(owner_chat, "respond", engine)
    assert send(two, csrf2, cid, "לא נגיש").status_code == 404
    assert send(one, csrf2, cid, "CSRF שגוי").status_code == 401
    engine.assert_not_called()
    assert one.delete("/api/owner/session", base_url=BASE, headers=csrf1).status_code == 200
    assert one.get("/api/owner/session", base_url=BASE).status_code == 401
    monkeypatch.setenv("OS_API_KEY", "rotated-isolated-key")
    assert two.get("/api/owner/session", base_url=BASE).status_code == 401


def test_context_followup_correction_reset_and_retry(app, monkeypatch):
    client = app.test_client()
    csrf = login(client)
    cid, independent = new(client, csrf), new(client, csrf)
    seen = []
    def engine(text, state, *, source_ref):
        assert source_ref == "ashbelos:owner-console"
        # Server ignores direct client attempts to inject delivery IDs or context.
        assert state["delivery_id"].startswith("owner-web-")
        seen.append((text, dict(state)))
        previous = state.get("subject")
        subject = ("עסקה א" if text.startswith("נושא א") else
                   "עסקה ב" if text.startswith("נושא ב") else previous)
        return ok({"message": f"{subject}: {text}", "intent": "business_answer",
                   "subject": subject, "evidence": {"spec_revision": "fixture"}})
    monkeypatch.setattr(owner_chat, "respond", engine)
    rid = str(uuid.uuid4())
    a = send(client, csrf, cid, "נושא א — התלבטות חדשה", rid,
             subject="הזרקה אסורה", delivery_id="untrusted")
    assert a.status_code == 200
    assert send(client, csrf, cid, "נושא א — התלבטות חדשה", rid).json["data"] == a.json["data"]
    assert len(seen) == 1
    assert send(client, csrf, cid, "תוכן שונה", rid).status_code == 409
    assert send(client, csrf, cid, "ומה אם דווקא לא?").status_code == 200
    assert seen[-1][1]["subject"] == "עסקה א"
    assert send(client, csrf, cid, "תיקון, התכוונתי למחר").status_code == 200
    assert seen[-1][1]["last_request"] == "ומה אם דווקא לא?"
    assert send(client, csrf, independent, "מה עושים?").status_code == 200
    assert "subject" not in seen[-1][1]
    assert send(client, csrf, cid, "נושא ב — מעבר לנושא אחר").status_code == 200
    assert send(client, csrf, cid, "מה השלב הבא?").status_code == 200
    assert seen[-1][1]["subject"] == "עסקה ב"
    reset = new(client, csrf)
    assert send(client, csrf, reset, "שיחה חדשה").status_code == 200
    assert not seen[-1][1].get("turns")
    history = client.get(f"/api/owner/conversations/{cid}", base_url=BASE).json["data"]["turns"]
    assert len(history) == 5 and history[0]["user"].startswith("נושא א")


def test_long_report_history_and_replay_preserve_complete_message(app, monkeypatch):
    client = app.test_client()
    csrf = login(client)
    cid = new(client, csrf)
    question = "בדוק פערי מפרט ועלויות"
    message = ("שורת מפרט ומידות — נדרשת בדיקה.\n" * 250 +
               "אין רווח מאומת או הצעה מחייבת ללא עלות ייצור והתקנה.")
    assert len(message) > 4096
    engine = Mock(return_value=None)
    def respond(*args, **kwargs):
        engine(*args, **kwargs)
        return ok({"message": message, "intent": "project_spec_audit",
                   "evidence": {"qa_scope": "not_verified", "spec_revision": "fixture"}})
    monkeypatch.setattr(owner_chat, "respond", respond)
    rid = str(uuid.uuid4())
    result = send(client, csrf, cid, question, rid)
    assert result.status_code == 200
    data = result.json["data"]
    assert data["message"] == message
    history = client.get(f"/api/owner/conversations/{cid}", base_url=BASE)
    assert history.status_code == 200
    assert history.json["data"]["turns"] == [
        {"user": question, "assistant": message, "evidence": data["evidence"]}]
    assert send(client, csrf, cid, question, rid).json["data"] == data
    assert engine.call_count == 1


def test_legacy_truncated_history_restored_only_from_matching_receipt():
    question = "בדוק מפרט"
    prefix = "א" * 4096
    message = prefix + "\nאין עלויות מאומתות"
    evidence = {"qa_scope": "not_verified"}
    data = {"message": message, "evidence": evidence}
    turn = {"user": question, "assistant": prefix, "evidence": evidence}
    receipt = {"status": 200, "hash": owner_web._digest(question), "data": data}
    state = {"turns": [turn], "receipts": {"old": receipt}}
    assert owner_web._history_turns(state)[0]["assistant"] == message
    state["receipts"]["other"] = {**receipt, "data": {**data, "message": prefix + "ב"}}
    assert owner_web._history_turns(state)[0]["assistant"].endswith(
        "[תשובה קודמת עשויה להיות חלקית; לא אומתה השלמתה.]")


def test_lost_response_holds_claim_and_never_replays(app, monkeypatch):
    client = app.test_client()
    csrf = login(client)
    cid = new(client, csrf)
    engine = Mock(side_effect=RuntimeError("fixture uncertain after write"))
    monkeypatch.setattr(owner_chat, "respond", engine)
    rid = str(uuid.uuid4())
    assert send(client, csrf, cid, "עדכון שיכול להיכתב", rid).status_code == 503
    assert send(client, csrf, cid, "עדכון שיכול להיכתב", rid).status_code == 409
    assert send(client, csrf, cid, "פעולה נוספת").status_code == 409
    assert client.get(f"/api/owner/conversations/{cid}", base_url=BASE).json["data"]["pending"]
    assert engine.call_count == 1


@pytest.mark.parametrize("intent", ["answer", "research", "revision", "draft", "investigate"])
def test_live_policy_gates_and_real_shared_ceo_entry(app, monkeypatch, intent):
    from services.integrations import governing_spec
    client = app.test_client()
    csrf = login(client)
    cid = new(client, csrf)
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE", "isolated_fixture")
    monkeypatch.setenv("ASHBEL_LIVE_SPEC_REQUIRED", "false")
    monkeypatch.setattr(owner_chat.runtime, "enabled", lambda: True)
    live = Mock(return_value={"health": "read_ok", "snapshot_sha256": "crm-fixture",
                              "actions": [], "decisions": [], "capacity_state": "confirmed"})
    policy = Mock(return_value={"health": "read_ok", "revision": "spec-one", "text": "fixture"})
    monkeypatch.setattr(owner_chat, "load_business_context", live)
    monkeypatch.setattr(governing_spec, "load_governing_spec", policy)
    answer = {"intent": "answer" if intent == "investigate" else intent, "answer": "המלצה לדוגמה", "departments": ["finance"]}
    model = Mock(return_value=answer)
    if intent == "investigate":
        model.side_effect = lambda *args, **kw: answer if kw.get("tool_results") is not None else {"intent": "investigate", "steps": [{"intent": "tasks"}]}
        def step_tool(*args, **kwargs):
            assert args[2]["owner_defer_models"] is True
            return owner_chat._receipt({}, "בדיקה דטרמיניסטית")
        monkeypatch.setattr(owner_chat, "_execute_plan", step_tool)
    monkeypatch.setattr(owner_chat, "_model_answer", model)
    review = Mock(return_value={"intent": "business_review", "event_id": "fixture-event", "message": "review"})
    monkeypatch.setattr(owner_chat, "_review", review)
    import hashlib
    draft_digest = hashlib.sha256("המלצה לדוגמה".encode()).hexdigest()
    event = {"source": "isolated_fixture", "source_ref": "ashbelos:owner-console",
             "trace_id": "fixture-trace", "status": "analyzed",
             "facts": {"spec_revision": "spec-one", "review_roles": ["finance"], "owner_review_refs": [], "ceo_draft_sha256": draft_digest}, "output": {
                 "source_fingerprint": "crm-fixture",
                 "departments": {"finance": {}}, "independent_auditor": {"passed": True},
                 "ceo_decision": {"review_message": "תוצאה מאומתת מהמקור"},
                 "ai_specialists": {"status": "qa_verified_advice_only",
                 "coverage": {"reviewed_refs": ["A1"], "selected_roles": ["finance"], "record_scope": "whole_selected_work_records_contact_redacted", "record_digest": "digest"},
                 "qa": {"passed": True, "task_id": "fixture-qa",
                        "status": "provider_checked", "provider_response_id": "fixture-qa-response",
                        "model": "fixture-model", "measured_usage": {"output_tokens": 10},
                        "ceo_passed": True, "ceo_draft_sha256": draft_digest},
                 "specialists": {"finance": {"status": "completed_advice_only", "task_id": "fixture-fin",
                                              "next_action": "בדיקה פנימית", "model": "fixture-model",
                                              "provider_response_id": "fixture-fin-response"}}}}}
    monkeypatch.setattr(owner_chat.runtime, "get_event", lambda eid: event)
    r = send(client, csrf, cid, "מה כדאי לבדוק לפני התחייבות?")
    assert r.status_code == 200
    evidence = r.json["data"]["evidence"]
    assert evidence["spec_revision"] == "spec-one"
    assert evidence["model_status"] == "specialist_advice_qa_verified"
    assert evidence["ceo_draft_status"] == "verified" and evidence["qa_scope"] == "ceo_draft_and_specialist_advice"
    assert evidence["runs"][0]["source_and_role_assurance"] is True
    assert "המלצה לדוגמה" in r.json["data"]["message"]
    assert evidence["runs"][0]["qa_task_id"] == "fixture-qa"
    assert evidence["runs"][0]["qa_provider_response_id"] == "fixture-qa-response"
    assert evidence["runs"][0]["specialists"][0]["provider_response_id"] == "fixture-fin-response"
    assert r.json["data"]["message"] == "המלצה לדוגמה"
    assert evidence["runs"][0]["specialists"][0]["verified_next_action"] == "בדיקה פנימית"
    assert review.call_args.args[1]["owner_ceo_draft"] == "המלצה לדוגמה"
    assert review.call_args.kwargs["source_ref"] == "ashbelos:owner-console"
    policy.return_value = {"health": "read_ok", "revision": "spec-two", "text": "fixture changed"}
    event["facts"]["spec_revision"] = "spec-two"
    # Even a passed provider QA cannot validate missing record coverage.
    event["output"]["ai_specialists"]["coverage"] = {}
    second = send(client, csrf, cid, "ואם המחיר לא סופי?").json["data"]
    assert second["evidence"]["spec_revision"] == "spec-two"
    assert second["evidence"]["ceo_draft_status"] == "not_verified"
    assert "המלצה לדוגמה" not in second["message"] and "תוצאה מאומתת מהמקור" not in second["message"]
    assert "לא ניתן לאמת תשובה מלאה לבקשה הנוכחית" in second["message"]
    policy.return_value = {"health": "unavailable"}
    assert send(client, csrf, cid, "מה השתנה?").status_code == 503
    expected_calls = 4 if intent == "investigate" else 2
    assert model.call_count == expected_calls
    live.return_value = {"health": "unavailable"}
    assert send(client, csrf, cid, "אפשר להתקדם?").status_code == 503
    assert model.call_count == expected_calls


def test_strict_claim_cas_and_expired_conversation(app, monkeypatch):
    client = app.test_client()
    csrf = login(client)
    cid = new(client, csrf)
    # Reuse actual existing memory table's primary-key/atomic compare-and-swap.
    key = str(uuid.uuid4())
    owner_web.MemoryStore.strict_create("fixture", key, {"pending": False})
    assert owner_web.MemoryStore.strict_cas("fixture", key, 1, {"pending": True})
    assert not owner_web.MemoryStore.strict_cas("fixture", key, 1, {"pending": True})
    assert owner_web.MemoryStore.strict_read("fixture", key) == ({"pending": True}, 2)
    original = owner_web._now()
    monkeypatch.setattr(owner_web, "_now", lambda: original + owner_web.CONVERSATION_SECONDS + 1)
    assert client.get(f"/api/owner/conversations/{cid}", base_url=BASE).status_code == 404


def test_freeform_owner_followup_uses_provider_json_contract(monkeypatch):
    import time
    from unittest.mock import Mock
    from services.business_events import openai_responses
    model = Mock(return_value='{"intent":"answer","answer":"העסקאות נפרדות","areas":["S2","S5"]}')
    monkeypatch.setattr(openai_responses, "invoke_owner", model)
    response = owner_chat._model_answer("ומה לגבי העסקה האחרת?", {},
                {"owner_model_deadline": time.monotonic() + 90}, [], None)
    assert response["answer"] == "העסקאות נפרדות"
    assert response["evidence_refs"] == ["S2", "S5"]
    assert "evidence_refs" not in owner_chat._OWNER_PLAN_SCHEMA["properties"]
    assert model.call_args.kwargs["output_schema"] == owner_chat._OWNER_PLAN_SCHEMA
    assert "investigate" in owner_chat._OWNER_PLAN_SCHEMA["properties"]["intent"]["enum"]


def test_owner_openai_plan_with_live_sized_policy_and_provider_receipt(monkeypatch):
    """Exercise the real adapter with an isolated fixture, never actual paid transport."""
    from types import SimpleNamespace
    import json
    from services.business_events import openai_responses
    from routing.provider_access import ProviderAccessBlocked
    import time

    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only-key")
    monkeypatch.setenv("ASHBEL_OPENAI_SPECIALIST_MODEL", "fixture-openai-model")
    invoke = openai_responses.invoke_owner
    with pytest.raises(ProviderAccessBlocked, match="subscription_only_no_inference_api"):
        invoke("policy", "input", max_tokens=1200, timeout=1,
               output_schema=owner_chat._OWNER_PLAN_SCHEMA)

    plan = {"intent": "answer", "subject": None, "areas": ["S2"], "departments": [],
            "answer": "השלב הבא הוא בדיקת הרשומה", "steps": [],
            "contact_ids": None, "only_previous": None, "fact": None,
            "openings": None, "scenario": None}
    client = Mock()
    client.__enter__ = Mock(return_value=client)
    client.__exit__ = Mock(return_value=False)
    client.responses.create.return_value = SimpleNamespace(
        status="completed", model="fixture-openai-model", id="fixture-owner-response",
        output_text=json.dumps(plan), usage=SimpleNamespace(input_tokens=100,
            output_tokens=20, total_tokens=120))
    factory = Mock(return_value=client)
    monkeypatch.setattr(openai_responses, "invoke_owner",
        lambda *args, **kwargs: invoke(*args, **kwargs, client_factory=factory))
    context = {"owner_model_deadline": time.monotonic() + 90,
               "governing_spec": {"health": "read_ok", "text": "ה" * 44000}}
    result = owner_chat._model_answer("מה השלב הבא?", {}, context, [], None)
    assert result["answer"] == plan["answer"]
    assert context["owner_planner_receipts"] == [{
        "provider": "openai", "model": "fixture-openai-model",
        "provider_response_id": "fixture-owner-response",
        "measured_usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}}]
    assert factory.call_args.kwargs["max_retries"] == 0
    client.responses.create.assert_called_once()
    request = client.responses.create.call_args.kwargs
    assert request["store"] is False and "tools" not in request
    assert len(request["instructions"]) > 44000
    schema = request["text"]["format"]["schema"]

    def strict_objects(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert set(node["required"]) == set(node["properties"])
                assert node["additionalProperties"] is False
            for val in node.values():
                strict_objects(val)
        elif isinstance(node, list):
            for val in node:
                strict_objects(val)
    strict_objects(schema)
    assert owner_chat._without_null_fields({"scenario": {"procurement_discount_pct": None,
            "sale_ils_ex_vat": 100}, "openings": [{"quantity": 1}]}) == {
                "scenario": {"sale_ils_ex_vat": 100}, "openings": [{"quantity": 1}]}

    client.responses.create.return_value.id = None
    with pytest.raises(openai_responses.ProviderResponseError):
        invoke("policy", "input", max_tokens=1200, timeout=1,
               output_schema=owner_chat._OWNER_PLAN_SCHEMA, client_factory=factory)


def test_supplier_domain_coverage_overrides_model_sales_guess(monkeypatch):
    supplier = {"subject": "הכשרת ספק חלופי", "kind": "supplier", "action": "הצעת ייצור של אלפא בטא, לבדוק התקנה", "status": "חסר", "evidence": {"range": "S14"}}
    customer = {"subject": "משפחת כהן", "kind": "customer", "action": "בחירת פרופילים", "status": "המתנה", "evidence": {"range": "S2"}}
    context = {"actions": [supplier, customer]}
    review = Mock(return_value={"intent": "business_review", "event_id": "e", "message": "native"})
    monkeypatch.setattr(owner_chat, "_review", review)
    plan = {"intent": "draft", "departments": ["sales", "finance"], "evidence_refs": ["S14"]}
    returned = owner_chat._review_generated_reply("fixture", context, [supplier, customer],
        "מה חסר כדי להכשיר ספק אלפא בטא?", plan, "בדיקת התקנה")
    assert returned["event_id"] == "e"
    assert review.call_args.kwargs["roles"][0] == "procurement"
    assert review.call_args.args[1]["owner_review_refs"] == ["S14"]
    plan["evidence_refs"] = ["invented"]
    assert owner_chat._review_generated_reply("fixture", context, [supplier, customer],
        "מה חסר כדי להכשיר ספק אלפא בטא?", plan, "בדיקת התקנה") == {}
    assert review.call_count == 1


def test_selected_supplier_records_unabridged_and_bounded(monkeypatch):
    import hashlib
    from services.business_events import ai_specialists as ai
    monkeypatch.setattr(ai, "enabled", lambda: True)
    draft = "נדרש אימות"
    event = {"source_ref": "ashbelos:owner-console", "event_type": "source.snapshot", "source": "fixture", "facts": {
        "review_scope": "portfolio", "review_roles": ["procurement", "finance"], "owner_review_refs": ["S14"],
        "ceo_draft_sha256": hashlib.sha256(draft.encode()).hexdigest()}}
    context = {"health": "read_ok", "snapshot_sha256": "fixture", "governing_spec": {"health": "read_ok", "revision": "r", "text": "policy"},
               "owner_ceo_draft": draft, "actions": [
        {"kind": "customer", "subject": "other", "evidence": {"range": "S2"}, "status": "unrelated"},
        {"kind": "supplier", "subject": "supplier", "evidence": {"range": "S14"}, "status": "open",
         "action": "x" * 300 + " material gate", "history": "y" * 600 + " later dated evidence"}]}
    specialist = Mock(return_value={"status": "completed_advice_only"})
    qa = Mock(return_value={"passed": True, "ceo_passed": True})
    monkeypatch.setattr(ai, "_traced", specialist)
    monkeypatch.setattr(ai, "_traced_qa", qa)
    result = ai.run_for_owner_review(event, context, ["sales", "finance", "procurement"], "trace")
    assert result["status"] == "qa_verified_advice_only"
    assert result["coverage"]["reviewed_refs"] == ["S14"] and result["coverage"]["selected_roles"] == ["procurement", "finance"]
    assert qa.call_args.args[2]["selected_live_records"][0]["action"].endswith("material gate")
    assert qa.call_args.args[2]["selected_live_records"][0]["history"].endswith("later dated evidence")
    assert specialist.call_count == 2 and qa.call_count == 1
    context["actions"][1]["history"] = "z" * 20000
    blocked = ai.run_for_owner_review(event, context, ["sales", "finance", "procurement"], "trace")
    assert blocked["reason"] == "coverage_budget_exceeded"
    assert specialist.call_count == 2 and qa.call_count == 1
    event["facts"]["owner_defer_models"] = True
    assert ai.run_for_owner_review(event, context, ["procurement"], "trace")["status"] == "deferred_to_final_review"


@pytest.mark.parametrize("assessment,index,expected", [
    ("ייצור בלבד 65,351 ₪", 1, None),
    ("ייצור ₪65351", 1, None),
    ("בדיקת מחיר התקנה", 1, None),
    ("ייצור 65,351 ₪, התקנה טרם אומתה", 1, None),
    ("מקור 65,351 ₪ ועוד 65,351 ₪", 1, None),
    ("ייצור 65,351 ₪", 2, "unverified_currency_claim"),
    ("ייצור 70,000 ₪", 1, "unverified_currency_claim"),
    ("ייצור 65,350 ₪", 1, "unverified_currency_claim"),
    ("ייצור 65,351.50 ₪", 1, "unverified_currency_claim"),
    ("ייצור 65,351,000 ₪", 1, "unverified_currency_claim"),
    ("ייצור 351 ₪", 1, "unverified_currency_claim"),
    ("ייצור -65,351 ₪", 1, "unverified_currency_claim"),
    ("ייצור ₪-65,351", 1, "unverified_currency_claim"),
    ("ייצור - 65,351 ₪", 1, "unverified_currency_claim"),
    ("ייצור −65,351 ₪", 1, "unverified_currency_claim"),
    ("ייצור ₪ ללא מחיר", 1, "unverified_currency_claim"),
    ("ייצור 65,351 ₪ ועוד ₪", 1, "unverified_currency_claim"),
    ("שלחתי הצעת ייצור 65,351 ₪", 1, "unsupported_outbound_claim"),
    ("גביתי 65,351 ₪", 1, "unsupported_outbound_claim"),
    ("חתמנו על 65,351 ₪", 1, "unsupported_outbound_claim"),
    ("התחייבנו לייצור", 1, "unsupported_outbound_claim"),
    ("HTTPS://example.test", 1, "unsupported_outbound_claim"),
    ("ייצור 65,351 ₪", 3, "invalid_evidence_index"),
])
def test_source_bound_specialist_currency_and_outbound_gate(assessment, index, expected):
    import json
    from services.business_events.ai_specialists import _validated

    records = [
        {"ref": "S14", "action": "הצעת ייצור 65,351 ₪ לפני מע״מ", "status": "אין מחיר התקנה"},
        {"ref": "S16", "action": "כתובת אחרת 70,000 ₪", "status": "אומדן"},
    ]
    raw = json.dumps({"assessment": assessment, "next_action": "בדיקה פנימית",
                      "missing": [], "evidence_index": index}, ensure_ascii=False)
    if expected:
        with pytest.raises(ValueError, match=expected):
            _validated(raw, "pricing", ["S14", "S16"], indexed=True, currency_evidence=records)
    else:
        result = _validated(raw, "pricing", ["S14", "S16"], indexed=True, currency_evidence=records)
        assert result["assessment"] == assessment
        assert result["external_execution"] is False
        assert result["evidence_refs"] == ["S14"]


def test_specialist_without_full_record_retains_currency_prohibition():
    import json
    from services.business_events.ai_specialists import _validated
    raw = json.dumps({"assessment": "65,351 ₪", "next_action": "בדיקה",
                      "missing": [], "evidence_index": 1}, ensure_ascii=False)
    with pytest.raises(ValueError, match="unsupported_outbound_or_money_claim"):
        _validated(raw, "pricing", ["S14"], indexed=True)


@pytest.mark.parametrize("receipt", [None, "עדכון פנימי מאומת ברשומה שנבחרה"])
def test_failed_final_qa_preserves_only_scoped_receipt(app, monkeypatch, receipt):
    import hashlib
    digest = hashlib.sha256("טיוטה שלא אומתה".encode()).hexdigest()
    def event(eid):
        good = eid == "other"
        return {"source": "fixture", "source_ref": "ashbelos:owner-console",
                "facts": {"spec_revision": "r", "review_roles": ["pricing"],
                          "owner_review_refs": ["S14"], "ceo_draft_sha256": digest},
                "output": {"source_fingerprint": "snapshot",
                           "ceo_decision": {"review_message": "לקוח אחר 0501234567"},
                           "independent_auditor": {"passed": True},
                           "ai_specialists": {
                               "status": "qa_verified_advice_only" if good else "unverified",
                               "coverage": {"reviewed_refs": ["S14"], "selected_roles": ["pricing"],
                                            "record_scope": "whole_selected_work_records_contact_redacted",
                                            "record_digest": "digest"},
                               "qa": {"passed": good, "status": "provider_checked", "task_id": "qa-"+eid,
                                      "provider_response_id": "qa-response-"+eid, "ceo_passed": good,
                                      "ceo_draft_sha256": digest},
                               "specialists": {"pricing": {"status": "completed_advice_only" if good else "failed",
                                                           "task_id": "specialist-"+eid,
                                                           "provider_response_id": "provider-"+eid,
                                                           "next_action": "פעולה ישנה לא קשורה"}}}}}
    monkeypatch.setattr(owner_chat.runtime, "get_event", event)
    with app.app_context():
        response, status = ok({"message": "טיוטה שלא אומתה", "owner_model_prose": True,
                               "event_ids": ["other", "final"], "draft_review_event_id": "final",
                               "verified_tool_receipts": [receipt] if receipt else []})
        response, status = owner_chat._web_evidence(response, status, "fixture", {
            "snapshot_sha256": "snapshot", "governing_spec": {"revision": "r"}})
        data = response.get_json()["data"]
        assert data["evidence"]["ceo_draft_status"] == "not_verified"
        assert "טיוטה שלא אומתה" not in data["message"]
        assert "לקוח אחר" not in data["message"] and "0501234567" not in data["message"]
        assert "פעולה ישנה לא קשורה" not in data["message"]
        if receipt:
            assert receipt in data["message"]


@pytest.mark.parametrize("message,expected", [
    ("Your credit balance is too low to access the API", "provider_credit_or_billing"),
    ("Please purchase credits", "provider_credit_or_billing"),
    ("Prompt is too long for model", "provider_context_limit"),
    ("invalid output_config JSON schema", "provider_structured_output"),
    ("unrecognized parameter", "provider_bad_request"),
])
def test_provider_rejection_safe_category(message, expected):
    class BadRequestError(Exception):
        def __init__(self):
            self.body = {"error": {"message": message + " private-value"}}
    assert owner_chat._model_error_category(BadRequestError()) == expected
    assert owner_chat._model_error_category(RuntimeError("credit balance")) == "provider_error"


@pytest.mark.parametrize("question,expected", [
    ("מה הסטטוס של מנדל קרסיק?", "S5"),
    ("מה הסטטוס של מתנאל מעוז?", "S2"),
    ("מה עם קרסיק ומעוז?", None),
    ("מה עם מנדל קרסיק ומתנאל מעוז?", None),
    ("ומה לגבי העסקה הקודמת?", None),
    ("מה עם דוגמה ארוכה?", None),
    ("מה עם רשומה חסרה?", None),
])
def test_unavailable_model_fallback_requires_explicit_bounded_record(app, monkeypatch, question, expected):
    items = [
        {"subject": "מנדל קרסיק · כפר חב״ד", "kind": "customer",
         "status": "ממתין לשלב השלד; 0501234567; https://example.test", "evidence": {"range": "S5"}},
        {"subject": "מתנאל מעוז · תפוח", "kind": "customer",
         "status": "טרם בחירת פרופילים", "evidence": {"range": "S2"}},
        {"subject": "דוגמה ארוכה", "kind": "customer", "status": "x" * 601, "evidence": {"range": "S3"}},
        {"subject": "רשומה חסרה", "kind": "customer", "status": "סטטוס ללא מקור", "evidence": {}},
    ]
    monkeypatch.setattr(owner_chat, "_conversation_scope", lambda *args: (items, items[0], items))
    monkeypatch.setattr(owner_chat, "_model_answer", lambda *args: None)
    with app.app_context():
        response, status = owner_chat._respond_context(question, {}, "fixture", {}, "ashbelos:owner-console")
        assert status == (200 if expected else 503)
        if expected:
            data = response.get_json()["data"]
            assert data["source_read_only"] is True and data["source_ref"] == expected
            assert "לא בוצעה פעולה" in data["message"] and "לא המלצה מאומתת" in data["message"]
            assert "0501234567" not in data["message"] and "https://example.test" not in data["message"]
            assert "event_id" not in data and "crm_cell" not in data


def test_billing_rejection_does_not_retry_or_log_provider_message(monkeypatch, caplog):
    import time
    from services.business_events import openai_responses

    class BadRequestError(Exception):
        body = {"error": {"message": "Your credit balance is too low. private-fixture-value"}}
    model = Mock(side_effect=BadRequestError())
    monkeypatch.setattr(openai_responses, "invoke_owner", model)
    result = owner_chat._model_answer("בדיקה", {}, {"owner_model_deadline": time.monotonic() + 90}, [], None)
    assert result is None and model.call_count == 1
    assert "provider_credit_or_billing" in caplog.text
    assert "private-fixture-value" not in caplog.text


def test_web_spec_real_binary_auth_replay_history_and_isolation(app, monkeypatch):
    from io import BytesIO
    from PIL import Image
    from skills import document_intelligence as docs
    client = app.test_client()
    csrf = login(client)
    cid = new(client, csrf)
    rid = str(uuid.uuid4())
    route = f"/api/owner/conversations/{cid}/messages"
    engine = Mock(side_effect=AssertionError("documents cannot execute chat actions"))
    monkeypatch.setattr(owner_chat, "respond", engine)
    review = Mock(wraps=docs.review_owner_spec)
    monkeypatch.setattr(docs, "review_owner_spec", review)
    def post(raw, name, headers=csrf, request_id=rid):
        return client.post(route, base_url=BASE, headers=headers, data={
            "request_id": request_id, "document": (BytesIO(raw), name)})
    image = Image.new("RGB", (100, 50), "white")
    stream = BytesIO()
    image.save(stream, "PNG")
    raw = stream.getvalue()
    assert post(raw, "image.png", {}).status_code == 401
    first = post(raw, "image.png")
    assert first.status_code == 200
    data = first.json["data"]
    assert data["evidence"]["pricing_status"] == "blocked"
    assert data["evidence"]["unreadable_pages"] == [1]
    assert post(raw, "image.png").json["data"] == data
    assert post(b"bad", "image.png").status_code == 409
    assert review.call_count == 1
    assert post(b"bad", "image.pdf", request_id=str(uuid.uuid4())).status_code == 400
    assert post(raw, "image.exe", request_id=str(uuid.uuid4())).status_code == 400
    assert post(b"x" * (5242880 + 1), "huge.pdf", request_id=str(uuid.uuid4())).status_code == 400
    stream = BytesIO()
    image.save(stream, "PDF", save_all=True, append_images=[image])
    pdf = post(stream.getvalue(), "plan.pdf", request_id=str(uuid.uuid4()))
    assert pdf.status_code == 200
    assert pdf.json["data"]["evidence"]["unreadable_pages"] == [1, 2]
    history = client.get(route.removesuffix("/messages"), base_url=BASE).json["data"]
    assert len(history["turns"]) == 2 and not history["pending"]
    assert history["turns"][0]["assistant"] == data["message"]
    engine.assert_not_called()


def test_mixed_spec_preserves_page_references_and_blocks_partial_cost(monkeypatch):
    import pdfplumber
    from contextlib import nullcontext
    from types import SimpleNamespace
    from skills.document_intelligence import review_owner_spec
    pages = [SimpleNamespace(page_number=n, extract_text=lambda t=t: t, bbox=(0, 0, 100, 100), height=100,
                             extract_words=lambda: [dict(text='180', top=15, upright=True)] * 2)
             for n, t in enumerate(["מספר 7\nמידות 120/90", "", "1 רפסמ\n80/ 50 תודימ",
                                    "מספר 3\nמידות 100/50\nמידות 50/100"], 1)]
    monkeypatch.setattr(pdfplumber, "open", lambda *a: nullcontext(SimpleNamespace(pages=pages)))
    evidence = review_owner_spec(b"%PDF-fixture", "pdf")["evidence"]
    assert evidence["pages"] == 4
    assert [r["page"] for r in evidence["candidates"]] == [1, 3]
    assert evidence["candidates"][0]["other_repeated_dimensions"] == ["180"]
    assert evidence["unreadable_pages"] == [2]
    assert evidence["unresolved_pages"] == [4]
    assert evidence["pricing_status"] == "blocked"


@pytest.mark.parametrize("fault", [None, "digest", "shared_provider", "wrong_event", "receipt", "source"])
def test_council_replacement_requires_matching_receipts_and_current_draft(app, monkeypatch, fault):
    import hashlib
    old, new = "old CEO draft", "new verified council proposal"
    digest = lambda value: hashlib.sha256(value.encode()).hexdigest()
    def event(eid):
        return {"source": "fixture", "source_ref": "ashbelos:owner-console",
                "facts": {"spec_revision": "r", "review_roles": ["sales", "finance"],
                          "owner_review_refs": ["S14"], "ceo_draft_sha256": digest(old)},
                "output": {"source_fingerprint": "other" if fault == "source" else "snapshot",
                           "independent_auditor": {"passed": True},
                           "ai_specialists": {
                               "status": "qa_verified_advice_only",
                               "coverage": {"reviewed_refs": ["S14"], "selected_roles": ["sales", "finance"],
                                            "record_scope": "whole_selected_work_records_contact_redacted",
                                            "record_digest": "digest"},
                               "qa": {"passed": True, "status": "provider_checked", "task_id": "qa",
                                      "provider_response_id": "qa-response", "ceo_passed": True,
                                      "ceo_draft_sha256": digest(new)},
                               "specialists": {r: {"status": "completed_advice_only", "task_id": r,
                                                    "provider_response_id": r+"-response", "next_action": "check"}
                                               for r in ("sales", "finance")},
                               "deliberation": {"status": "qa_verified_ceo_synthesis", "ceo_synthesis": {
                                   "status": "completed_proposal_only", "message": "tampered" if fault == "digest" else new,
                                   "proposal_sha256": digest(new), "task_id": "ceo",
                                   "provider_response_id": "qa-response" if fault == "shared_provider" else "ceo-response",
                                   "revision_task_ids": {"sales": "sales", "finance": "finance"}}}}}}
    monkeypatch.setattr(owner_chat.runtime, "get_event", event)
    with app.app_context():
        response, status = ok({"message": old, "owner_model_prose": True,
                               "event_ids": ["event"], "draft_review_event_id": "other" if fault == "wrong_event" else "event",
                               "verified_tool_receipts": ["safe receipt"] if fault == "receipt" else []})
        response, status = owner_chat._web_evidence(response, status, "fixture",
            {"snapshot_sha256": "snapshot", "governing_spec": {"revision": "r"}})
        data = response.get_json()["data"]
        assert (data["message"] == new) is (fault is None)
        assert (data["evidence"]["ceo_draft_status"] == "verified") is (fault is None)
        if fault == "receipt":
            assert "safe receipt" in data["message"]


@pytest.mark.parametrize("fault", [None, "source", "qa", "task"])
def test_department_history_only_exposes_source_verified_review(app, monkeypatch, fault):
    result = {"status": "completed_advice_only", "task_id": "fin",
              "provider_response_id": "fin-response", "assessment": "revised assessment",
              "next_action": "internal action", "missing": ["cost"], "evidence_refs": ["S14"],
              "revision_reason": "peer evidence"}
    initial = {**result, "assessment": "first assessment", "task_id": "fin" if fault == "task" else "first",
               "provider_response_id": "first-response"}
    monkeypatch.setattr(owner_chat.runtime, "get_event", lambda eid: {
        "source": "fixture", "source_ref": "ashbelos:owner-console",
        "facts": {"spec_revision": "r", "review_roles": ["finance"], "owner_review_refs": ["S14"]},
        "output": {"source_fingerprint": "other" if fault == "source" else "snapshot",
                   "independent_auditor": {"passed": True},
                   "ai_specialists": {
                       "status": "qa_verified_advice_only",
                       "coverage": {"reviewed_refs": ["S14"], "selected_roles": ["finance"],
                                    "record_scope": "whole_selected_work_records_contact_redacted", "record_digest": "d"},
                       "qa": {"passed": fault != "qa", "status": "provider_checked",
                              "task_id": "qa", "provider_response_id": "qa-response"},
                       "specialists": {"finance": result},
                       "deliberation": {"status": "qa_verified_two_pass", "initial": {"finance": initial},
                                        "revisions": {"finance": result}}}}})
    with app.app_context():
        response, status = ok({"message": "reply", "event_ids": ["event"]})
        response, status = owner_chat._web_evidence(response, status, "fixture",
            {"snapshot_sha256": "snapshot", "governing_spec": {"revision": "r"}})
        view = response.get_json()["data"]["evidence"]["runs"][0]["specialists"][0]
    if fault in {"source", "qa"}:
        assert "department_result" not in view
    else:
        detail = view["department_result"]
        assert detail["assessment"] == "revised assessment"
        assert ("initial" in detail) is (fault is None)
        if fault is None:
            assert detail["initial"]["assessment"] == "first assessment"
            assert detail["revision_reason"] == "peer evidence"


def test_direct_department_keeps_requested_role_first_and_cross_domain():
    assert owner_chat._domain_roles("למחלקת כספים: מה כדאי לעשות?", None, []) == ("finance",)
    roles = owner_chat._domain_roles("למחלקת הנדסה ורכש: מה ההשפעה על הרווח?", None, [])
    assert roles == ("engineering", "procurement", "finance")


def test_explicit_full_council_routes_once_without_classifier(app, monkeypatch):
    from services.business_events.ai_specialists import ROLES
    review = Mock(return_value={"message": "source-only", "event_id": "event"})
    classifier = Mock(side_effect=AssertionError("full review must use existing read-only route"))
    monkeypatch.setattr(owner_chat, "_review", review)
    monkeypatch.setattr(owner_chat, "_model_answer", classifier)
    with app.app_context():
        response, status = owner_chat._respond_context("סקירת הנהלה מלאה", {}, "fixture", {},
                                                        "ashbelos:owner-console")
    assert status == 200 and response.get_json()["data"]["message"] == "source-only"
    assert review.call_count == 1 and tuple(review.call_args.kwargs["roles"]) == ROLES
    classifier.assert_not_called()


def test_full_council_partial_results_are_not_claimed_complete(app, monkeypatch):
    from services.business_events.ai_specialists import ROLES
    monkeypatch.setattr(owner_chat.runtime, "get_event", lambda eid: {
        "source": "fixture", "source_ref": "ashbelos:owner-console",
        "facts": {"review_scope": "portfolio", "owner_question": "סקירת הנהלה מלאה",
                  "review_roles": list(ROLES), "spec_revision": "r"},
        "output": {"source_fingerprint": "snapshot", "independent_auditor": {"passed": True},
                   "ai_specialists": {"status": "blocked", "reason": "full_council_gate_or_role_coverage_unverified",
                                      "specialists": {}}}})
    with app.app_context():
        response, status = ok({"message": "source-only", "event_ids": ["event"]})
        response, status = owner_chat._web_evidence(response, status, "fixture",
            {"snapshot_sha256": "snapshot", "governing_spec": {"revision": "r"}})
        data = response.get_json()["data"]
    assert "סקירת מומחים מלאה לא אומתה" in data["message"]
    coverage = data["evidence"]["runs"][0]["council_coverage"]
    assert coverage["requested"] == list(ROLES) and not coverage["verified"] and not coverage["portfolio_complete"]
    assert set(coverage["role_status"]) == set(ROLES)
    assert all(v["status"] == "not_run" for v in coverage["role_status"].values())
    assert data["evidence"]["ceo_synthesis_status"] == "not_verified"


def test_owner_console_lead_report_real_writer_readback_and_replay(app, monkeypatch):
    """Business scenario with the real web/lead writer; only Google/model edges faked."""
    import json
    from google.oauth2.service_account import Credentials
    from google.auth.transport import requests as auth_requests
    from services.integrations import governing_spec

    workbook = "isolated-sheet-fixture-1234567"
    prospect = {"id": "FIXTURE-LEAD-001", "name": "משפחת בדיקה",
                "range": "'לידים'!A16:AE16"}
    row = [""] * 44
    row[1], row[7], row[10], row[11], row[12], row[19] = (
        "מעקב", prospect["name"], "לבדוק התקדמות", "היסטוריה קיימת",
        prospect["id"], "03/12/2026")
    row[42], row[43] = "קישור קודם ללא שינוי", "existing-event-fixture"
    original = row[:]
    writes = []
    reads = []
    def response(payload):
        result = Mock()
        result.json.return_value = payload
        return result

    class SheetSession:
        def __init__(self, creds): pass
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def get(self, url, **kw):
            assert workbook in url and kw["allow_redirects"] is False
            if "/values/" in url:
                reads.append(row[:])
                return response({"values": [row[:31]]})
            return response({"sheets": [{"properties": {"title": "לידים", "sheetId": 123}}]})
        def post(self, url, **kw):
            assert workbook in url and url.endswith(":batchUpdate")
            change = kw["json"]["requests"][0]["findReplace"]
            r = change["range"]
            assert r["sheetId"] == 123 and r["startRowIndex"] == 15 and r["endRowIndex"] == 16
            col = r["startColumnIndex"]
            assert r["endColumnIndex"] == col + 1 and row[col] == change["find"]
            assert change["matchEntireCell"] and not change["includeFormulas"]
            row[col] = change["replacement"]
            writes.append(col)
            return response({"replies": [{"findReplace": {"occurrencesChanged": 1}}]})

    monkeypatch.setattr(Credentials, "from_service_account_info", lambda *a, **kw: object())
    monkeypatch.setattr(auth_requests, "AuthorizedSession", SheetSession)
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SERVICE_ACCOUNT_JSON",
                       json.dumps({"type": "service_account", "token_uri": "https://oauth2.googleapis.com/token"}))
    monkeypatch.setenv("ASHBEL_SOURCE_SPREADSHEET_ID", workbook)
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE", "isolated_fixture")
    monkeypatch.setattr(owner_chat.runtime, "enabled", lambda: True)
    context = {"health": "read_ok", "snapshot_sha256": "crm-fixture",
               "spreadsheet_id": workbook, "actions": [], "decisions": [],
               "capacity_state": "confirmed", "prospect_records": [prospect]}
    live = Mock(return_value=context)
    monkeypatch.setattr(owner_chat, "load_business_context", live)
    policy = Mock(return_value={"health": "read_ok", "revision": "fixture-v1.14", "text": "fixture"})
    monkeypatch.setattr(governing_spec, "load_governing_spec", policy)
    fact = "חייגתי למשפחת בדיקה היום ולא ענו"
    monkeypatch.setattr(owner_chat, "_model_answer",
                        lambda *a, **kw: {"intent": "update", "fact": fact, "subject": None})
    client = app.test_client()
    csrf = login(client)
    cid = new(client, csrf)

    # Auth and original write gate cannot be bypassed.
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_ENABLED", "false")
    assert send(client, csrf, cid, fact).status_code == 409
    assert not writes
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_ENABLED", "true")
    assert send(client, {"Origin": BASE}, cid, fact).status_code == 401
    assert not writes
    policy.return_value = {"health": "read_ok", "revision": ""}
    assert send(client, csrf, cid, fact).status_code == 503
    assert not writes
    policy.return_value = {"health": "read_ok", "revision": "fixture-v1.14", "text": "fixture"}

    rid = str(uuid.uuid4())
    first = send(client, csrf, cid, fact, rid)
    assert first.status_code == 200, first.json
    data = first.json["data"]
    assert data["subject"] == prospect["name"] and data["crm_cell"] == "'לידים'!L16"
    assert "אין מענה" in data["message"] and "נרשם ונקרא בחזרה" in data["message"]
    assert "עדיפות לאחר העדכון" in data["message"] or "לא אומתה כרגע פעולה בעדיפות מיידית" in data["message"]
    assert data["evidence"]["spec_revision"] == "fixture-v1.14"
    assert data["evidence"]["qa_scope"] == "not_verified"
    assert row[11].startswith(original[11] + "\n")
    assert row[11].count("[ashbel-lead-contact:") == 1
    assert writes == [11, 1, 19] and reads[-1] == row
    assert all(row[i] == original[i] for i in range(44) if i not in {1, 11, 19})

    # Same request ID uses the stored receipt; new request re-reads but writes zero.
    assert send(client, csrf, cid, fact, rid).json["data"] == data
    again = send(client, csrf, cid, fact)
    assert again.status_code == 200 and again.json["data"]["crm_cell"] == data["crm_cell"]
    assert writes == [11, 1, 19] and row[11].count("[ashbel-lead-contact:") == 1
    assert live.call_count >= 4


def test_owner_console_routes_explicit_lead_calendar_check_without_model(app, monkeypatch):
    from services.integrations import governing_spec, lead_writeback
    prospect = {"id": "FIXTURE-LEAD-001", "name": "משפחת בדיקה",
                "range": "'לידים'!A16:AE16"}
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE", "isolated_fixture")
    monkeypatch.setattr(owner_chat.runtime, "enabled", lambda: True)
    monkeypatch.setattr(owner_chat, "load_business_context", lambda: {
        "health": "read_ok", "snapshot_sha256": "fixture", "prospect_records": [prospect]})
    monkeypatch.setattr(governing_spec, "load_governing_spec", lambda: {
        "health": "read_ok", "revision": "fixture-v1.14"})
    model = Mock(side_effect=AssertionError("direct authorized tool needs no model"))
    monkeypatch.setattr(owner_chat, "_model_answer", model)
    tool = Mock(return_value={"status": "verified", "event_id": "fixture-event",
        "start": "2026-12-03T09:30:00+02:00", "crm_cell": "'לידים'!AQ16:AR16",
        "crm_written": False, "calendar_written": False})
    monkeypatch.setattr(lead_writeback, "reconcile_owner_lead_calendar", tool)
    client = app.test_client()
    csrf = login(client)
    cid = new(client, csrf)
    result = send(client, csrf, cid, "בדוק את היומן של FIXTURE-LEAD-001")
    assert result.status_code == 200 and "ללא כתיבה" in result.json["data"]["message"]
    assert result.json["data"]["crm_cell"] == "'לידים'!AQ16:AR16"
    assert tool.call_args.kwargs["allow_write"] is False
    assert send(client, csrf, cid, "סנכרן יומן של FIXTURE-LEAD-001").status_code == 200
    assert tool.call_args.kwargs["allow_write"] is True
    tool.return_value = {"status": "blocked", "reason": "calendar_not_connected"}
    assert send(client, csrf, cid, "אמת יומן של FIXTURE-LEAD-001").status_code == 409
    model.assert_not_called()




def test_owner_reply_approval_uses_existing_session_exact_digest_and_separate_send(app, monkeypatch):
    import hashlib
    from services.storage.models.approval import ApprovalModel
    from services.storage.models.message import MessageModel
    from services.integrations import verified_lead_intake
    # Existing test DB only, no provider or customer data.
    for model in (ApprovalModel, MessageModel):
        model.__table__.create(db.SessionLocal.kw["bind"])
    digest = hashlib.sha256("synthetic draft".encode()).hexdigest()
    marker = "[ashbel-wa-reply:" + hashlib.sha256(b"wamid.synthetic").hexdigest() + "]"
    ident = str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:canonical_reply_draft:fixture:"+digest))
    with db.get_session() as session:
        session.add(ApprovalModel(id=ident, action="canonical_whatsapp_reply_draft",
            requested_by="canonical_reply_review",risk_level=2,status="pending",details={
                "lead_id":"SYNTHETIC","phone":"972500000001","business_phone":"972552523454",
                "draft_body":"synthetic draft","draft_sha256":digest,"reply_marker":marker,
                "reply_event_id":"fixture"}))
    monkeypatch.setenv("ASHBEL_CANONICAL_WHATSAPP_SEND_ENABLED", "")
    send_mock = Mock(return_value={"status":"blocked","reason":"canonical_send_disabled_or_confirmation_required"})
    monkeypatch.setattr(verified_lead_intake,"canonical_whatsapp_intake",send_mock)
    client = app.test_client()
    url="/api/owner/reply-approvals"
    action_url=url+"/"+ident
    assert client.get(url,base_url=BASE).status_code==401
    csrf=login(client)
    response=client.get(url,base_url=BASE).json["data"]
    assert response["approvals"][0]["draft_body"]=="synthetic draft"
    assert not response["send_enabled"] and not response["approvals"][0]["can_request_send"]
    assert client.post(action_url,base_url=BASE,json={"action":"approve","draft_sha256":digest}).status_code==401
    assert client.post(action_url,base_url=BASE,headers=csrf,json={"action":"approve","draft_sha256":"wrong"}).status_code==409
    send_data={"action":"send","draft_sha256":digest,"confirm_send":True,"confirm_customer_consent":True,
               "provider_message_id":"wamid.synthetic"}
    assert client.post(action_url,base_url=BASE,headers=csrf,json=send_data).status_code==409
    result=client.post(action_url,base_url=BASE,headers=csrf,json={"action":"approve","draft_sha256":digest})
    assert result.json["data"]=={"status":"approved","mode":"draft_only","sent_outreach":False}
    send_mock.assert_not_called()
    assert client.post(action_url,base_url=BASE,headers=csrf,json={**send_data,"confirm_customer_consent":False}).status_code==409
    send_mock.assert_not_called()
    result=client.post(action_url,base_url=BASE,headers=csrf,json=send_data)
    assert result.json["data"]["status"]=="blocked"
    send_mock.assert_called_once_with({**send_data,"approval_id":ident,"reviewed":True},reply=True,send=True)
    send_mock.reset_mock()
    reconcile_data={"action":"reconcile","draft_sha256":digest,"provider_message_id":"wamid.synthetic"}
    result=client.post(action_url,base_url=BASE,headers=csrf,json=reconcile_data)
    assert result.json["data"]["status"]=="blocked"
    send_mock.assert_called_once_with({**reconcile_data,"approval_id":ident,"reviewed":True},reply=True,send=True)


def test_short_real_owner_questions_use_existing_lifecycle_gate_and_isolated_context(app, monkeypatch):
    from services.integrations import governing_spec
    from services.business_events.lifecycle import canonical_lifecycle
    from services.business_events import openai_responses
    from tests.test_lifecycle import _canonical_fixture_row, _attest_fixture, fixture, stamp, LEAD
    # Canonical-shaped CRM scenario, not a new real customer or a live write.
    row = _canonical_fixture_row(_attest_fixture(fixture()[1:]), **{"שם הלקוח":"משפחת בדיקה"})
    gate = canonical_lifecycle(row, "canonical-sheet-fixture-id", "a"*64, stamp(30), snapshot_complete=True)
    second = canonical_lifecycle(_canonical_fixture_row(**{"מזהה ליד":"SYNTHETIC-OTHER","שם הלקוח":"משפחת אחרת", "_row":858,
        "מצב הצעת מחיר":"טיוטה", "סיכום ומעקב":""}), "canonical-sheet-fixture-id", "a"*64, stamp(30), snapshot_complete=True)
    context = {"health":"read_ok", "source_freshness":"verified_same_version", "snapshot_sha256":"a"*64,
               "actions":[], "decisions":[], "capacity_state":"confirmed",
               "prospect_records":[{"id":LEAD,"name":"משפחת בדיקה"},{"id":"SYNTHETIC-OTHER","name":"משפחת אחרת"}],
               "lifecycle_by_lead":{LEAD:gate,"SYNTHETIC-OTHER":second},
               "dashboard_metrics":{"status":"source_recorded_only","reported_date":"26.12.2026","metrics":{
                   "collected":{"label":"גבייה","value":"לא ידוע","basis":"חסרה אסמכתה","ref":"לוח בקרה!A9:C9"}}}}
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE","fixture")
    monkeypatch.setattr(owner_chat.runtime,"enabled",lambda:True)
    monkeypatch.setattr(owner_chat,"load_business_context",lambda:context)
    monkeypatch.setattr(governing_spec,"load_governing_spec",lambda:{"health":"read_ok","revision":"fixture-v1","text":"מדיניות בדיקה בלבד"})
    planner = Mock(return_value='{"intent":"lifecycle","subject":"SYNTHETIC-TEST-001"}')
    monkeypatch.setattr(openai_responses,"invoke_owner",planner)
    client=app.test_client()
    csrf=login(client)
    cid=new(client,csrf)
    questions=["מה חסר כדי לסגור אצל משפחת בדיקה?", "הוא שילם?", "נחתם?", "קיבלנו מקדמה?",
               "אפשר להתחיל ייצור?", "מה עם ההתקנה?", "כמה נכנס?", "כמה הרווחנו?"]
    focused = {"הוא שילם?":"לא אומתה גבייה", "נחתם?":"לא אומתה חתימה",
               "קיבלנו מקדמה?":"לא אומתה אסמכתת מקדמה",
               "אפשר להתחיל ייצור?":"לא אומת אישור רכש",
               "מה עם ההתקנה?":"לא אומתה התקנה",
               "כמה נכנס?":"לא אומתה גבייה", "כמה הרווחנו?":"לא ניתן לקבוע רווח"}
    for q in questions:
        rr=send(client,csrf,cid,q)
        assert rr.status_code==200, (q,rr.json)
        reply=rr.json["data"]
        assert reply["subject"]=="משפחת בדיקה"
        view=reply["evidence"]["lifecycle"]
        assert view["lead_id"]==LEAD and view["candidate_stage"]=="collection_profit"
        assert view["recorded_stage"]=="quote_reported_received"
        assert view["next_gate"]=="independent_document_verification"
        assert view["collected_ils"] is None and view["verified_contractor_profit_ils"] is None
        assert "גבייה ורווח בפועל לא אומתו" in reply["message"] and "3000000" not in reply["message"]
        assert view["source_write"] is False and view["external_execution"] is False
        if q in focused:
            assert focused[q] in reply["message"]
    r=send(client,csrf,cid,"בדוק אסמכתאות")
    assert r.status_code==200
    assert r.json["data"]["evidence"]["lifecycle"]["document_check"]["reason"]=="canonical_document_manifest_missing"
    planner.assert_not_called()
    # Novel phrase uses the actual existing model response validator/intent
    # routing, with an injected offline Responses result. It isn't a preset phrase.
    r=send(client,csrf,cid,"האם יש לנו אור ירוק לשחרר את ההזמנה למפעל?")
    assert r.status_code==200 and r.json["data"]["evidence"]["lifecycle"]["lead_id"]==LEAD
    planner.assert_called_once()
    assert "lifecycle" in planner.call_args.kwargs["output_schema"]["properties"]["intent"]["enum"]
    # New conversation must not inherit a customer; financial question reads
    # the reported dashboard field instead of a previous candidate.
    other=new(client,csrf)
    r=send(client,csrf,other,"כמה נכנס?")
    assert r.status_code==200 and r.json["data"]["subject"] is None
    assert "לא ידוע" in r.json["data"]["message"] and "26.12.2026" in r.json["data"]["message"]
    assert "משפחת בדיקה" not in r.json["data"]["message"]
    r=send(client,csrf,other,"מי צריך לשלם לי?")
    assert r.status_code==200 and r.json["data"]["evidence"]["lifecycle"]["scope"]=="portfolio"
    assert r.json["data"]["evidence"]["lifecycle"]["rows_scanned"]==2
    # A genuine correction/transition statement must not be forged into a
    # verified stage or silently routed to the factual short-query adapter.
    with app.app_context():
        assert owner_chat._source_lifecycle_reply("הוא שילם",{"subject":"משפחת בדיקה"},context) is None
        lead,error=owner_chat._lifecycle_target(context,{},"מה עם משפחת בדיקה ומשפחת אחרת?",
                                                selected=LEAD)
        assert lead is None and error=="ambiguous"
    # Losing source freshness cannot return the previous verified receipt as a new answer.
    context["source_freshness"]="not_verified"
    r=send(client,csrf,cid,"הוא שילם?")
    assert r.status_code==503


def test_owner_pre_attestation_evidence_checks_existing_folder_and_recorded_followup(app,monkeypatch):
    from services.business_events import lifecycle
    from services.integrations import governing_spec
    from services.business_events import openai_responses
    from tests.test_lifecycle import _review_folder_fixture,LEAD
    row,gate,target,files,listing,reader,listed,read=_review_folder_fixture()
    context={"health":"read_ok","source_freshness":"verified_same_version","snapshot_sha256":"a"*64,
             "actions":[],"decisions":[],"capacity_state":"confirmed",
             "prospect_records":[{"id":LEAD,"name":row["שם הלקוח"]}],
             "lifecycle_by_lead":{LEAD:gate},"lifecycle_review_targets":{LEAD:target}}
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE","fixture")
    monkeypatch.setattr(owner_chat.runtime,"enabled",lambda:True)
    monkeypatch.setattr(owner_chat,"load_business_context",lambda:context)
    monkeypatch.setattr(governing_spec,"load_governing_spec",lambda:{"health":"read_ok","revision":"fixture-v1","text":"מדיניות בדיקה בלבד"})
    monkeypatch.setattr(lifecycle,"_with_lifecycle_drive",lambda ctx,operation:operation(
        listing,lambda file_id,folder,budget,retain=False:reader(file_id,folder,budget)))
    planner=Mock(side_effect=AssertionError("source-only questions must not call provider"))
    monkeypatch.setattr(openai_responses,"invoke_owner",planner)
    c=app.test_client();csrf=login(c);cid=new(c,csrf)
    reply=send(c,csrf,cid,"מה חסר כדי לסגור אצל "+row["שם הלקוח"]+"?")
    assert reply.status_code==200,reply.json
    assert "להמתין לסיום שלד" in reply.json["data"]["message"]
    assert "31/01/2027" in reply.json["data"]["message"]
    assert not read
    r=send(c,csrf,cid,"בדוק אסמכתאות")
    assert r.status_code==200,r.json
    data=r.json["data"];proof=data["evidence"]["lifecycle"]["document_check"]
    assert proof["status"]=="candidate_documents_read" and proof["verified_count"]==3
    assert "מפרט לאישור.pdf" in data["message"] and "הצעת מחיר גרסה 2.pdf" in data["message"]
    assert "נדרש אימות תוכני עצמאי" in data["message"]
    assert proof["text_read_count"]==0 and proof["source_write"] is False and proof["financial_recognition"] is False
    assert data["evidence"]["lifecycle"]["candidate_stage"] is None
    r=send(c,csrf,cid,"אפשר להתחיל ייצור?")
    assert r.status_code==200 and "לא אומת אישור רכש" in r.json["data"]["message"]
    planner.assert_not_called()


def test_stage_record_request_cannot_use_readonly_question_or_unverified_source(app,monkeypatch):
    from services.business_events import lifecycle
    from services.integrations import governing_spec,lead_writeback
    from services.business_events import openai_responses
    from tests.test_lifecycle import _review_folder_fixture,LEAD
    row,gate,target,*_=_review_folder_fixture()
    context={"health":"read_ok","source_freshness":"verified_same_version","snapshot_sha256":"a"*64,
             "actions":[],"decisions":[],"capacity_state":"confirmed",
             "prospect_records":[{"id":LEAD,"name":row["שם הלקוח"],"range":"'לידים'!A857:AR857"}],
             "lifecycle_by_lead":{LEAD:gate},"lifecycle_review_targets":{LEAD:target}}
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_ENABLED","false")
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE","fixture")
    monkeypatch.setattr(owner_chat.runtime,"enabled",lambda:True)
    monkeypatch.setattr(owner_chat,"load_business_context",lambda:context)
    monkeypatch.setattr(governing_spec,"load_governing_spec",lambda:{"health":"read_ok","revision":"fixture-v1","text":"מדיניות בדיקה בלבד"})
    planner=Mock(side_effect=AssertionError("explicit source gate must not call provider"))
    monkeypatch.setattr(openai_responses,"invoke_owner",planner)
    writer=Mock(wraps=lead_writeback.write_owner_verified_lifecycle_stage)
    monkeypatch.setattr(lead_writeback,"write_owner_verified_lifecycle_stage",writer)
    client=app.test_client();csrf=login(client);cid=new(client,csrf)
    reply=send(client,csrf,cid,"מה חסר כדי לסגור אצל "+row["שם הלקוח"]+"?")
    assert reply.status_code==200,reply.json
    writer.assert_not_called()
    reply=send(client,csrf,cid,"תעד את השלב המאומת")
    assert reply.status_code==409,reply.json
    writer.assert_called_once()
    with app.app_context():
        assert owner_chat._record_lifecycle_reply("תעד את השלב המאומת?",{},context,"ashbelos:owner-console") is None
        assert owner_chat._record_lifecycle_reply("תעד את השלב המאומת",{},context,"ashbelos:owner-telegram") is None
    other=new(client,csrf)
    reply=send(client,csrf,other,"תעד את השלב המאומת")
    assert reply.status_code==422,reply.json
    writer.assert_called_once()
    planner.assert_not_called()


def test_short_read_alias_unique_and_never_used_for_write():
    ctx = {"prospect_records": [
        {"id": "fixture-a", "name": "שם משפחת איתן\nא. קשר: מיכל"},
        {"id": "fixture-b", "name": "שם משפחת אחרת"}]}
    query = "מה עם איתן? מה החסם הבא לסגירה?"
    lead, error = owner_chat._lifecycle_target(ctx, {}, query, selected="איתן", allow_read_alias=True)
    assert lead["id"] == "fixture-a" and error is None
    assert owner_chat._read_lead_matches(query, ctx["prospect_records"]) == [lead]
    assert owner_chat._lifecycle_target(ctx, {}, query, selected="איתן")[0] is None
    ctx["prospect_records"].append({"id": "fixture-c", "name": "איתן נוסף"})
    assert owner_chat._lifecycle_target(ctx, {}, query, selected="איתן", allow_read_alias=True) == (None, "ambiguous")


def test_prospecting_and_followup_plan_keeps_audited_council_and_skips_second_planner(app, monkeypatch):
    from services.integrations import governing_spec
    client = app.test_client()
    csrf = login(client)
    cid = new(client, csrf)
    context = {"health": "read_ok", "snapshot_sha256": "fixture-candidates", "actions": [],
               "decisions": [], "capacity_state": "confirmed", "prospect_records": []}
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE", "isolated_fixture")
    monkeypatch.setattr(owner_chat.runtime, "enabled", lambda: True)
    monkeypatch.setattr(owner_chat, "load_business_context", lambda: context)
    monkeypatch.setattr(governing_spec, "load_governing_spec", lambda: {
        "health": "read_ok", "revision": "spec-one", "text": "fixture"})
    plan = Mock(return_value={"intent": "investigate", "steps": [
        {"intent": "prospecting", "areas": []}, {"intent": "deals"}, {"intent": "tasks"}]})
    monkeypatch.setattr(owner_chat, "_model_answer", plan)
    question = "אתר הזדמנויות עסקיות בשלושת צירי ההכנסה, בדוק את היסטוריית המועמדים והצע צעד הבא. אין ליצור קשר."
    calls = []
    def execute(step, source, ctx, items, item, state, message, **kwargs):
        assert message == question
        calls.append((step["intent"], ctx.get("owner_defer_models", False)))
        return owner_chat._receipt({"event_id": step["intent"]},
            "תוצאת איתור ממקור חי" if step["intent"] == "prospecting" else "תור נפרד ממקור חי")
    monkeypatch.setattr(owner_chat, "_execute_plan", execute)
    review = Mock(side_effect=AssertionError("generic review would lose shortlist"))
    monkeypatch.setattr(owner_chat, "_review_generated_reply", review)
    def event(eid):
        return {"source": "isolated_fixture", "source_ref": "ashbelos:owner-console", "status": "analyzed",
                "facts": {"spec_revision": "spec-one"}, "output": {"independent_auditor": {"passed": True},
                "source_fingerprint": "fixture-candidates", "ai_specialists": {
                    "status": "blocked" if eid == "prospecting" else "deferred_to_final_review",
                    "reason": "coverage_budget_exceeded" if eid == "prospecting" else None}}}
    monkeypatch.setattr(owner_chat.runtime, "get_event", event)
    r = send(client, csrf, cid, question)
    assert r.status_code == 200
    d = r.json["data"]
    assert calls == [("prospecting", False), ("deals", True), ("tasks", True)]
    assert plan.call_count == 1
    review.assert_not_called()
    assert d["intent"] == "business_prospecting"
    assert d["message"].startswith("תוצאת איתור ממקור חי") and "תור נפרד" not in d["message"]
    assert [v["tool"] for v in d["evidence"]["additional_source_results"]] == ["deals", "tasks"]
    assert d["evidence"]["runs"][0]["model_reason"] == "coverage_budget_exceeded"
    assert d["evidence"]["model_status"] == "not_verified"

def test_daily_management_result_read_only_and_unknown_counts():
    from datetime import datetime, timezone
    from scheduler.management_review import read_daily_management_result
    from unittest.mock import Mock

    clock = datetime(2026, 12, 30, 6, 0, tzinfo=timezone.utc)
    runtime = Mock()
    runtime.get_source_event.return_value = None
    result = read_daily_management_result(runtime=runtime, clock=clock)
    assert result["status"] == "not_recorded"
    assert all(a["candidate_count"] is None for a in result["axes"].values())
    runtime.get_source_event.assert_called_once_with("scheduled_management", "daily-plan:2026-12-30")
    runtime.reset_mock()
    runtime.get_source_event.return_value = {
        "id": "fixture-event", "status": "analyzed", "trace_id": "fixture-trace",
        "facts": {"snapshot_sha256": "abc", "source_version": "fixture-version",
                  "spec_revision": "fixture-policy", "tab_digests": {k:"digest" for k in ("לידים","תור עבודה","לוח בקרה")},
                  "lead_review": {k: 0 for k in ("identified_records","active_unclosed_records",
                                    "missing_next_action","missing_followup_date","dated_due_today","dated_overdue")}},
        "output": {"source_fingerprint":"abc","external_execution":False,
                   "independent_auditor":{"passed":True},
                   "departments":{"sales":{}},
                   "source_writeback":{"status":"not_attempted"},
                   "public_opportunity_research":{
                      "status":"screened_read_only","verified_open_rfqs":1,"verified_new_leads":0,
                      "revenue_axis_coverage":{"private_homes":{"status":"research_blocked","reason":"budget","candidate_count":0},
                                               "residential_buildings":{"status":"screened","candidate_count":1}},
                      "candidates":[{"project_name":"Fixture building","city":"Fixture",
                                     "next_action":"Verify RFQ", "private_contact":"not exported"}]}}}
    result = read_daily_management_result(runtime=runtime, clock=clock)
    assert result["qa_passed"] and not result["business_acceptance"]
    assert result["axes"]["private_homes"]["reason"] == "budget"
    assert result["axes"]["private_homes"]["candidate_count"] is None
    assert result["axes"]["referral_partners"]["candidate_count"] is None
    assert result["verified_open_rfqs"] == 1 and result["verified_new_leads"] == 0
    assert result["candidates"][0]["next_action"] == "Verify RFQ"
    assert "private_contact" not in result["candidates"][0]
    runtime.get_source_event.assert_called_once_with("scheduled_management", "daily-plan:2026-12-30")
    assert len(runtime.mock_calls) == 1
    runtime.get_source_event.side_effect = RuntimeError("private detail")
    result = read_daily_management_result(runtime=runtime, clock=clock)
    assert result["status"] == "receipt_unavailable" and "private detail" not in str(result)

