"""Credential-free actual MCP Flask route auth regression."""
import pytest
from flask import Flask
from api.middleware import require_auth
from api.routes.mcp import bp

SECRET = "fixture-MCP_credential.123"

@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("OS_API_KEY",SECRET)
    app=Flask(__name__)
    app.register_blueprint(bp,url_prefix="/api")
    @app.get("/legacy")
    @require_auth
    def legacy():
        return "ok"
    return app.test_client()

@pytest.mark.parametrize("headers",[
    {"X-API-Key":SECRET},
    {"Authorization":"Bearer "+SECRET},
    {"Authorization":"bEaReR "+SECRET},
    {"X-API-Key":SECRET,"Authorization":"Bearer "+SECRET},
])
def test_existing_mcp_auth_headers_allow_actual_handshake_and_list(client,headers):
    for method in ("initialize","tools/list"):
        response=client.post("/api/mcp",headers=headers,json={"jsonrpc":"2.0","id":1,"method":method})
        assert response.status_code==200
        assert "result" in response.get_json()
    assert client.get("/legacy",headers={"Authorization":"Bearer "+SECRET}).status_code==401

@pytest.mark.parametrize("headers",[
    {}, {"X-API-Key":""}, {"Authorization":""}, {"Authorization":"Basic "+SECRET},
    {"Authorization":"Bearer"}, {"Authorization":"Bearer  "+SECRET},
    {"Authorization":"Bearer "+SECRET+" extra"}, {"Authorization":"Bearer "+SECRET+", Bearer "+SECRET},
    {"X-API-Key":SECRET+", "+SECRET}, {"X-API-Key":"wrong"},
    {"Authorization":"Bearer wrong"}, {"X-API-Key":SECRET,"Authorization":"Bearer wrong"},
    {"X-API-Key":"wrong","Authorization":"Bearer "+SECRET},
    {"X-API-Key":SECRET,"Authorization":"malformed"},
])
def test_mcp_rejects_malformed_conflicting_or_missing_headers(client,headers,caplog):
    response=client.post("/api/mcp",headers=headers,json={"jsonrpc":"2.0","id":1,"method":"tools/list"})
    assert response.status_code==401
    assert SECRET not in caplog.text and "len=" not in caplog.text
    assert "x_api_key_present=" in caplog.text and "authorization_present=" in caplog.text

def test_empty_server_key_denies_both_schemes(client,monkeypatch):
    monkeypatch.delenv("OS_API_KEY")
    assert client.post("/api/mcp",headers={"Authorization":"Bearer "+SECRET},
                       json={"jsonrpc":"2.0","id":1,"method":"initialize"}).status_code==401
