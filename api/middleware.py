"""
Middleware — API key authentication and request logging.

Usage:
    from api.middleware import require_auth

    @bp.route("/my-route")
    @require_auth
    def my_route():
        ...

Auth:
    Every request must include header: X-API-Key: <token>
    Token is compared against OS_API_KEY env var.
    Returns 401 if missing or invalid.
"""

import logging
import hmac
import datetime
import functools
import os
import re

from flask import request, jsonify, g

log = logging.getLogger(__name__)

def _norm_key(raw: str) -> str:
    """
    Normalize an API key value:
      1. strip surrounding whitespace and control characters
      2. strip surrounding single or double quotes
         (Railway dashboard sometimes stores values with literal quotes
          when pasted or set via CLI: e.g. "example-token" → example-token)
      3. strip again in case quotes had padding
    """
    k = raw.strip()
    if len(k) >= 2 and k[0] == k[-1] and k[0] in ('"', "'"):
        k = k[1:-1].strip()
    return k


def require_auth(fn):
    """Decorator — validates X-API-Key header before calling the route."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        # Read per-request: avoids module-import-time env var timing issue
        # (Gunicorn worker fork may not have env vars at import time)
        raw_server = os.getenv("OS_API_KEY", "")
        raw_client = request.headers.get("X-API-Key", "")

        api_key = _norm_key(raw_server)
        key     = _norm_key(raw_client)

        if not key or not api_key or not hmac.compare_digest(key.encode(), api_key.encode()):
            log.warning(
                f"[Auth] REJECTED {request.method} {request.path} "
                f"client_len={len(key)} server_len={len(api_key)} "
                f"client_present={bool(key)} server_present={bool(api_key)} "
                f"raw_server_len={len(raw_server)} raw_client_len={len(raw_client)}"
            )
            return _error("unauthorized", 401)

        return fn(*args, **kwargs)
    return wrapper


def require_mcp_auth(fn):
    """Only the existing MCP endpoint accepts its documented Bearer scheme.

    Both headers, when supplied, must independently match the same existing
    key. A malformed/duplicate or conflicting header cannot be ignored.
    Other endpoints retain the existing X-API-Key-only middleware.
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        server = _norm_key(os.getenv("OS_API_KEY", ""))
        raw_key = request.headers.get("X-API-Key")
        raw_auth = request.headers.get("Authorization")
        from api.routes import mcp_oauth
        if mcp_oauth.enabled() and raw_key is None:
            match=re.fullmatch(r"Bearer ([^\s,]+)",raw_auth or "",re.IGNORECASE)
            scopes=mcp_oauth.token_scopes(match.group(1)) if match else None
            if scopes:
                body=request.get_json(silent=True) or {}
                method=body.get("method") if isinstance(body,dict) else None
                if method=="tools/call":
                    params=body.get("params") or {}
                    name=params.get("name") if isinstance(params,dict) else None
                    if name not in {"get_pending_subscription_review","submit_subscription_review"}:
                        return mcp_oauth.challenge(mcp_oauth.READ,"insufficient_scope",403)
                    if name=="submit_subscription_review" and mcp_oauth.SUBMIT not in scopes:
                        return mcp_oauth.challenge(mcp_oauth.SUBMIT,"insufficient_scope",403)
                g.ashbel_mcp_oauth_scopes=scopes
                result=fn(*args,**kwargs)
                if method=="tools/list":
                    payload=result.get_json() if hasattr(result,"get_json") else None
                    if isinstance(payload,dict) and isinstance(payload.get("result"),dict):
                        allowed={"get_pending_subscription_review"}|({"submit_subscription_review"} if mcp_oauth.SUBMIT in scopes else set())
                        payload["result"]["tools"]=[t for t in payload["result"].get("tools",[]) if t.get("name") in allowed]
                        return jsonify(payload)
                    return _error("oauth_tool_list_unverified",503)
                return result
            # Existing owner/server secret remains supported for authorized
            # local clients; missing or invalid OAuth receives discovery.
            if not match or not server or not hmac.compare_digest(match.group(1).encode(),server.encode()):
                return mcp_oauth.challenge()
        def exact_match(value):
            # Comma-folded duplicate headers and whitespace/control characters
            # are invalid; never accept a prefix, alternate or empty key.
            return (isinstance(value, str) and bool(value)
                    and not re.search(r"[\s,\x00-\x1f\x7f]", value)
                    and bool(server)
                    and hmac.compare_digest(value.encode(), server.encode()))
        valid_key = exact_match(raw_key) if raw_key is not None else True
        bearer = re.fullmatch(r"Bearer ([^\s,]+)", raw_auth, re.IGNORECASE) if raw_auth is not None else None
        valid_auth = exact_match(bearer.group(1)) if bearer else raw_auth is None
        if (not server or (raw_key is None and raw_auth is None)
                or not valid_key or not valid_auth):
            log.warning("[MCP Auth] rejected x_api_key_present=%s authorization_present=%s server_present=%s",
                        raw_key is not None, raw_auth is not None, bool(server))
            return _error("unauthorized", 401)
        return fn(*args, **kwargs)
    return wrapper


# Alias — lead_ops.py uses require_api_key
require_api_key = require_auth


def log_request(fn):
    """Decorator — logs method, path, and duration for every request."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        start = datetime.datetime.now(datetime.timezone.utc)
        result = fn(*args, **kwargs)
        ms = int((datetime.datetime.now(datetime.timezone.utc) - start).total_seconds() * 1000)
        log.info(f"[API] {request.method} {request.path} → {ms}ms")
        return result
    return wrapper


# ── Response helpers ──────────────────────────────────────────────────────────

def ok(data: dict = None, status: int = 200):
    return jsonify({
        "success": True,
        "data":    data or {},
        "error":   None,
        "ts":      _now(),
    }), status


def _error(message: str, status: int = 400):
    return jsonify({
        "success": False,
        "data":    None,
        "error":   message,
        "ts":      _now(),
    }), status


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()
