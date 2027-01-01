"""Authenticated, receipt-only WhatsApp Business webhook.

Both existing URL paths use this handler. Provider messages are data, never
owner commands. No read receipt, response, CRM change or other external action.
"""
import datetime
import hashlib
import hmac
import json
import os
import re
import uuid

from flask import Blueprint, request
from api.middleware import ok, _error
from services.integrations.whatsapp_business import wa_business
import logging

log = logging.getLogger(__name__)
bp = Blueprint("webhooks", __name__)
MAX_WEBHOOK_BYTES = 256 * 1024


def _configured_pair(first, second):
    a, b = os.getenv(first, "").strip(), os.getenv(second, "").strip()
    return a or b if not (a and b and a != b) else ""


def _verification_token():
    token = _configured_pair("WA_VERIFY_TOKEN", "WEBHOOK_VERIFY_TOKEN")
    # Historic example/default strings must never authorize real traffic.
    return token if token and token not in {"ashbel_webhook_token", "ashbelos_webhook_2026"} else ""


def _configured_phone():
    value = _configured_pair("WA_PHONE_NUMBER_ID", "WHATSAPP_PHONE_NUMBER_ID")
    return value if re.fullmatch(r"[0-9]{5,30}", value) else ""


def _normalize_display_phone(value):
    """Only an explicitly scoped Israeli business number in E.164 form."""
    if not isinstance(value, str) or not re.fullmatch(r"\+?[0-9][0-9 ()-]{6,24}", value.strip()):
        return ""
    digits = re.sub(r"\D", "", value)
    if digits.startswith("0"):
        digits = "972" + digits[1:]
    return digits if re.fullmatch(r"972[1-9][0-9]{8}", digits) else ""


def _configured_display_phone():
    # The owner-approved current business phone must be set only after
    # independently verifying the configured Meta phone ID maps to it.
    return _normalize_display_phone(os.getenv("ASHBEL_WHATSAPP_EXPECTED_DISPLAY_PHONE", ""))


def signed_webhook_ready():
    return bool(os.getenv("META_APP_SECRET", "").strip() and _configured_phone()
                and _configured_display_phone() and _verification_token())


def _valid_signature(raw, signature, secret):
    if (not secret or not isinstance(raw, bytes) or len(raw) > MAX_WEBHOOK_BYTES
            or not isinstance(signature, str)
            or not re.fullmatch(r"sha256=[a-fA-F0-9]{64}", signature)):
        return False
    expected = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature[7:].lower())


@bp.route("/webhooks/whatsapp", methods=["GET"])
def verify_whatsapp_webhook():
    """Echo Meta's challenge only for an explicitly configured verify token."""
    mode = request.args.get("hub.mode")
    challenge = request.args.get("hub.challenge")
    token = request.args.get("hub.verify_token") or ""
    expected = _verification_token()
    if (expected and mode == "subscribe" and isinstance(challenge, str)
            and 1 <= len(challenge) <= 256 and challenge.isprintable()
            and hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))):
        return challenge, 200, {"Content-Type": "text/plain"}
    log.warning("WhatsApp webhook verification rejected")
    return _error("verification failed", 403)


def _scoped_event_count(payload, phone, display_phone):
    """Reject malformed/foreign message envelopes before any processing."""
    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        raise ValueError("invalid_webhook_envelope")
    entries = payload.get("entry")
    if not isinstance(entries, list) or not entries:
        raise ValueError("invalid_webhook_envelope")
    count = 0
    for entry in entries:
        changes = entry.get("changes") if isinstance(entry, dict) else None
        if not isinstance(changes, list):
            raise ValueError("invalid_webhook_envelope")
        for change in changes:
            if not isinstance(change, dict) or change.get("field") != "messages":
                raise ValueError("unexpected_webhook_field")
            value = change.get("value")
            metadata = value.get("metadata") if isinstance(value, dict) else None
            if (not isinstance(metadata, dict) or metadata.get("phone_number_id") != phone
                    or _normalize_display_phone(metadata.get("display_phone_number")) != display_phone):
                raise ValueError("foreign_webhook_phone")
            for name in ("messages", "statuses"):
                items = value.get(name, [])
                if not isinstance(items, list):
                    raise ValueError("invalid_webhook_events")
                for item in items:
                    if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                            or not 1 <= len(item["id"]) <= 120):
                        raise ValueError("invalid_provider_message_id")
                    count += 1
    return count


@bp.route("/webhooks/whatsapp", methods=["POST"])
def receive_whatsapp_event():
    """Authenticate the exact bytes and phone; persist existing inbox receipts."""
    secret, phone = os.getenv("META_APP_SECRET", "").strip(), _configured_phone()
    display_phone = _configured_display_phone()
    if not secret or not phone or not display_phone:
        return _error("webhook not configured", 503)
    if request.content_length is not None and request.content_length > MAX_WEBHOOK_BYTES:
        return _error("webhook too large", 413)
    raw = request.get_data(cache=True)
    if len(raw) > MAX_WEBHOOK_BYTES:
        return _error("webhook too large", 413)
    if not _valid_signature(raw, request.headers.get("X-Hub-Signature-256"), secret):
        return _error("invalid webhook signature", 401)
    try:
        payload = request.get_json(silent=True)
        expected = _scoped_event_count(payload, phone, display_phone)
        events = wa_business.parse_events(payload)
        if len(events) != expected:
            return _error("webhook normalization incomplete", 400)
    except (AttributeError, TypeError, ValueError):
        return _error("invalid or foreign webhook envelope", 400)

    processed = 0
    try:
        for ev in events:
            _handle_event(ev)
            processed += 1
    except Exception as exc:
        # No sensitive IDs, tokens, message contents or raw payloads in logs.
        log.warning("WhatsApp webhook receipt failed: %s", type(exc).__name__)
        return _error("webhook receipt unavailable; retry", 503)
    return ok({"received": len(events), "processed": processed, "sent_outreach": False,
               "owner_command_executed": False, "crm_written": False})


# ── Internal dispatcher ─────────────────────────────────────────────────────────

def _handle_event(ev) -> None:
    """
    Route a single WAEvent to the appropriate handler.
    Supported types: message, status
    """
    if ev.event_type == "message":
        _handle_inbound_message(ev)
    elif ev.event_type == "status":
        _handle_status_update(ev)
    else:
        log.debug(f"[Webhook] unhandled event type: {ev.event_type}")


def _handle_inbound_message(ev) -> None:
    """Idempotent existing message-store receipt; no CRM/owner-command writes.

    Match historical receipts first. New receipts use a deterministic primary
    key to prevent duplicates under concurrent provider retry. Never overwrite
    conflicting content or claim a successful external communication.
    """
    from sqlalchemy.exc import IntegrityError
    from services.storage.db import get_session
    from services.storage.models.message import MessageModel
    from zoneinfo import ZoneInfo

    if not isinstance(ev.message_id, str) or not 1 <= len(ev.message_id) <= 120:
        raise ValueError("invalid_provider_message_id")
    if (not isinstance(ev.body, str) or len(ev.body) > 65536
            or not isinstance(ev.phone, str) or not re.fullmatch(r"[0-9]{7,15}", ev.phone)):
        raise ValueError("invalid_provider_body_or_sender")
    scope = {"sender": ev.phone, "phone_id": _configured_phone(),
             "display_phone": _configured_display_phone()}
    # Use the timestamp inside the authenticated provider payload, never the
    # receipt arrival time (replayed messages must not reopen a send window).
    stamp = str(ev.raw.get("timestamp", ""))
    provider_timestamp = int(stamp) if re.fullmatch(r"[0-9]{10}", stamp) else None
    metadata = {**scope, "provider_timestamp": provider_timestamp}
    from services.integrations.stage2_progression import normalize_signed_document, normalize_signed_context
    document=normalize_signed_document(ev.raw)
    if document:
        metadata["document"]=document
    if context_id:=normalize_signed_context(ev.raw):
        metadata["in_reply_to"]=context_id
    sender_receipt = json.dumps(metadata, separators=(",", ":"))
    receipt_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "ashbel:whatsapp:inbound:" + ev.message_id))

    def existing(session):
        rows = (session.query(MessageModel)
                .filter_by(channel="whatsapp", direction="inbound", provider_message_id=ev.message_id)
                .limit(2).all())
        if len(rows) > 1 or (rows and rows[0].body != ev.body):
            raise ValueError("conflicting_provider_receipt")
        if rows and rows[0].id == receipt_id:
            prior = json.loads(rows[0].raw_payload or "{}")
            # Preserve legacy receipts without promoting their timestamp.
            if prior not in (metadata, scope, {"sender": ev.phone}):
                raise ValueError("conflicting_provider_receipt")
        return bool(rows)

    now_il = datetime.datetime.now(ZoneInfo("Asia/Jerusalem")).isoformat()
    try:
        with get_session() as session:
            if existing(session):
                return
            session.add(MessageModel(id=receipt_id, lead_id="", channel="whatsapp",
                                     direction="inbound", body=ev.body, provider_message_id=ev.message_id,
                                     status="received", sent_at_il=now_il, raw_payload=sender_receipt))
    except IntegrityError:
        # Concurrent replay lost the unique-PK race; accept only real readback.
        with get_session() as session:
            if not existing(session):
                raise
    with get_session() as session:
        if not existing(session):
            raise RuntimeError("provider_receipt_readback_missing")


def _handle_status_update(ev) -> None:
    """Apply a provider receipt only to a unique existing outbound message."""
    status = ev.body  # WAEvent carries status text in the normalized body field.
    if status not in {"sent", "delivered", "read", "failed"}:
        return
    from services.storage.db import get_session
    from services.storage.models.message import MessageModel
    from zoneinfo import ZoneInfo
    now_il = datetime.datetime.now(ZoneInfo("Asia/Jerusalem")).isoformat()
    with get_session() as session:
        messages = (session.query(MessageModel)
                    .filter_by(channel="whatsapp", direction="outbound", provider_message_id=ev.message_id)
                    .with_for_update().limit(2).all())
        if len(messages) > 1:
            raise ValueError("ambiguous_provider_status")
        if not messages:
            # Meta may call the signed status webhook before the HTTP send
            # response is persisted. Retain a bounded receipt only on the
            # unique matching in-flight first-contact claim. It is NOT bound
            # as a provider acknowledgement until the accepted response ID
            # exactly matches it; no inference from recipient alone.
            stamp=str(ev.raw.get("timestamp",""))
            if not re.fullmatch(r"[0-9]{10}",stamp):
                return
            claims=(session.query(MessageModel).filter_by(channel="whatsapp",direction="outbound",status="send_claimed")
                    .filter(MessageModel.raw_payload.contains(ev.phone)).with_for_update().limit(21).all())
            scoped=[]
            if len(claims)>20:
                return
            for claim in claims:
                try:
                    meta=json.loads(claim.raw_payload or "{}")
                    if (meta.get("kind") in {"canonical_whatsapp_first_contact","canonical_whatsapp_reply"} and meta.get("recipient")==ev.phone
                            and meta.get("phone_id")==_configured_phone() and meta.get("display_phone")==_configured_display_phone()):
                        scoped.append((claim,meta))
                except (ValueError,TypeError,AttributeError):
                    continue
            if len(scoped)==1:
                claim,meta=scoped[0]
                item={"provider_message_id":ev.message_id,"recipient":ev.phone,"phone_id":_configured_phone(),
                      "status":status,"provider_timestamp":int(stamp)}
                prior=meta.get("pending_signed_provider_statuses") or []
                if isinstance(prior,list) and item not in prior and len(prior)<20:
                    prior.append(item)
                    meta["pending_signed_provider_statuses"]=prior
                    claim.raw_payload=json.dumps(meta,sort_keys=True,separators=(",",":"))
                return
            # A concurrent HTTP acknowledgement may have committed while
            # the first lookup/claim check waited on the row lock.
            messages=(session.query(MessageModel).filter_by(channel="whatsapp",direction="outbound",
                provider_message_id=ev.message_id).with_for_update().limit(2).all())
            if len(messages)>1:
                raise ValueError("ambiguous_provider_status")
            if not messages:
                return
        message = messages[0]
        if message.raw_payload:
            try:
                metadata = json.loads(message.raw_payload)
            except ValueError:
                metadata = {}
            if isinstance(metadata, dict) and metadata.get("kind") in {"canonical_whatsapp_reply","canonical_whatsapp_first_contact"}:
                if (metadata.get("phone_id") != _configured_phone()
                        or metadata.get("display_phone") != _configured_display_phone()
                        or metadata.get("recipient") != ev.phone):
                    raise ValueError("foreign_canonical_reply_status")
        canonical = bool(message.raw_payload and isinstance(metadata, dict)
                         and metadata.get("kind") in {"canonical_whatsapp_first_contact","canonical_whatsapp_reply"})
        timestamp = str(ev.raw.get("timestamp", "")) if canonical else ""
        if canonical and not re.fullmatch(r"[0-9]{10}", timestamp):
            raise ValueError("canonical_status_timestamp_unverified")
        def persist_signed():
            if canonical:
                metadata["signed_provider_status"]={"provider_message_id":ev.message_id,"recipient":ev.phone,
                    "phone_id":_configured_phone(),"status":status,"provider_timestamp":int(timestamp)}
                message.raw_payload=json.dumps(metadata,sort_keys=True,separators=(",",":"))
        # Status receipts may arrive out of order. Never demote a delivered/read
        # message or infer delivery from an unknown provider ID.
        levels = {"sent": 1, "delivered": 2, "read": 3}
        if status == "failed":
            if levels.get(message.status, 0) <= 1:
                message.status = "failed"
                persist_signed()
            return
        if levels.get(status, 0) < levels.get(message.status, 0) or (canonical and message.status=="failed" and status=="sent"):
            return
        message.status = status
        persist_signed()
        if status == "delivered" and not message.delivered_at_il:
            message.delivered_at_il = now_il
        if status == "read" and not message.read_at_il:
            message.read_at_il = now_il

