"""
mcp.py — Model Context Protocol (MCP) HTTP endpoint for ChatGPT.

Implements MCP Streamable HTTP transport (spec 2025-03-26).
Exposes the current subscription-agent review tools only.

POST /api/mcp  — JSON-RPC 2.0 handler (initialize, tools/list, tools/call)

Auth: X-API-Key header or Authorization: Bearer <key>
"""
import json
import logging
import os

from flask import Blueprint, request, jsonify
from api.middleware import require_mcp_auth

log = logging.getLogger(__name__)
bp  = Blueprint("mcp", __name__)

_TOOLS = [
    {"name":"get_pending_subscription_review","description":"Read exact redacted pending business review packets for ChatGPT/Work subscription specialists; no inference API or external action.",
     "inputSchema":{"type":"object","properties":{},"additionalProperties":False}},

]


def _rpc(req_id, result=None, error=None):
    body = {"jsonrpc": "2.0", "id": req_id}
    if error:
        body["error"] = error
    else:
        body["result"] = result
    return jsonify(body)


@bp.route("/mcp", methods=["POST"])
@require_mcp_auth
def mcp():
    body   = request.get_json(silent=True) or {}
    method = body.get("method", "")
    rid    = body.get("id")
    params = body.get("params") or {}

    # initialize — authenticated handshake
    if method == "initialize":
        return _rpc(rid, {
            "protocolVersion": "2025-03-26",
            "capabilities":    {"tools": {}},
            "serverInfo":      {"name": "AshbelOS", "version": "1.0.0"},
        })

    # notifications/initialized — ack, no response body needed
    if method == "notifications/initialized":
        return ("", 204)

    if method == "tools/list":
        submission={"name":"submit_subscription_review","description":"Submit exact subscription-agent attestation only after independent task artifact verification. No external action.",
          "inputSchema":{"type":"object","properties":{"task_id":{"type":"string"},"receipt":{"type":"object"},
            "confirm_independent_subscription_review":{"type":"boolean"}},"required":["task_id","receipt","confirm_independent_subscription_review"],
            "additionalProperties":False}}
        return _rpc(rid, {"tools": _TOOLS+([submission] if os.getenv("ASHBEL_SUBSCRIPTION_ORCHESTRATOR_ENABLED","").lower()=="true" else [])})

    if method == "tools/call":
        name = params.get("name")
        if name=="get_pending_subscription_review":
            from services.business_events.subscription_review import pending_packets
            result=pending_packets()
            return _rpc(rid, {"content":[{"type":"text","text":json.dumps(result,ensure_ascii=False)}]})
        if name=="submit_subscription_review":
            if os.getenv("ASHBEL_SUBSCRIPTION_ORCHESTRATOR_ENABLED","").lower()!="true":
                return _rpc(rid,error={"code":-32003,"message":"subscription_orchestrator_not_activated"})
            args=params.get("arguments")
            if (not isinstance(args,dict) or set(args)!={"task_id","receipt","confirm_independent_subscription_review"}
                    or args.get("confirm_independent_subscription_review") is not True or not isinstance(args.get("task_id"),str)):
                return _rpc(rid,error={"code":-32602,"message":"exact_subscription_attestation_required"})
            from services.business_events.subscription_review import submit_review
            try:
                result=submit_review(args["task_id"],args["receipt"],attested_by="authorized_subscription_orchestrator",confirmed=True)
                return _rpc(rid,{"content":[{"type":"text","text":json.dumps(result,ensure_ascii=False)}]})
            except ValueError as exc:
                return _rpc(rid,error={"code":-32004,"message":str(exc)})
        return _rpc(rid, error={"code": -32601, "message": f"unknown tool: {name}"})

    return _rpc(rid, error={"code": -32601, "message": f"method not found: {method}"})
