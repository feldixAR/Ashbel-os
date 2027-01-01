"""
Tests for OpenClaw boundary, orchestration_source audit tagging,
Telegram notification guard, auth enforcement, and fallback availability.
"""
import json
import os
import pytest


@pytest.fixture(scope="module")
def client():
    os.environ["OS_API_KEY"]    = "testkey"
    os.environ["DATABASE_URL"]  = "sqlite://"
    from api.app import create_app
    app = create_app()
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


H = {"X-API-Key": "testkey", "Content-Type": "application/json"}
H_BARE = {"Content-Type": "application/json"}


# ── 1. Auth enforcement ───────────────────────────────────────────────────────

def test_openclaw_intent_requires_auth(client):
    r = client.post("/api/openclaw/intent", headers=H_BARE,
                    data=json.dumps({"instruction": "x"}))
    assert r.status_code == 401


def test_openclaw_status_requires_auth(client):
    r = client.get("/api/openclaw/status/nonexistent", headers=H_BARE)
    assert r.status_code == 401


# Legacy provider is retired: review-approved payloads still never invoke
# preview, dispatch, provider, notification or create a historic task.
@pytest.mark.parametrize("path,payload", [
    ("/api/openclaw/intent", {}),
    ("/api/openclaw/intent", {"instruction":"list active leads"}),
    ("/api/claude/dispatch", {"instruction":"list leads","approved":True}),
    ("/api/claude/dispatch", {"sensitive":True,"task_id":"completed"}),
    ("/api/claude/dispatch", {"sensitive":True,"instruction":"preview"}),
    ("/api/claude/preview", {"instruction":"describe next steps"}),
    ("/api/gpt/tasks/old/redispatch", {"approved":True}),
])
def test_retired_provider_routes_never_dispatch_or_create_task(client,monkeypatch,path,payload):
    from engines import claude_dispatch
    from services.storage.repositories.claude_task_repo import ClaudeTaskRepository
    from unittest.mock import Mock
    repo=ClaudeTaskRepository()
    before=repo.get_latest()
    fail=Mock(side_effect=AssertionError("legacy provider or mutation invoked"))
    for name in ("preview","dispatch","_call_claude_api","_call_claude_preview","_notify_telegram"):
        monkeypatch.setattr(claude_dispatch,name,fail)
    result=client.post(path,headers=H,json=payload)
    assert result.status_code==410 and not result.get_json()["success"]
    after=repo.get_latest()
    assert (before.id if before else None)==(after.id if after else None)
    fail.assert_not_called()


def test_openclaw_status_404_for_unknown(client):
    assert client.get("/api/openclaw/status/no-such-id",headers=H).status_code==404


@pytest.mark.parametrize("method,params", [
    ("initialize",{"protocolVersion":"2025-03-26","capabilities":{}}),
    ("tools/list",{}),
    ("tools/call",{"name":"get_latest_claude_task","arguments":{}}),
])
def test_mcp_auth_required_for_historical_tasks(client,method,params):
    envelope={"jsonrpc":"2.0","id":1,"method":method,"params":params}
    assert client.post("/api/mcp",headers=H_BARE,json=envelope).status_code==401
    response=client.post("/api/mcp",headers=H,json=envelope)
    assert response.status_code==200
    assert response.get_json()["result"]


def test_authenticated_historical_provider_record_preserved(client):
    from services.storage.repositories.claude_task_repo import ClaudeTaskRepository
    task=ClaudeTaskRepository().create(instruction="fixture historical",approved=True,
                                      sensitive=True,status="completed")
    result=client.get(f"/api/claude/tasks/{task.id}",headers=H)
    assert result.status_code==200
    assert result.get_json()["task_id"]==task.id
    assert client.get(f"/api/claude/tasks/{task.id}",headers=H_BARE).status_code==401


def test_daily_revenue_queue_auth_enforced(client):
    r = client.get("/api/daily_revenue_queue", headers=H_BARE)
    assert r.status_code == 401


def test_daily_revenue_queue_authenticated(client):
    r = client.get("/api/daily_revenue_queue", headers=H)
    assert r.status_code == 200
    assert "queue" in r.get_json()
