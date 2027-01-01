"""
Retirement checks for legacy adapters and current authenticated MCP.
"""
import pytest


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("OS_API_KEY", "testkey")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    monkeypatch.delenv("ASHBEL_SUBSCRIPTION_ORCHESTRATOR_ENABLED", raising=False)
    from api.app import create_app
    app = create_app()
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


H = {"X-API-Key": "testkey", "Content-Type": "application/json"}
H_BARE = {"Content-Type": "application/json"}


# Retired adapters are no longer registered. Historic records still exist
# in storage for audits, without exposing an alternate execution interface.
@pytest.mark.parametrize("method,path", [
    ("POST", "/api/openclaw/intent"), ("GET", "/api/openclaw/status/old"),
    ("POST", "/api/claude/preview"), ("POST", "/api/claude/dispatch"),
    ("GET", "/api/claude/tasks/old"), ("GET", "/api/gpt/openapi.json"),
    ("GET", "/api/gpt/latest_task"), ("GET", "/api/gpt/tasks/old"),
    ("POST", "/api/gpt/tasks/old/review"), ("POST", "/api/gpt/tasks/old/redispatch"),
])
def test_retired_routes_not_registered(client,method,path):
    assert client.open(path,method=method,headers=H).status_code==404
    assert client.open(path,method=method,headers=H_BARE).status_code==404


def test_mcp_advertises_only_current_subscription_review(client):
    env={"jsonrpc":"2.0","id":1,"method":"tools/list"}
    assert client.post("/api/mcp",headers=H_BARE,json=env).status_code==401
    result=client.post("/api/mcp",headers=H,json=env).get_json()["result"]
    assert {x["name"] for x in result["tools"]}=={"get_pending_subscription_review"}
    old=client.post("/api/mcp",headers=H,json={"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_latest_claude_task","arguments":{}}}).get_json()
    assert old["error"]["code"]==-32601


def test_historical_provider_record_preserved_without_active_interface(client):
    from services.storage.repositories.claude_task_repo import ClaudeTaskRepository
    repo=ClaudeTaskRepository()
    task=repo.create(instruction="fixture historical",approved=True,sensitive=True,status="completed")
    assert repo.get(task.id).id==task.id
    assert client.get(f"/api/claude/tasks/{task.id}",headers=H).status_code==404


def test_daily_revenue_queue_auth_enforced(client):
    r = client.get("/api/daily_revenue_queue", headers=H_BARE)
    assert r.status_code == 401


def test_daily_revenue_queue_authenticated(client):
    r = client.get("/api/daily_revenue_queue", headers=H)
    assert r.status_code == 200
    assert "queue" in r.get_json()
