"""Real browser → actual Flask owner routes/SQLite/CEO entry; isolated
model, CRM and policy fixtures. It never uses live credentials or provider."""
from pathlib import Path
from urllib.parse import urlparse
from unittest.mock import Mock
import mimetypes
import os
import shutil
from flask import Flask, send_from_directory
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from playwright.sync_api import sync_playwright

os.environ.update(ENV="test", ENVIRONMENT="test", DATABASE_URL="sqlite:///:memory:",
                  OS_API_KEY="fixture-private-key", ASHBEL_CRM_WRITEBACK_SOURCE="fixture-source")
from api.routes import owner_web, owner_chat
from services.storage import db
from services.storage.models.memory import MemoryModel
from services.storage.models.approval import ApprovalModel
from services.storage.models.message import MessageModel
from services.storage.models.business_event import BusinessEventModel
from services.storage.models.task import TaskModel
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import hashlib
import uuid
from services.integrations import governing_spec

root = Path.cwd()
BASE = "https://owner.test"
calls = []
engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
for table in (MemoryModel, ApprovalModel, MessageModel, BusinessEventModel, TaskModel):
    table.__table__.create(engine)
db.SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
os.environ["ASHBEL_CANONICAL_WHATSAPP_SEND_ENABLED"]=""
fixture_digest=hashlib.sha256("תשובה סינתטית לבדיקה בלבד".encode()).hexdigest()
fixture_approval=str(uuid.uuid5(uuid.NAMESPACE_URL,"ashbel:canonical_reply_draft:fixture:"+fixture_digest))
with db.get_session() as session:
    session.add(ApprovalModel(id=fixture_approval, action="canonical_whatsapp_reply_draft",
        requested_by="canonical_reply_review",risk_level=2,status="pending",
        details={"lead_id":"SYNTHETIC","phone":"972500000001","business_phone":"972552523454",
                 "draft_body":"תשובה סינתטית לבדיקה בלבד","draft_sha256":fixture_digest,
                 "reply_marker":"[fixture-marker]","reply_event_id":"fixture"}))
app = Flask(__name__)
app.register_blueprint(owner_web.bp, url_prefix="/api")
client = app.test_client(use_cookies=False)
owner_chat.runtime.enabled = lambda: True
fixture_clock = datetime.now(ZoneInfo("Asia/Jerusalem"))
fixture_day = fixture_clock.date().isoformat()
fixture_due = (fixture_clock.date() - timedelta(days=1)).isoformat()
fixture_project_id = None
original_event_reader = owner_chat.runtime.get_event
owner_chat.load_business_context = lambda: {
    "health": "read_ok", "snapshot_sha256": "fixture-crm", "actions": [], "as_of_date_il": fixture_day,
    "decisions": [], "capacity_state": "confirmed", "source_freshness": "verified_same_version",
    "lead_review": dict(active_unclosed_records=6, dated_due_today=1, dated_overdue=2,
                        missing_next_action=1, missing_followup_date=0),
    "pipeline_counts": {"חדש":3, "מעקב":1, "אין מענה":1, "בטיפול":0, "הצעה נשלחה":1, "אחר":0},
    "marketing_paused": True,
    "dashboard_metrics": {"status":"source_recorded_only", "metrics": {
        k: dict(label=k, value="לא ידוע", ref="fixture") for k in
        "actual_profit monthly_profit_target contracts collected cashflow revenue expected_collection target_gap".split()}}}
governing_spec.load_governing_spec = lambda: {"health": "read_ok", "revision": "fixture-v1", "text": "10ג. עומק מקצועי ותצוגת מחלקות"}
def model(text, state, context, candidates, item, **kw):
    return {"intent": "answer", "answer": "תשובת מנכ״ל: " + text, "departments": ["finance"]}
owner_chat._model_answer = model
owner_chat._review = Mock(return_value={"intent": "business_review", "event_id": "fixture-event", "message": "בדיקה"})
def fixture_event(eid):
    import hashlib
    if eid == fixture_project_id:
        return original_event_reader(eid)
    if eid == "fixture-focused":
        return {"source":"fixture-source", "source_ref":"ashbelos:owner-console","trace_id":"focus","status":"analyzed",
                "facts":{"spec_revision":"fixture-v1"}, "output":{"source_fingerprint":"fixture-crm",
                "departments":{}, "independent_auditor":{"passed":True}, "ai_specialists":{"status":"not_applicable"},
                "public_opportunity_research":{"status":"screened_read_only","candidates":[],
                "revenue_axis_coverage":{"private_homes":{"status":"structured_source_scanned","candidate_count":0}}}}}
    review = owner_chat._review.call_args
    if review.kwargs.get("question") == "סקירת הנהלה מלאה":
        from services.business_events.ai_specialists import ROLES
        selected = [r for r in ROLES if r != "marketing"]
        revisions = {r: dict(role=r, status="completed_advice_only", provider="openai",
                             model="fixture-model", task_id="revision-"+r,
                             provider_response_id="response-revision-"+r,
                             assessment="בדיקת מחלקה: "+r, next_action="בדיקה פנימית",
                             missing=[], evidence_refs=["A1"], revision_reason="ממצא משותף")
                     for r in selected}
        initial = {r: {**v, "task_id": "initial-"+r, "provider_response_id": "response-initial-"+r,
                       "assessment": "המלצה ראשונה "+r} for r,v in revisions.items()}
        message = "הכרעת הנהלה משולבת אחרי דיון"
        digest = hashlib.sha256(message.encode()).hexdigest()
        return {"source": "fixture-source", "source_ref": "ashbelos:owner-console",
                "trace_id": "fixture-council", "status": "analyzed",
                "facts": {"spec_revision": "fixture-v1", "snapshot_sha256": "fixture-crm",
                          "review_scope": "portfolio", "owner_question": "סקירת הנהלה מלאה",
                          "review_roles": list(ROLES)},
                "output": {"source_fingerprint": "fixture-crm", "external_execution": False,
                           "source_writeback": {"status": "not_attempted"},
                           "departments": {r:{} for r in ROLES}, "independent_auditor": {"passed": True},
                           "ai_specialists": {"status": "qa_verified_advice_only", "external_execution": False,
                               "source_fingerprint": "fixture-crm",
                               "coverage": {"reviewed_refs": ["A1"], "selected_roles": selected,
                                            "requested_roles": list(ROLES), "role_scope": "full_existing_contracts",
                                            "blocked_roles": {"marketing": "marketing_paused"},
                                            "record_scope": "whole_selected_work_records_contact_redacted", "record_digest": "digest"},
                               "specialists": revisions,
                               "qa": {"provider": "openai", "model": "fixture-model", "status": "provider_checked",
                                      "task_id": "council-qa", "provider_response_id": "council-qa-response",
                                      "passed": True, "ceo_passed": True, "ceo_draft_sha256": digest},
                               "deliberation": {"status": "qa_verified_ceo_synthesis", "initial": initial,
                                                "revisions": revisions, "open_questions": [],
                                                "ceo_synthesis": {"status": "completed_proposal_only",
                                                    "provider": "openai", "model": "fixture-model",
                                                    "task_id": "council-ceo", "provider_response_id": "council-ceo-response",
                                                    "message": message, "proposal_sha256": digest, "external_execution": False,
                                                    "revision_task_ids": {r:v["task_id"] for r,v in revisions.items()}}}}}}
    draft_digest = hashlib.sha256(review.args[1]["owner_ceo_draft"].encode()).hexdigest()
    event = {"source": "fixture-source", "source_ref": "ashbelos:owner-console",
             "trace_id": "fixture-trace", "status": "analyzed",
             "facts": {"spec_revision": "fixture-v1", "review_roles": ["finance"], "owner_review_refs": [], "ceo_draft_sha256": draft_digest}, "output": {
                 "source_fingerprint": "fixture-crm",
                 "departments": {"finance": {}}, "independent_auditor": {"passed": True},
                 "ceo_decision": {"review_message": "תוצאה מאומתת מהמקור"},
                 "ai_specialists": {"status": "qa_verified_advice_only",
                 "coverage": {"reviewed_refs": ["A1"], "selected_roles": ["finance"], "record_scope": "whole_selected_work_records_contact_redacted", "record_digest": "digest"},
                 "qa": {"passed": True, "task_id": "fixture-qa",
                        "status": "provider_checked", "provider_response_id": "fixture-qa-response",
                        "model": "fixture-model", "measured_usage": {"output_tokens": 10},
                        "ceo_passed": True, "ceo_draft_sha256": draft_digest},
                 "specialists": {"finance": {"status": "completed_advice_only", "task_id": "fixture-fin",
                                              "next_action": "בדיקה פנימית", "assessment": "חסרים נתוני גבייה",
                                              "missing": ["אסמכתה"], "evidence_refs": ["A1"], "model": "fixture-model",
                                              "provider_response_id": "fixture-fin-response"}}}}}
    roles = list(review.kwargs["roles"])
    event["facts"]["review_roles"] = roles
    out = event["output"]
    out["departments"] = {role: {} for role in roles}
    ai = out["ai_specialists"]
    ai["coverage"]["selected_roles"] = roles
    ai["specialists"] = {role: {**ai["specialists"]["finance"], "task_id": "fixture-" + role,
                                 "provider_response_id": "fixture-response-" + role} for role in roles}
    if review.kwargs.get("question") == "בדיקה במחשב":
        out["public_opportunity_research"]={"status":"screened_read_only","candidates":[
            {"opportunity_id":"f"*64,"project_name":"פרויקט מקור לבדיקה","city":"פתח תקווה","revenue_axis":"private_homes",
             "source_url":"https://www.bonim-beisrael.com/","phase1_decision":"HOLD","next_action":"בירור פנימי","ready_for_approval":False}],
            "revenue_axis_coverage":{"private_homes":{"status":"structured_source_scanned","candidate_count":1}}}
    return event


owner_chat.runtime.get_event = fixture_event
from services.business_events import openai_pilot
openai_pilot.budget_snapshot = lambda: {
    "status": "verified_guard_ledger", "guarded_micro_usd": 4_500_000,
    "guard_limit_micro_usd": 4_750_000, "unsettled_hold_micro_usd": 4_200_000,
    "settled_guard_estimate_micro_usd": 300_000, "research_admission_blocker": "guarded_amount_limit",
    "actual_billing_verified": False}
owner_chat.runtime.get_source_event = lambda source, slot: {
    "id": "fixture-morning-event", "status": "analyzed", "trace_id": "fixture-morning",
    "facts": {}, "output": {
        "public_opportunity_research": {"status": "blocked", "reason": "fixture_budget_gate",
            "revenue_axis_coverage": {"private_homes": {"status": "research_blocked",
                                                        "reason": "fixture_budget_gate", "candidate_count": 0}}}}} \
    if source == "scheduled_management" and slot.startswith("daily-plan:") else None
@app.get("/")
def index():
    return send_from_directory(root/"ui", "index.html")
@app.get("/ui/<path:path>")
def assets(path):
    return send_from_directory(root/"ui", path)

def handle(route):
    req = route.request
    path = urlparse(req.url).path
    headers = req.all_headers()
    if path.startswith("/api/owner/conversations/") and path.endswith("/messages") and "application/json" in headers.get("content-type", ""):
        body = req.post_data_json
        assert not headers.get("x-api-key"), "browser retained key"
        assert headers.get("x-ashbel-csrf")
        calls.append((path.split("/")[4], body["request_id"], body["message"]))
        # Simulate a genuinely lost response AFTER the actual route committed
        # the receipt. The retry must return the stored result, not execute again.
        lost = body["message"] == "כשל רשת" and sum(c[2] == "כשל רשת" for c in calls) == 1
    else:
        lost = False
    res = client.open(path, method=req.method, base_url=BASE,
                      headers=headers, data=req.post_data_buffer or None)
    if lost:
        assert res.status_code == 200
        route.abort()
        return
    route.fulfill(status=res.status_code, headers=dict(res.headers), body=res.get_data())

with sync_playwright() as p:
    browser=p.chromium.launch(executable_path=shutil.which("google-chrome") or shutil.which("chromium") or None,args=["--no-sandbox"])
    ctx=browser.new_context(viewport={"width":393,"height":740},is_mobile=True,has_touch=True)
    page=ctx.new_page()
    page.route("https://owner.test/**",handle)
    errors=[]
    page.on('pageerror',lambda e:errors.append(str(e)))
    page.goto("https://owner.test/")
    page.locator("#apiKeyInput").wait_for()
    page.locator("#apiKeyInput").fill("fixture-private-key")
    page.locator("#apiKeySubmit").click()
    page.locator("#businessChat").wait_for(state="visible")
    page.locator("#chatSend").wait_for(state="visible")
    def message(t):
        page.locator("#chatInput").fill(t)
        page.locator("#chatSend").click()
        page.locator("#chatThread .business-chat-message").filter(has_text="תשובת מנכ״ל: "+t).wait_for()
    message("מה כדאי לעשות אם מפרט השתנה?")
    message("ואם נמתין למדידה?")
    message("תיקון, התכוונתי לוויטרינה")
    first=calls[-1][0]
    assert all(c[0]==first for c in calls)
    assert page.locator("#chatThread").inner_text().count("תשובת מנכ״ל:")==3
    page.locator("#chatReset").click()
    page.get_by_text("מה תרצה לקדם היום?",exact=True).wait_for()
    message("נושא אחר לגמרי")
    assert calls[-1][0]!=first
    assert "ואם נמתין" not in page.locator("#chatThread").inner_text()
    page.reload()
    page.locator("#chatThread .business-chat-message").filter(has_text="תשובת מנכ״ל: נושא אחר לגמרי").wait_for()
    page.locator("#chatInput").fill("כשל רשת")
    page.locator("#chatSend").click()
    page.locator("#chatStatus").get_by_text("החיבור לשרת לא אומת.").wait_for()
    page.locator("#chatSend").click()
    page.locator("#chatThread .business-chat-message").filter(has_text="תשובת מנכ״ל: כשל רשת").wait_for()
    assert calls[-1][1]==calls[-2][1]
    assert owner_chat._review.call_count == 5, owner_chat._review.call_count
    assert page.evaluate("Object.values(localStorage).every(v => !v.includes('fixture-private-key')) && Object.values(sessionStorage).every(v => !v.includes('fixture-private-key'))")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth+1")
    page.locator("#deskOpen").click()
    page.locator("#deskBody").get_by_text("לבדוק תחילה 3", exact=False).wait_for()
    assert "תוצאת הריצה האוטונומית" in page.locator("#deskBody").inner_text()
    assert "fixture_budget_gate" in page.locator("#deskBody").inner_text()
    assert "$4.20" in page.locator("#deskBody").inner_text()
    assert "לא חיוב מאומת" in page.locator("#deskBody").inner_text()
    assert "בתים פרטיים: המחקר נחסם" in page.locator("#deskBody").inner_text()
    assert "0 מועמדויות" not in page.locator("#deskBody").inner_text()
    # Independently exercise the owner-visible durable scoped receipt through
    # the actual authenticated GET, not the chat evidence fixture. Keep the
    # blocked daily occurrence separate and overdue task visible after reload.
    fixture_request = uuid.uuid4().hex
    fixture_task = {"id": "c"*64, "internal_due": fixture_due,
                    "subject": "פרויקט בדיקת איתור יזום", "next_action": "לאמת צורך", "owner": "מכירות"}
    fixture_scoped_candidate = {"opportunity_id": "d"*64, "project_name": "פרויקט בדיקת איתור יזום",
        "city": "פתח תקווה", "revenue_axis": "private_homes", "source_url": "https://www.bonim-beisrael.com/",
        "phase1_decision": "HOLD", "ready_for_approval": False, "next_action": "לאמת צורך",
        "internal_task": fixture_task}
    facts = {"snapshot_sha256":"fixture-crm","source_version":"fixture-version","spec_revision":"fixture-v1",
        "tab_digests":{name:"fixture-digest" for name in ("לידים","תור עבודה","לוח בקרה")},
        "lead_review":{key:0 for key in ("identified_records","active_unclosed_records","missing_next_action",
            "missing_followup_date","dated_due_today","dated_overdue")},
        "review_scope":"prospecting","project_request_id":fixture_request,"request_slot":fixture_day}
    with db.get_session() as session:
        scoped = BusinessEventModel(business_id=owner_chat.runtime.tenant(),source="scheduled_management",
            source_event_id="project-review:"+fixture_request,event_type="source.snapshot",source_ref="fixture-source",
            occurred_at=fixture_clock.isoformat(), fingerprint="fixture-fingerprint", facts=facts,
            status="analyzed",trace_id="fixture-prospecting",output={"source_fingerprint":"fixture-crm",
                "external_execution":False,"independent_auditor":{"passed":True},"departments":{"sales":{}},
                "ceo_decision":{"public_opportunity_tasks":[fixture_task]},"public_opportunity_research":{
                  "status":"screened_read_only","canonical_snapshot_sha256":"fixture-crm","projection_audit":{"passed":True},
                  "revenue_axis_coverage":{"private_homes":{"status":"screened","candidate_count":1}},
                  "candidates":[fixture_scoped_candidate]}})
        session.add(scoped); session.flush(); fixture_project_id=scoped.id
    page.locator("#deskClose").click()
    page.reload()
    page.locator("#chatSend").wait_for(state="visible")
    page.locator("#deskOpen").click()
    page.get_by_text("תוצאת איתור יזום בפרויקט", exact=True).wait_for()
    assert "fixture_budget_gate" in page.locator("#deskBody").inner_text()
    # This is the same candidate in the one overdue task and the scoped card;
    # the daily run has no candidate and is not relabelled as accepted.
    page.get_by_text("באיחור (1)",exact=True).wait_for()
    page.get_by_text("מועמדויות לבירור (1)",exact=True).click()
    page.get_by_text("פרויקט בדיקת איתור יזום · פתח תקווה",exact=False).wait_for()
    assert fixture_due in page.locator("#deskBody").inner_text()
    print("PASS: persisted scoped project receipt and overdue task visible alongside blocked daily receipt, no paid calls or customer data.")
    page.get_by_role("button", name="שיווק ואסטרטגיה", exact=True).click()
    assert "3 חדשות" in page.locator("#deskBody").inner_text()
    assert "שיווק יזום מושהה" in page.locator("#deskBody").inner_text()
    page.get_by_role("button", name="כספים", exact=True).click()
    assert "חסרים נתוני גבייה" in page.locator("#deskBody").inner_text()
    assert "בדיקה פנימית" in page.locator("#deskBody").inner_text()
    assert "fixture-crm" in page.locator("#deskBody").inner_text()
    assert owner_chat._review.call_count == 5  # inspecting stored advice did not rerun it
    fields = page.locator("#deskBody input")
    for i, value in enumerate(["100000", "60000", "0", "15", "14000", "6000", "30000", "35000"]):
        fields.nth(i).fill(value)
    result = page.locator("#deskBody .deskNote").inner_text()
    assert all(t in result for t in ["29,000", "29.0%", "5,000", "20,000"]), result
    fields.nth(4).fill("")
    assert "29,000" not in page.locator("#deskBody").inner_text()
    assert page.evaluate("document.querySelector('#ownerDesk').scrollWidth <= document.querySelector('#ownerDesk').clientWidth+1")
    page.get_by_role("button", name="שאל את המחלקה").click()
    assert not page.locator("#ownerDesk").is_visible()
    assert page.locator("#chatInput").input_value() == "למחלקת כספים: "
    assert owner_chat._review.call_count == 5
    message("למחלקת כספים: איזה נתון חסר כדי להעריך תרומה?")
    assert owner_chat._review.call_args.kwargs["roles"][0] == "finance"
    page.reload()
    page.get_by_text("תשובת מנכ״ל: למחלקת כספים: איזה נתון חסר כדי להעריך תרומה?", exact=True).wait_for()
    page.locator("#deskOpen").click()
    page.get_by_role("button", name="כספים", exact=True).click()
    assert "חסרים נתוני גבייה" in page.locator("#deskBody").inner_text()
    page.locator("#deskClose").click()
    review_count = owner_chat._review.call_count
    page.locator("#chatInput").fill("סקירת הנהלה מלאה")
    page.locator("#chatSend").click()
    page.locator("#chatThread .business-chat-message").filter(has_text="הכרעת הנהלה משולבת אחרי דיון").wait_for()
    assert owner_chat._review.call_count == review_count + 1
    page.reload()
    page.locator("#chatThread .business-chat-message").filter(has_text="הכרעת הנהלה משולבת אחרי דיון").wait_for()
    page.locator("#deskOpen").click()
    page.get_by_role("button", name="שיווק ואסטרטגיה", exact=True).click()
    assert "שיווק מושהה לפי מדיניות העסק — לא הופעל." in page.locator("#deskBody").inner_text()
    assert "בדיקת מחלקה: strategy" in page.locator("#deskBody").inner_text()
    page.get_by_role("button", name="כספים", exact=True).click()
    assert "המלצה ראשונה finance" in page.locator("#deskBody").inner_text()
    assert "ממצא משותף" in page.locator("#deskBody").inner_text()
    assert owner_chat._review.call_count == review_count + 1
    page.get_by_role("button", name="אישורי תשובות", exact=True).click()
    page.get_by_text("תשובה סינתטית לבדיקה בלבד", exact=True).wait_for()
    assert "השליחה החיצונית כבויה" in page.locator("#deskBody").inner_text()
    page.get_by_role("button", name="אשר טיוטה בלבד", exact=True).click()
    page.get_by_text("טיוטה מאושרת", exact=True).wait_for()
    assert page.get_by_role("button", name="שלח את התשובה המאושרת", exact=True).count()==0
    with db.get_session() as session:
        assert session.get(ApprovalModel,fixture_approval).status=="approved"
        assert session.query(MessageModel).count()==0
    page.locator("#deskClose").click()
    from PIL import Image
    from io import BytesIO
    image = BytesIO()
    Image.new("RGB", (120, 80), "white").save(image, "PNG")
    with page.expect_file_chooser() as picker:
        page.locator("#chatAttach").click()
    picker.value.set_files({"name": "plan.png", "mimeType": "image/png", "buffer": image.getvalue()})
    page.get_by_text("אין פענוח חזותי מאומת", exact=False).wait_for()
    page.reload()
    page.get_by_text("אין פענוח חזותי מאומת", exact=False).wait_for()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth+1")
    page.locator("#chatLogout").click()
    page.locator("#apiKeyInput").wait_for(state="visible")
    assert page.locator("#businessChat").is_hidden()
    # Desktop login, new conversation. Same fixture only.
    page.set_viewport_size({"width":1280,"height":800})
    page.locator("#apiKeyInput").fill("fixture-private-key")
    page.locator("#apiKeySubmit").click()
    page.locator("#chatInput").wait_for(state="visible")
    message("בדיקה במחשב")
    page.locator("#deskOpen").click()
    page.get_by_role("button", name="הנדסה ורכש", exact=True).click()
    assert "מפעל חלופי" in page.locator("#deskBody").inner_text()
    page.get_by_role("button", name="אישורי תשובות", exact=True).click()
    page.get_by_text("טיוטה מאושרת", exact=True).wait_for()
    assert page.get_by_role("button", name="שלח את התשובה המאושרת", exact=True).count()==0
    page.locator("#deskClose").click()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth+1")
    # Click through the actual authenticated browser composer and deterministic
    # source-focus routing; the source engine is isolated, not a live request.
    os.environ["ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS"]="bonim-beisrael.com"
    os.environ["ASHBEL_OPPORTUNITY_AREAS"]="פתח תקווה"
    from api.middleware import ok
    original_review=owner_chat._business_review
    focused=Mock(side_effect=lambda *a,**k:ok({"message":"סריקת מקור ממוקדת — fixture", "event_id":"fixture-focused"}))
    owner_chat._business_review=focused
    original_model=owner_chat._model_answer
    owner_chat._model_answer=Mock(side_effect=AssertionError("source focus must not invoke planner"))
    page.locator(".chat-evidence").last.locator("summary").first.click()
    page.get_by_text("מועמדויות לבירור (1)",exact=True).last.click()
    with page.expect_response(lambda r: r.url.endswith("/messages") and r.request.method=="POST") as focus_response:
        page.get_by_role("button",name="חפש עוד במקור",exact=True).last.click()
    assert focus_response.value.status==200
    focus_data=focus_response.value.json()["data"]
    assert "סריקת מקור ממוקדת — fixture" in focus_data["message"],focus_data["message"]
    page.get_by_text("סריקת מקור ממוקדת — fixture",exact=False).last.wait_for()
    assert focused.call_count==1 and focused.call_args.kwargs["question"]=="אתר הזדמנויות חדשות בתים פרטיים במקור www.bonim-beisrael.com"
    assert owner_chat._model_answer.call_count==0
    owner_chat._model_answer=original_model
    owner_chat._business_review=original_review
    print("PASS: source-focus button submits through existing authenticated chat, no planner call.")
    # Short, real-world owner questions through the actual source-only
    # lifecycle adapter and durable web conversation; no provider calls or
    # synthetic customer row inserted into any live source.
    from services.business_events import lifecycle as lifecycle_service
    from services.business_events.lifecycle import canonical_lifecycle,lifecycle_review_target
    original_context = owner_chat.load_business_context
    lifecycle_row={"_row":42,"מזהה ליד":"SYNTHETIC-CASE","שם הלקוח":"משפחת בדיקה",
                   "סטטוס":"מעקב","סיכום ומעקב":"אישור קבלת ההצעה.",
                   "מצב הצעת מחיר":"אישור קבלת ההצעה.","סכום הצעה":"64000",
                   "קישור לתיקיית לקוח":"https://drive.google.com/drive/folders/fixture-client-folder-001",
                   "הערות / מעקב מקור":"","פעולה הבאה":"להמתין לסיום שלד","תאריך פעולה":"31/01/2027"}
    lifecycle=canonical_lifecycle(lifecycle_row,"fixture-canonical-sheet-id","a"*64,
                                  "2026-12-27T12:00:00+00:00",snapshot_complete=True)
    owner_chat.load_business_context=lambda:{**original_context(),"snapshot_sha256":"a"*64,
        "prospect_records":[{"id":"SYNTHETIC-CASE","name":"משפחת בדיקה"}],
        "lifecycle_by_lead":{"SYNTHETIC-CASE":lifecycle},
        "lifecycle_review_targets":{"SYNTHETIC-CASE":lifecycle_review_target(lifecycle_row,lifecycle)}}
    fixture_folder="fixture-client-folder-001"
    fixture_doc="fixture-client-document-001"
    fixture_text="הצעת בדיקה בלבד; לא חתימה".encode()
    def fixture_drive(context,operation):
        def listing(parent):
            assert parent==fixture_folder
            return {"files":[{"id":fixture_doc,"name":"הצעת מחיר לבדיקת מקור.txt",
                "mimeType":"text/plain","parents":[fixture_folder],"version":"1","trashed":False}]}
        def read(file_id,folder,budget,retain=False):
            assert file_id==fixture_doc and folder==fixture_folder and retain
            return {"status":"read_ok","folder_verified":True,"version":"1","mime":"text/plain",
                "bytes":len(fixture_text),"sha256":hashlib.sha256(fixture_text).hexdigest(),"content":fixture_text}
        return operation(listing,read)
    lifecycle_service._with_lifecycle_drive=fixture_drive
    prior_calls=owner_chat._review.call_count
    page.set_viewport_size({"width":393,"height":740})
    page.locator("#chatReset").click()
    # The old conversation may still have the same welcome bubble while
    # openNew() awaits the API. Wait for cleared history AND enabled composer.
    page.wait_for_function("""()=>!document.querySelector('#chatSend').disabled &&
               !document.querySelector('#chatThread .business-chat-message.owner')""")
    page.get_by_text("מה תרצה לקדם היום?",exact=True).wait_for()
    questions=("מה חסר כדי לסגור אצל משפחת בדיקה?", "הוא שילם?", "נחתם?", "אפשר להתחיל ייצור?", "כמה נכנס?", "בדוק אסמכתאות")
    for index,question in enumerate(questions,1):
        page.locator("#chatInput").fill(question)
        with page.expect_response(lambda response: "/api/owner/conversations/" in response.url
                                  and response.url.endswith("/messages") and response.request.method=="POST") as pending:
            page.locator("#chatSend").click()
        response=pending.value
        assert response.status==200, (question,response.status,response.text()[:500])
        receipt=response.json()["data"]
        assert receipt["evidence"]["lifecycle"]["lead_id"]=="SYNTHETIC-CASE", (question,receipt)
        page.wait_for_function("""(expected)=>!document.querySelector('#chatSend').disabled &&
             Array.from(document.querySelectorAll('#chatThread .business-chat-message:not(.owner)')).at(-1)?.textContent===expected""",
             arg=receipt["message"])
        assert page.locator("#chatThread .business-chat-message.owner").count()==index
        assert "גבייה ורווח בפועל לא אומתו" in page.locator("#chatThread .business-chat-message").last.inner_text()
        assert "הצעד הבא" in page.locator("#chatThread .business-chat-message").last.inner_text()
        assert "64000" not in page.locator("#chatThread .business-chat-message").last.inner_text()
        if index==1:
            assert "להמתין לסיום שלד" in receipt["message"] and "31/01/2027" in receipt["message"]
        if question=="בדוק אסמכתאות":
            proof=receipt["evidence"]["lifecycle"]["document_check"]
            assert proof["text_read_count"]==1 and proof["source_write"] is False
            assert "הצעת מחיר לבדיקת מקור.txt" in page.locator("#chatThread .business-chat-message").last.inner_text()
    assert owner_chat._review.call_count==prior_calls
    page.reload()
    page.get_by_text("גבייה ורווח בפועל לא אומתו",exact=False).last.wait_for()
    assert page.locator("#chatThread .business-chat-message.owner").count()==len(questions)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth+1")
    # Test actual browser transport: active conversation crosses the original
    # two-hour boundary, retains turns, then requires an explicit reset once idle.
    original_clock = owner_web._now
    tick = [original_clock() + 7190]
    owner_web._now = lambda: tick[0]
    page.reload()
    page.get_by_text("גבייה ורווח בפועל לא אומתו", exact=False).last.wait_for()
    page.locator("#chatInput").fill("מה הצעד הבא?")
    with page.expect_response(lambda r: r.url.endswith("/messages") and r.request.method=="POST") as sent:
        page.locator("#chatSend").click()
    assert sent.value.status == 200
    page.wait_for_function("!document.querySelector('#chatSend').disabled")
    tick[0] += 20
    page.reload()
    page.get_by_text("גבייה ורווח בפועל לא אומתו", exact=False).last.wait_for()
    assert page.locator("#chatThread .business-chat-message.owner").count() == len(questions)+1
    tick[0] += 7201
    page.reload()
    page.wait_for_function("document.querySelector('#chatStatus').textContent.includes('פג זמן ההמתנה')")
    assert page.locator("#chatSend").is_disabled()
    owner_web._now = original_clock
    assert not errors, errors
    print("PASS: short owner lifecycle questions, source receipt, context and reload, without provider invocation.")
    print("PASS: real mobile and desktop browser UI; auth, free text, follow-up, correction, new context, reload, same-ID transport retry, full-council synthesis, blocked department, restored role evidence, no stored key, logout. ACTUAL OWNER ROUTES AND SQLITE; CRM/POLICY/MODEL FIXTURES ONLY.")
    browser.close()

