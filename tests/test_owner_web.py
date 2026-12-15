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


@pytest.mark.parametrize("intent", ["answer", "revision"])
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
    model = Mock(return_value={"intent": intent, "answer": "המלצה לדוגמה", "departments": ["finance"]})
    monkeypatch.setattr(owner_chat, "_model_answer", model)
    review = Mock(return_value={"intent": "business_review", "event_id": "fixture-event", "message": "review"})
    monkeypatch.setattr(owner_chat, "_review", review)
    import hashlib
    draft_digest = hashlib.sha256("המלצה לדוגמה".encode()).hexdigest()
    event = {"source": "isolated_fixture", "source_ref": "ashbelos:owner-console",
             "trace_id": "fixture-trace", "status": "analyzed", "output": {
                 "departments": {"finance": {}}, "independent_auditor": {"passed": True},
                 "ceo_decision": {"review_message": "תוצאה מאומתת מהמקור"},
                 "ai_specialists": {"status": "qa_verified_advice_only",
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
    assert "המלצה לדוגמה" in r.json["data"]["message"]
    assert evidence["runs"][0]["qa_task_id"] == "fixture-qa"
    assert evidence["runs"][0]["qa_provider_response_id"] == "fixture-qa-response"
    assert evidence["runs"][0]["specialists"][0]["provider_response_id"] == "fixture-fin-response"
    assert r.json["data"]["message"] == "המלצה לדוגמה"
    assert evidence["runs"][0]["specialists"][0]["verified_next_action"] == "בדיקה פנימית"
    assert review.call_args.args[1]["owner_ceo_draft"] == "המלצה לדוגמה"
    assert review.call_args.kwargs["source_ref"] == "ashbelos:owner-console"
    policy.return_value = {"health": "read_ok", "revision": "spec-two", "text": "fixture changed"}
    event["output"]["ai_specialists"]["qa"]["ceo_passed"] = False
    second = send(client, csrf, cid, "ואם המחיר לא סופי?").json["data"]
    assert second["evidence"]["spec_revision"] == "spec-two"
    assert second["evidence"]["ceo_draft_status"] == "not_verified"
    assert "המלצה לדוגמה" not in second["message"] and "תוצאה מאומתת מהמקור" in second["message"]
    policy.return_value = {"health": "unavailable"}
    assert send(client, csrf, cid, "מה השתנה?").status_code == 503
    assert model.call_count == 2
    live.return_value = {"health": "unavailable"}
    assert send(client, csrf, cid, "אפשר להתקדם?").status_code == 503
    assert model.call_count == 2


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
    from routing.model_router import model_router
    model = Mock(return_value='{"intent":"answer","answer":"העסקאות נפרדות"}')
    monkeypatch.setattr(model_router, "call_model", model)
    response = owner_chat._model_answer("ומה לגבי העסקה האחרת?", {},
                {"owner_model_deadline": time.monotonic() + 90}, [], None)
    assert response["answer"] == "העסקאות נפרדות"
    assert model.call_args.kwargs["output_schema"] == owner_chat._OWNER_PLAN_SCHEMA
    assert "investigate" in owner_chat._OWNER_PLAN_SCHEMA["properties"]["intent"]["enum"]
