"""Compatibility WhatsApp routes; provider ingress uses the single signed handler."""
from flask import Blueprint, request, jsonify
import os
from services.integrations.whatsapp_client import WhatsAppClient
from api.middleware import require_auth
from api.routes.webhooks import (verify_whatsapp_webhook, receive_whatsapp_event,
                                  signed_webhook_ready, _configured_phone, _verification_token,
                                  _configured_display_phone)

whatsapp_bp = Blueprint("whatsapp", __name__)


def get_client() -> WhatsAppClient:
    """Retain legacy client helper without built-in account or token defaults."""
    return WhatsAppClient(_configured_phone(), os.getenv("WHATSAPP_ACCESS_TOKEN", ""))


@whatsapp_bp.route("/webhook", methods=["GET"])
def verify_webhook():
    return verify_whatsapp_webhook()


@whatsapp_bp.route("/webhook", methods=["POST"])
def receive_webhook():
    # Never route a customer message to the owner-command orchestrator.
    return receive_whatsapp_event()


@whatsapp_bp.route("/send", methods=["POST"])
@require_auth
def send_message():
    data    = request.get_json(silent=True) or {}
    to      = data.get("to")
    message = data.get("message")
    if not to or not message:
        return jsonify({"error": "to and message required"}), 400
    from engines.outreach_engine import _build_whatsapp_link
    return jsonify({"success": True, "approval_required": True, "dry_run": True, "sent_outreach": False, "mode": "draft_only", "to": to, "message": message, "deep_link": _build_whatsapp_link(to, message)}), 202


@whatsapp_bp.route("/status", methods=["GET"])
@require_auth
def whatsapp_status():
    token_configured = bool(os.getenv("WHATSAPP_ACCESS_TOKEN") or os.getenv("WA_ACCESS_TOKEN"))
    return jsonify({
        "phone_id_configured":  bool(_configured_phone()),
        "display_phone_scope_configured": bool(_configured_display_phone()),
        "token_configured":     token_configured,
        "webhook_verification_configured": bool(_verification_token()),
        "signed_ingress_configured": signed_webhook_ready(),
        "status": "ready_for_signed_receipts" if signed_webhook_ready() else "missing_ingress_configuration",
        "sent_outreach": False,
    })
