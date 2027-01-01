"""Authenticated browser transport for the existing owner CEO engine.

Use the existing DB memory table for ephemeral sessions, scoped conversations
and durable claims. No browser-supplied previous event IDs or business facts
are trusted as context. A lost response never replays an uncertain write.
"""
from datetime import datetime, timezone, timedelta
import hashlib
import hmac
import os
import re
import secrets
import time
import uuid
from flask import Blueprint, request
from api.middleware import _error, ok, _norm_key
from memory.memory_store import MemoryStore

bp = Blueprint("owner_web", __name__)
COOKIE = "__Host-ashbel_owner"
SESSION_SECONDS = 8 * 3600
CONVERSATION_SECONDS = 2 * 3600
MAX_REQUESTS = 200
NS_SESSION = "ashbel:owner-web:session"
NS_CHAT = "ashbel:owner-web:conversation"


def _now():
    return int(time.time())


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _row_id(namespace, key):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, namespace + ":" + key))


def _key():
    return _norm_key(os.getenv("OS_API_KEY", ""))


def _proof(token):
    return hmac.new(_key().encode(), ("owner-web:" + token).encode(), hashlib.sha256).hexdigest()


def _origin_allowed():
    # SameSite + a non-simple CSRF header. Also reject cross-origin requests
    # even if a permissive CORS policy exists elsewhere in the legacy API.
    origin = request.headers.get("Origin")
    if request.headers.get("Sec-Fetch-Site") == "cross-site":
        return False
    return not origin or origin == "https://" + request.host


def _response(data, status=200):
    response, status = ok(data, status)
    response.headers["Cache-Control"] = "no-store"
    return response, status


def _failure(message, status):
    response, status = _error(message, status)
    response.headers["Cache-Control"] = "no-store"
    return response, status


def _auth(mutate=False):
    token = request.cookies.get(COOKIE, "")
    if not token or len(token) != 43 or not _key() or not _origin_allowed():
        return None
    record = MemoryStore.strict_read(NS_SESSION, _row_id(NS_SESSION, _digest(token)))
    if not record:
        return None
    state, _ = record
    if state.get("expires", 0) <= _now() or not hmac.compare_digest(
            state.get("proof", ""), _proof(token)):
        return None
    if mutate and not hmac.compare_digest(
            request.headers.get("X-Ashbel-CSRF", "").encode(), state.get("csrf", "").encode()):
        return None
    return _digest(token), state


@bp.post("/owner/session")
def login():
    key = _key()
    supplied = _norm_key(request.headers.get("X-API-Key", ""))
    if not key or not supplied or not hmac.compare_digest(key.encode(), supplied.encode()) or not _origin_allowed():
        return _failure("ההתחברות לא אומתה.", 401)
    try:
        # Opportunistic TTL cleanup on login; no additional timer or queue.
        now = datetime.now(timezone.utc)
        MemoryStore.strict_prune(NS_SESSION, now - timedelta(seconds=SESSION_SECONDS))
        MemoryStore.strict_prune(NS_CHAT, now - timedelta(seconds=SESSION_SECONDS))
        old = _auth()
        if old:
            MemoryStore.strict_delete(NS_SESSION, _row_id(NS_SESSION, old[0]))
        token = secrets.token_urlsafe(32)
        state = {"proof": _proof(token), "csrf": secrets.token_urlsafe(32),
                 "expires": _now() + SESSION_SECONDS}
        MemoryStore.strict_create(NS_SESSION, _row_id(NS_SESSION, _digest(token)), state)
        response, status = _response({"csrf": state["csrf"], "expires": state["expires"]})
        response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True,
                            secure=True, samesite="Strict", path="/")
        return response, status
    except Exception:
        return _failure("לא ניתן לאמת את החיבור כרגע.", 503)


@bp.get("/owner/session")
def session_status():
    try:
        auth = _auth()
        if not auth:
            return _failure("נדרשת התחברות.", 401)
        return _response({"csrf": auth[1]["csrf"], "expires": auth[1]["expires"]})
    except Exception:
        return _failure("לא ניתן לאמת את החיבור כרגע.", 503)


@bp.delete("/owner/session")
def logout():
    try:
        auth = _auth(mutate=True)
        if not auth:
            return _failure("נדרשת התחברות.", 401)
        MemoryStore.strict_delete(NS_SESSION, _row_id(NS_SESSION, auth[0]))
        response, status = _response({"logged_out": True})
        response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="Strict")
        return response, status
    except Exception:
        return _failure("לא ניתן לאמת התנתקות כרגע.", 503)


def _valid_id(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value, version=4)) == value
    except (ValueError, TypeError, AttributeError):
        return False


def _chat_id(owner, conversation):
    return _row_id(NS_CHAT, owner + ":" + conversation)


def _public_turn(text, data):
    return {"user": text[:1800], "assistant": data["message"],
            "evidence": data.get("evidence", {})}


def _history_turns(state):
    # Successful replies already live in the durable idempotency receipts.
    # Display their complete original content, not the bounded model context.
    turns = []
    for turn in state["turns"]:
        if "receipt_id" in turn:
            receipt = state["receipts"][turn["receipt_id"]]
            if receipt["status"] != 200 or receipt["hash"] != _digest(turn["user"]):
                raise ValueError("invalid_history_receipt")
            turns.append(_public_turn(turn["user"], receipt["data"]))
        elif len(turn.get("assistant", "")) == 4096:
            # Pre-upgrade inline history may be truncated. Recover only an
            # unambiguous exact receipt; never join two different answers.
            matches = [r["data"] for r in state["receipts"].values()
                       if r["status"] == 200 and r["hash"] == _digest(turn["user"])
                       and r["data"]["message"][:4096] == turn["assistant"]
                       and r["data"].get("evidence", {}) == turn.get("evidence", {})]
            if matches and all(m == matches[0] for m in matches):
                turns.append(_public_turn(turn["user"], matches[0]))
            else:
                turns.append({**turn, "assistant": turn["assistant"] +
                              "\n\n[תשובה קודמת עשויה להיות חלקית; לא אומתה השלמתה.]"})
        else:
            turns.append(turn)
    return turns


@bp.post("/owner/conversations")
def new_conversation():
    try:
        auth = _auth(mutate=True)
        if not auth:
            return _failure("נדרשת התחברות.", 401)
        identifier = str(uuid.uuid4())
        state = {"expires": min(auth[1]["expires"], _now() + CONVERSATION_SECONDS),
                 "context": {}, "receipts": {}, "turns": []}
        MemoryStore.strict_create(NS_CHAT, _chat_id(auth[0], identifier), state)
        return _response({"conversation_id": identifier, "turns": []}, 201)
    except Exception:
        return _failure("לא ניתן לפתוח שיחה כרגע.", 503)


@bp.get("/owner/conversations/<identifier>")
def read_conversation(identifier):
    try:
        auth = _auth()
        if not auth:
            return _failure("נדרשת התחברות.", 401)
        record = (MemoryStore.strict_read(NS_CHAT, _chat_id(auth[0], identifier))
                  if _valid_id(identifier) else None)
        if not record or record[0].get("expires", 0) <= _now():
            return _failure("השיחה אינה זמינה או פג זמן ההמתנה. לפתיחת שיחה חדשה יש לאשר שלא נותרה פעולה קודמת לא מאומתת.", 404)
        state = record[0]
        return _response({"conversation_id": identifier, "turns": _history_turns(state),
                          "pending": bool(state.get("pending"))})
    except Exception:
        return _failure("לא ניתן לקרוא את השיחה כרגע.", 503)


@bp.post("/owner/conversations/<identifier>/messages")
def send_message(identifier):
    try:
        auth = _auth(mutate=True)
        if not auth:
            return _failure("נדרשת התחברות.", 401)
        upload = None
        if request.mimetype == "multipart/form-data":
            limit = 5 * 1024 * 1024
            if not request.content_length or request.content_length > limit + 65536:
                return _failure("יש לצרף קובץ אחד עד 5MB.", 413)
            if (list(request.files) != ["document"] or len(request.files.getlist("document")) != 1
                    or list(request.form) != ["request_id"] or len(request.form.getlist("request_id")) != 1):
                return _failure("יש לצרף מסמך יחיד לבדיקה.", 400)
            rid = request.form["request_id"]
            file = request.files["document"]
            extension = (file.filename or "").rpartition(".")[2].lower()
            upload = file.stream.read(limit + 1)
            if extension not in ("pdf", "png", "jpg", "jpeg") or not 0 < len(upload) <= limit:
                return _failure("נדרש PDF, PNG או JPEG עד 5MB.", 400)
            fingerprint = hashlib.sha256(upload).hexdigest()
            text = f"בדיקת מפרט {extension.upper()} · {fingerprint[:12]}"
        else:
            body = request.get_json(silent=True)
            if not isinstance(body, dict):
                return _failure("הודעה חסרה.", 400)
            text, rid = body.get("message"), body.get("request_id")
        if (not isinstance(text, str) or not 1 <= len(text.strip()) <= 1800
                or not _valid_id(rid) or not _valid_id(identifier)):
            return _failure("הודעה או מזהה לא תקינים.", 400)
        text = text.strip()
        key = _chat_id(auth[0], identifier)
        record = MemoryStore.strict_read(NS_CHAT, key)
        if not record or record[0].get("expires", 0) <= _now():
            return _failure("השיחה אינה זמינה או פג זמן ההמתנה. לפתיחת שיחה חדשה יש לאשר שלא נותרה פעולה קודמת לא מאומתת.", 404)
        state, version = record
        digest = _digest(text)
        receipt = state["receipts"].get(rid)
        if receipt:
            if (receipt["hash"] != digest or
                    receipt.get("file_hash") != (fingerprint if upload is not None else None)):
                return _failure("מזהה ההודעה כבר שויך לתוכן אחר.", 409)
            # A valid replay is activity but never re-dispatches. Avoid
            # touching an uncertain pending claim or racing its final CAS.
            if not state.get("pending"):
                state["expires"] = min(auth[1]["expires"], _now() + CONVERSATION_SECONDS)
                MemoryStore.strict_cas(NS_CHAT, key, version, state)
            response, status = _response(receipt["data"]) if receipt["status"] == 200 else _failure(
                receipt["error"], receipt["status"])
            return response, status
        if state.get("pending"):
            return _failure("הודעה קודמת עדיין בבדיקה, או שתוצאתה טרם אומתה. אין לשלוח אותה שוב בשיחה חדשה.", 409)
        if len(state["receipts"]) >= MAX_REQUESTS:
            return _failure("השיחה הגיעה למגבלת ההקשר. פתח שיחה חדשה.", 409)
        # Claim via DB compare-and-swap before any potentially costly tool call
        # or write. A crash leaves this scope blocked; never repeat blindly.
        state["expires"] = min(auth[1]["expires"], _now() + CONVERSATION_SECONDS)
        state["pending"] = {"id": rid, "hash": digest}
        if not MemoryStore.strict_cas(NS_CHAT, key, version, state):
            return _failure("השיחה השתנתה. נסה לבדוק את ההודעה הקיימת.", 409)
        context = {**state["context"], "delivery_id": "owner-web-" + key + "-" + rid}
    except Exception:
        return _failure("לא ניתן לאמת את מצב ההודעה.", 503)

    try:
        if upload is not None:
            from skills.document_intelligence import review_owner_spec
            try:
                summary = review_owner_spec(upload, extension)
                response, status = ok(summary)
            except Exception:
                response, status = _error("הקובץ לא פוענח במלואו. נדרש PDF תקין עד 50 עמודים או תמונה עד 25 מגה־פיקסל. אין תמחור.", 400)
        else:
            from api.routes.owner_chat import respond
            response, status = respond(text, context, source_ref="ashbelos:owner-console")
        result = response.get_json()
        if status == 200 and isinstance(result.get("data"), dict):
            data = result["data"]
            if not isinstance(data.get("message"), str):
                raise ValueError("missing_reply")
            # Context derives only from server responses. Fresh live CRM/spec
            # remain authoritative; transient user text is never business data.
            update_context = state["context"]
            update_context["last_intent"] = data.get("intent")
            if upload is None and data.get("intent") != "business_conversation_fallback":
                if "subject" in data:
                    update_context["subject"] = data["subject"]
                for field in ("last_queue", "task_seen", "task_offset", "call_offset", "call_exclude"):
                    if field in data:
                        update_context[field] = data[field]
                update_context["last_request"] = text[:1800]
                update_context["last_answer"] = data["message"][:4096]
                turns = update_context.get("turns", [])[-5:]
                update_context["turns"] = turns + [{"user": text[:1800], "assistant": data["message"][:1600]}]
            public = {k: data[k] for k in ("message", "intent", "evidence", "subject", "crm_cell")
                      if k in data}
            receipt = {"hash": digest, "status": 200, "data": public}
            state["turns"] = (state["turns"] + [{"user": text, "receipt_id": rid}])[-12:]
        else:
            # An explicit engine error is a recorded outcome, not a success.
            # Source failures are safe to retry with a new request after recovery.
            state["context"]["last_intent"] = None
            receipt = {"hash": digest, "status": status, "error": result.get("error") or "הפעולה לא אומתה."}
            if status == 422:
                recent = state["context"].get("turns", [])[-5:]
                state["context"]["turns"] = recent + [{"user": text[:1800], "assistant": receipt["error"][:1600]}]
                state["turns"] = (state["turns"] + [{"user": text[:1800], "assistant": receipt["error"][:1600]}])[-12:]
        if upload is not None:
            receipt["file_hash"] = fingerprint
        state["receipts"][rid] = receipt
        state.pop("pending")
        state["expires"] = min(auth[1]["expires"], _now() + CONVERSATION_SECONDS)
        if not MemoryStore.strict_cas(NS_CHAT, key, version + 1, state):
            raise RuntimeError("receipt_not_stored")
        if receipt["status"] == 200:
            return _response(receipt["data"])
        return _failure(receipt["error"], receipt["status"])
    except Exception:
        # Never clear an uncertain claim. The existing CRM/event ledger is
        # where the owner/QA must verify whether a write actually took place.
        return _failure("תוצאת הפעולה טרם אומתה. אין לשלוח שוב; יש לבדוק את הרשומה הקיימת.", 503)


@bp.get("/owner/subscription-review")
def owner_subscription_review_pending():
    if not _auth():
        return _failure("נדרשת התחברות מאומתת.",401)
    from services.business_events.subscription_review import pending_packets
    return _response(pending_packets())


@bp.post("/owner/subscription-review")
def owner_subscription_review_submit():
    if not _auth(mutate=True):
        return _failure("נדרשת התחברות מאומתת.",401)
    data=request.get_json(silent=True)
    if (not isinstance(data,dict) or set(data)!={"task_id","receipt","confirm_independent_subscription_review"}
            or data.get("confirm_independent_subscription_review") is not True
            or not isinstance(data.get("task_id"),str)):
        return _failure("נדרש אישור מפורש לאחר בדיקת עבודת סוכני המנוי.",400)
    from services.business_events.subscription_review import submit_review
    try:
        return _response(submit_review(data["task_id"],data["receipt"],attested_by="authenticated_owner",confirmed=True))
    except ValueError as exc:
        return _failure(str(exc),409)
    except Exception:
        return _failure("אסמכתת הביקורת לא אומתה.",503)


@bp.get("/owner/overview")
def owner_overview():
    """No writes, conversation mutation or model invocation on dashboard reads."""
    try:
        if not _auth():
            return _failure("נדרשת התחברות.", 401)
        from api.routes.owner_chat import load_business_context
        from services.integrations.governing_spec import load_governing_spec
        from services.business_events.owner_decisions import overview, rejected_opportunities, outstanding_public_tasks
        from scheduler.management_review import read_daily_management_result, read_project_prospecting_result
        from services.business_events.general_subscription_review import owner_overview_reviews
        context=load_business_context()
        policy=load_governing_spec()
        result = overview(context, policy,outstanding=outstanding_public_tasks(context.get("as_of_date_il")))
        # Reuse the persisted event; no model, source research, write or new scheduler.
        from services.business_events.openai_pilot import budget_snapshot
        from services.integrations.calendar import read_owner_day
        return _response({**result, "rejected_opportunities":rejected_opportunities(), "calendar": read_owner_day(result["date"]), "daily_management_result": read_daily_management_result(),
                          "project_prospecting_result": read_project_prospecting_result(), "pilot_budget": budget_snapshot(),
                          "general_subscription_reviews":owner_overview_reviews(context,policy)})
    except Exception:
        return _failure("לא ניתן לאמת את נתוני ההנהלה או את סעיף 10ג. נסה לרענן.", 503)


@bp.get("/owner/reply-approvals")
def owner_reply_approvals():
    """Read only the existing canonical reply approvals and message receipts."""
    try:
        if not _auth():
            return _failure("נדרשת התחברות.", 401)
        import json
        from services.storage.db import get_session
        from services.storage.models.approval import ApprovalModel
        from services.storage.models.message import MessageModel
        from services.integrations.verified_lead_intake import BUSINESS_PHONE
        from services.integrations.first_contact_transport import activated
        enabled = activated()
        with get_session() as session:
            approvals = (session.query(ApprovalModel)
                         .filter_by(action="canonical_whatsapp_reply_draft", requested_by="canonical_reply_review")
                         .filter(ApprovalModel.status.in_(["pending", "approved"]))
                         .order_by(ApprovalModel.created_at.desc()).limit(50).all())
            # Bounded, recent receipt lookup for existing approvals which predate
            # provider IDs in UI. Do not mint or alter receipts on this read.
            receipts = {}
            fresh_markers = set()
            if approvals:
                for message in (session.query(MessageModel)
                                .filter_by(channel="whatsapp", direction="inbound", status="received")
                                .order_by(MessageModel.created_at.desc()).limit(200).all()):
                    if not message.provider_message_id:
                        continue
                    if message.id != str(uuid.uuid5(uuid.NAMESPACE_URL,
                                          "ashbel:whatsapp:inbound:" + message.provider_message_id)):
                        continue
                    meta = json.loads(message.raw_payload or "{}")
                    if meta.get("display_phone") != BUSINESS_PHONE:
                        continue
                    timestamp = meta.get("provider_timestamp")
                    marker = "[ashbel-wa-reply:" + _digest(message.provider_message_id) + "]"
                    receipts[marker] = message.provider_message_id
                    if type(timestamp) is int and 0 <= _now() - timestamp < 86340:
                        fresh_markers.add(marker)
            items = []
            for approval in approvals:
                details = approval.details or {}
                if not isinstance(details, dict):
                    continue
                marker = details.get("reply_marker", "")
                if not isinstance(marker, str) or not marker:
                    continue
                message_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "ashbel:whatsapp:outbound-reply:" + marker))
                prior = session.get(MessageModel, message_id)
                prior_meta = json.loads(prior.raw_payload or "{}") if prior else {}
                crm_verified = (prior_meta.get("approval_id")==approval.id
                                and prior_meta.get("crm_note_status")=="verified")
                items.append({"id": approval.id, "status": approval.status,
                              "lead_id": details.get("lead_id"), "phone": details.get("phone"),
                              "business_phone": details.get("business_phone"),
                              "draft_body": details.get("draft_body"), "draft_sha256": details.get("draft_sha256"),
                              "provider_message_id": receipts.get(marker),
                              "attempt_status": prior.status if prior else None,
                              "crm_note_verified": crm_verified,
                              "can_reconcile": bool(prior and prior.status in ("sent","delivered","read")
                                                    and prior_meta.get("approval_id")==approval.id
                                                    and not crm_verified and marker in receipts),
                              "can_request_send": bool(enabled and approval.status == "approved"
                                                       and marker in fresh_markers and not prior)})
            return _response({"approvals": items, "send_enabled": enabled})
    except Exception:
        return _failure("לא ניתן לאמת את האישורים כרגע.", 503)


@bp.post("/owner/reply-approvals/<approval_id>")
def owner_reply_approval(approval_id):
    """Owner session + CSRF; reviewing a draft never executes it."""
    try:
        if not _auth(mutate=True):
            return _failure("נדרשת התחברות.", 401)
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or data.get("action") not in ("approve", "deny", "send", "reconcile"):
            return _failure("בקשת אישור לא תקינה.", 400)
        from services.storage.db import get_session
        from services.storage.models.approval import ApprovalModel
        with get_session() as db:
            approval = db.get(ApprovalModel, approval_id)
            if (not approval or approval.action != "canonical_whatsapp_reply_draft"
                    or approval.requested_by != "canonical_reply_review"
                    or not isinstance(approval.details, dict)
                    or not data.get("draft_sha256")
                    or data["draft_sha256"] != approval.details.get("draft_sha256")):
                return _failure("הטיוטה המדויקת לא אומתה.", 409)
            if data["action"] == "send" and (approval.status != "approved"
                    or data.get("confirm_send") is not True or data.get("confirm_customer_consent") is not True):
                return _failure("נדרש אישור טיוטה ואישור שליחה והסכמה מפורשים.", 409)
            if data["action"] == "reconcile" and approval.status != "approved":
                return _failure("אין אישור מתאים לתיעוד.", 409)
        if data["action"] in ("send","reconcile"):
            from services.integrations.verified_lead_intake import canonical_whatsapp_intake
            result = canonical_whatsapp_intake({**data, "approval_id": approval_id, "reviewed": True},
                                               reply=True, send=True)
            # Return observed status even when unverified; the UI must never
            # turn a lost response into an automatic second send.
            return _response(result)
        from services.storage.repositories.approval_repo import ApprovalRepository
        status = "approved" if data["action"] == "approve" else "denied"
        result = ApprovalRepository().resolve(approval_id, status=status, resolved_by="owner")
        if not result:
            return _failure("האישור כבר טופל או לא נמצא.", 409)
        return _response({"status": status, "sent_outreach": False, "mode": "draft_only"})
    except Exception:
        return _failure("התוצאה לא אומתה. אין לנסות לשלוח שוב; בדוק את האסמכתה.", 503)


@bp.post("/owner/opportunity-decision")
def owner_opportunity_decision():
    try:
        if not _auth(mutate=True):
            return _failure("נדרשת התחברות מאומתת.", 401)
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict) or not {"event_id","opportunity_id","action"}.issubset(data) or set(data)-{"event_id","opportunity_id","action","reason"}:
            return _failure("החלטה לא תקינה.", 400)
        from services.business_events.owner_decisions import record_opportunity_decision
        result = record_opportunity_decision(data["event_id"], data["opportunity_id"], data["action"], data.get("reason"))
        return _response(result)
    except ValueError:
        return _failure("המועמדות או ההחלטה לא אומתו.", 409)
    except Exception:
        return _failure("שמירת ההחלטה לא אומתה.", 503)


@bp.post("/owner/opportunity-registration")
def owner_opportunity_registration():
    """Source-bound route-only review and exact owner registration. Never sends."""
    try:
        if not _auth(mutate=True):
            return _failure("נדרשת התחברות מאומתת.", 401)
        data=request.get_json(silent=True)
        if not isinstance(data,dict):
            return _failure("בקשת רישום לא תקינה.", 400)
        action=data.get("action")
        required={"event_id","opportunity_id","action"}
        extra={"review_digest"} if action=="approve_draft" else (
            {"review_digest","approval_id","confirm_registration"} if action=="register" else (
            {"provider_message_id"} if action=="link_preview" else
            {"provider_message_id","link_digest","confirm_link"} if action=="link_confirm" else set()))
        if (action not in {"preview","approve_draft","register","link_preview","link_confirm"} or set(data)!=required|extra
                or not all(isinstance(data[k],str) and data[k] for k in required)
                or (action in {"approve_draft","register"} and not isinstance(data.get("review_digest"),str))
                or (action.startswith("link_") and not isinstance(data.get("provider_message_id"),str))
                or (action=="link_confirm" and (data.get("confirm_link") is not True
                                                or not data.get("provider_message_id")
                                                or not isinstance(data.get("link_digest"),str)))
                or (action=="register" and (data.get("confirm_registration") is not True
                                            or not isinstance(data.get("approval_id"),str)))):
            return _failure("נדרשת בדיקה ואישור רישום מדויקים.", 400)
        if action.startswith("link_"):
            from services.business_events.phase2_contact_link import owner_contact_link
            return _response(owner_contact_link(data))
        from services.business_events.phase2_registration import owner_route_registration
        return _response(owner_route_registration(data))
    except Exception:
        return _failure("הרישום לא אומת. אין לנסות שוב לפני בדיקת הרשומה.", 503)


@bp.post("/owner/opportunity-outreach-draft")
def owner_opportunity_outreach_draft():
    """Authenticated source-bound review only. No send action exists here."""
    try:
        if not _auth(mutate=True):
            return _failure("נדרשת התחברות מאומתת.", 401)
        data = request.get_json(silent=True)
        required = {"event_id", "opportunity_id", "action"}
        if (not isinstance(data, dict) or not required.issubset(data)
                or set(data) - required - {"approval_digest","supersedes_approval_id"}
                or data["action"] not in {"preview", "approve"}
                or ("supersedes_approval_id" in data and (data["action"]!="approve"
                    or not isinstance(data["supersedes_approval_id"],str)
                    or not re.fullmatch(r"[a-f0-9-]{36}",data["supersedes_approval_id"])))
                or not all(isinstance(data[k], str) and data[k] for k in required)
                or (data["action"] == "approve" and not isinstance(data.get("approval_digest"), str))):
            return _failure("בקשת טיוטה לא תקינה.", 400)
        from services.integrations.verified_lead_intake import canonical_whatsapp_intake
        approved = data["action"] == "approve"
        result = canonical_whatsapp_intake({**data, "reviewed": True,
            "confirm_first_contact_draft": approved}, first_contact=True,
            first_contact_approval=approved, phase1_handoff=True)
        return _response(result)
    except Exception:
        return _failure("אימות הטיוטה נכשל. לא נשלחה פנייה.", 503)


@bp.post("/owner/opportunity-outreach-transport")
def owner_opportunity_outreach_transport():
    """Explicit owner review/send, separate from draft acceptance.
    Status is a readback of the existing canonical ledger, never a retry.
    """
    try:
        if not _auth(mutate=True):
            return _failure("נדרשת התחברות מאומתת.", 401)
        data=request.get_json(silent=True)
        if not isinstance(data,dict):
            return _failure("בקשת פנייה לא תקינה.", 400)
        action=data.get("action")
        if action=="opportunity_status" and set(data)=={"action","opportunity_id"}:
            from services.integrations.first_contact_transport import read_candidate_draft_status
            return _response(read_candidate_draft_status(data["opportunity_id"]))
        if action=="status" and set(data)=={"action","approval_id"} and isinstance(data.get("approval_id"),str):
            from services.integrations.first_contact_transport import read_transport_status
            return _response(read_transport_status(data["approval_id"]))
        if action=="reconcile" and set(data)=={"action","approval_id"} and isinstance(data.get("approval_id"),str):
            from services.integrations.verified_lead_intake import canonical_whatsapp_intake
            return _response(canonical_whatsapp_intake({**data,"reviewed":True},first_contact=True,first_contact_reconcile=True))
        required={"event_id","opportunity_id","approval_id","consent_provider_message_id","action"}
        extra={"transport_digest","confirm_send"} if action=="send" else set()
        if (action not in {"preview","send"} or set(data)!=required|extra
                or not all(isinstance(data[k],str) and (data[k] or k=="consent_provider_message_id") for k in required)
                or (action=="send" and (data["confirm_send"] is not True or not isinstance(data["transport_digest"],str)
                                         or not data["consent_provider_message_id"]))):
            return _failure("נדרשת בדיקה ואישור שליחה מדויקים.", 400)
        from services.integrations.verified_lead_intake import canonical_whatsapp_intake
        return _response(canonical_whatsapp_intake({**data,"reviewed":True},first_contact=True,
            phase1_handoff=True,first_contact_transport=True))
    except Exception:
        return _failure("תוצאת הפנייה לא אומתה. אין לשלוח שוב; יש לבדוק אסמכתה.", 503)


@bp.post("/owner/opportunity-response")
def owner_opportunity_response():
    """Review latest signed response; optional exact draft, never a send."""
    try:
        if not _auth(mutate=True):
            return _failure("נדרשת התחברות מאומתת.",401)
        data=request.get_json(silent=True)
        required={"action","approval_id","provider_message_id"}
        if (not isinstance(data,dict) or data.get("action") not in {"review","draft","calendar"}
                or set(data)!=required|({"draft_body"} if data.get("action")=="draft" else
                                          {"calendar_digest","confirm_calendar"} if data.get("action")=="calendar" else set())
                or not all(isinstance(data[k],str) and data[k] for k in required)):
            return _failure("נדרשת אסמכתת תשובה מדויקת.",400)
        from services.integrations.first_contact_transport import read_transport_status, activated
        if not activated():
            return _response({"status":"blocked","reason":"phase2_transport_not_activated","sent_outreach":False})
        current=read_transport_status(data["approval_id"])
        if (not current.get("delivery_verified") or current.get("inbound_provider_message_id")!=data["provider_message_id"]
                or not current.get("lead_id")):
            return _response({"status":"blocked","reason":"current_verified_reply_required","sent_outreach":False})
        if data["action"]=="calendar":
            if data.get("confirm_calendar") is not True or not isinstance(data.get("calendar_digest"),str):
                return _failure("נדרש אישור מפורש לרישום הפגישה המדויקת.",409)
            from services.integrations.stage2_progression import sync_agreed_calendar
            return _response(sync_agreed_calendar(current,data["approval_id"],data["calendar_digest"],
                recheck=lambda:read_transport_status(data["approval_id"])))
        from services.integrations.verified_lead_intake import canonical_whatsapp_intake
        inbound={"reviewed":True,"lead_id":current["lead_id"],"provider_message_id":data["provider_message_id"]}
        if data["action"]=="review":
            if current.get("canonical_reply_review_verified"):
                return _response(current)
            return _response(canonical_whatsapp_intake({**inbound,
                "summary":"תיעוד אוטומטי של אסמכתה חתומה"},reply=True))
        if (not current.get("canonical_reply_review_verified") or not current.get("draft_suggestion")
                or not isinstance(data.get("draft_body"),str) or not data["draft_body"].strip()
                or current.get("contact_permission") in {"revoked","review_hold"}):
            return _response({"status":"blocked","reason":"current_review_and_draft_required","sent_outreach":False})
        return _response(canonical_whatsapp_intake({**inbound,"draft_body":data["draft_body"]},reply=True,draft=True))
    except Exception:
        return _failure("התשובה או הטיוטה לא אומתו. לא נשלחה פנייה.",503)
