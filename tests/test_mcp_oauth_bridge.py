import hashlib
import base64
from urllib.parse import urlencode,urlsplit,parse_qs
from flask import Flask,jsonify
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.routes import mcp_oauth,owner_web
from api.middleware import require_mcp_auth,require_auth
from services.storage import db
from services.storage.models.memory import MemoryModel

ORIGIN="https://fixture.test"
CLIENT="https://chatgpt.com/oauth/public-client.json"
VERIFIER="a"*43
CHALLENGE=base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")


@pytest.fixture
def app(monkeypatch):
    pytest.importorskip("authlib")
    engine=create_engine("sqlite://",poolclass=StaticPool,connect_args={"check_same_thread":False})
    MemoryModel.__table__.create(engine)
    monkeypatch.setattr(db,"SessionLocal",sessionmaker(bind=engine,expire_on_commit=False))
    monkeypatch.setenv("ASHBEL_MCP_OAUTH_ENABLED","true")
    monkeypatch.setenv("ASHBEL_MCP_OAUTH_ORIGIN",ORIGIN)
    monkeypatch.setenv("OS_API_KEY","owner-secret-fixture")
    monkeypatch.delenv("ASHBEL_SUBSCRIPTION_ORCHESTRATOR_ENABLED",raising=False)
    monkeypatch.setattr(mcp_oauth,"_client_metadata",lambda c:{"client_id":c} if c==CLIENT else None)
    app=Flask(__name__);app.register_blueprint(mcp_oauth.bp);app.register_blueprint(owner_web.bp,url_prefix="/api")
    @app.post("/api/mcp")
    @require_mcp_auth
    def mcp():
        return jsonify({"jsonrpc":"2.0","result":{"tools":[{"name":"get_pending_subscription_review"},{"name":"submit_subscription_review"},{"name":"legacy"}]}})
    @app.get("/api/other")
    @require_auth
    def other():return jsonify({"ok":True})
    yield app.test_client(),monkeypatch
    engine.dispose()


def auth_args(**changes):
    values={"response_type":"code","client_id":CLIENT,"redirect_uri":mcp_oauth.CALLBACK,
            "scope":mcp_oauth.READ,"state":"fixture-state-123456","resource":ORIGIN+"/api/mcp",
            "code_challenge":CHALLENGE,"code_challenge_method":"S256"}
    values.update(changes)
    return values


def login(client):
    r=client.post("/api/owner/session",base_url=ORIGIN,headers={"X-API-Key":"owner-secret-fixture"})
    assert r.status_code==200
    return r.json["data"]["csrf"]


def issue_code(client,csrf,**changes):
    url="/oauth/authorize?"+urlencode(auth_args(**changes))
    r=client.post(url,base_url=ORIGIN,data={"csrf":csrf,"decision":"approve"})
    assert r.status_code==303,r.get_data(as_text=True)
    parsed=urlsplit(r.headers["Location"])
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}"==mcp_oauth.CALLBACK
    params=parse_qs(parsed.query)
    assert params["iss"]==[ORIGIN] and params["state"]==["fixture-state-123456"]
    return params["code"][0]


def exchange(client,code,**changes):
    data={"grant_type":"authorization_code","client_id":CLIENT,"code":code,
        "redirect_uri":mcp_oauth.CALLBACK,"resource":ORIGIN+"/api/mcp","code_verifier":VERIFIER}
    data.update(changes)
    return client.post("/oauth/token",base_url=ORIGIN,data=data)


def test_real_authlib_oauth_pkce_owner_consent_and_mcp_only(app):
    client,_=app
    r=client.post("/api/mcp",base_url=ORIGIN,json={"method":"tools/list"})
    assert r.status_code==401 and "resource_metadata" in r.headers["WWW-Authenticate"]
    assert client.get("/.well-known/oauth-protected-resource/api/mcp",base_url=ORIGIN).json["resource"]==ORIGIN+"/api/mcp"
    assert client.get("/.well-known/oauth-authorization-server",base_url=ORIGIN).json["code_challenge_methods_supported"]==["S256"]
    url="/oauth/authorize?"+urlencode(auth_args())
    assert client.post(url,base_url=ORIGIN,data={"csrf":"x","decision":"approve"}).status_code==401
    csrf=login(client)
    assert client.get(url,base_url=ORIGIN).status_code==200
    assert client.post(url,base_url=ORIGIN,data={"csrf":"bad","decision":"approve"}).status_code==401
    code=issue_code(client,csrf)
    assert exchange(client,code,code_verifier="b"*43).status_code==400
    reply=exchange(client,code)
    assert reply.status_code==200,reply.get_data(as_text=True)
    token=reply.json["access_token"]
    assert "refresh_token" not in reply.json
    assert exchange(client,code).status_code==400
    headers={"Authorization":"Bearer "+token}
    assert client.get("/api/other",base_url=ORIGIN,headers=headers).status_code==401
    assert client.post("/api/mcp",base_url=ORIGIN,headers=headers,json={"method":"tools/list"}).json["result"]["tools"]==[{"name":"get_pending_subscription_review"}]
    assert client.post("/api/mcp",base_url=ORIGIN,headers=headers,json={"method":"tools/call","params":{"name":"submit_subscription_review"}}).status_code==403
    assert client.post("/api/mcp",base_url=ORIGIN,headers=headers,json={"method":"tools/call","params":{"name":"legacy"}}).status_code==403
    assert client.delete("/api/owner/session",base_url=ORIGIN,headers={"X-Ashbel-CSRF":csrf}).status_code==200
    assert client.post("/api/mcp",base_url=ORIGIN,headers=headers,json={"method":"tools/list"}).status_code==401



def test_consent_form_post_browser_origin_and_callback_referrer(app):
    client,_=app
    url="/oauth/authorize?"+urlencode(auth_args(ui_locales="en-US"))
    login_page=client.get(url,base_url=ORIGIN)
    assert login_page.status_code==200
    assert "form-action 'self';" in login_page.headers["Content-Security-Policy"]
    assert mcp_oauth.CALLBACK not in login_page.headers["Content-Security-Policy"]
    csrf=login(client)
    page=client.get(url,base_url=ORIGIN)
    assert page.status_code==200
    assert page.headers["Referrer-Policy"]=="same-origin"
    # Chromium also enforces form-action for the form's redirect, so allow
    # only the fixed registered callback on the authenticated consent page.
    assert "form-action 'self' "+mcp_oauth.CALLBACK+";" in page.headers["Content-Security-Policy"]
    assert "connect-src 'self';" in page.headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
    data={"csrf":csrf,"decision":"approve"}
    # Fetch Standard: when appending a navigation POST Origin header,
    # no-referrer serializes null; same-origin keeps the real origin for
    # a same-origin form. Model the browser headers rather than weakening
    # the owner's existing _origin_allowed checks.
    assert client.post(url,base_url=ORIGIN,data=data,headers={"Origin":"null","Sec-Fetch-Site":"same-origin"}).status_code==401
    assert client.post(url,base_url=ORIGIN,data=data,headers={"Origin":"https://evil.invalid","Sec-Fetch-Site":"cross-site"}).status_code==401
    assert client.post(url,base_url=ORIGIN,data={**data,"csrf":"bad"},headers={"Origin":ORIGIN,"Sec-Fetch-Site":"same-origin"}).status_code==401
    result=client.post(url,base_url=ORIGIN,data=data,headers={"Origin":ORIGIN,"Sec-Fetch-Site":"same-origin"})
    assert result.status_code==303
    assert result.headers["Referrer-Policy"]=="no-referrer"
    assert result.headers["Location"].startswith(mcp_oauth.CALLBACK+"?")


@pytest.mark.parametrize("locales", ["en-US", "he-IL en-US"])
def test_chatgpt_optional_ui_locales_do_not_change_oauth_scope(app,locales):
    client,flags=app
    flags.setenv("ASHBEL_MCP_OAUTH_OFFLINE_ENABLED","true")
    flags.setenv("ASHBEL_SUBSCRIPTION_ORCHESTRATOR_ENABLED","true")
    actual_client="https://chatgpt.com/oauth/client.json"
    flags.setattr(mcp_oauth,"_client_metadata",lambda c:{"client_id":c} if c==actual_client else None)
    changes={"client_id":actual_client,"scope":mcp_oauth.OFFLINE+" "+mcp_oauth.READ+" "+mcp_oauth.SUBMIT,
             "ui_locales":locales}
    url="/oauth/authorize?"+urlencode(auth_args(**changes))
    assert client.get(url,base_url=ORIGIN).status_code==200
    assert client.post(url,base_url=ORIGIN,data={"csrf":"x","decision":"approve"}).status_code==401
    csrf=login(client)
    code=issue_code(client,csrf,**changes)
    reply=exchange(client,code,client_id=actual_client)
    assert reply.status_code==200,reply.get_data(as_text=True)
    assert set(reply.json["scope"].split())==set(changes["scope"].split())
    assert reply.json.get("refresh_token")


@pytest.mark.parametrize("extra", ["ui_locales=", "ui_locales=en-US&ui_locales=he-IL", "ui_locales=en_US",
    "ui_locales=en-US%0Ahe", "ui_locales="+"a"*129, "ui_locales=en-US&unknown=1"])
def test_invalid_ui_locales_or_extra_arg_is_rejected_before_consent(app,extra):
    client,_=app
    url="/oauth/authorize?"+urlencode(auth_args())+"&"+extra
    for method in (client.get,client.post):
        result=method(url,base_url=ORIGIN)
        assert result.status_code==400 and not result.headers.get("Location")


@pytest.mark.parametrize("bad", [{"redirect_uri":"https://evil.invalid/callback"},{"client_id":"https://evil.invalid/client.json"},
    {"resource":"https://evil.invalid/mcp"},{"code_challenge_method":"plain"},{"scope":mcp_oauth.READ+" "+mcp_oauth.SUBMIT}])
def test_no_redirect_or_privilege_escalation(app,bad):
    client,_=app;csrf=login(client)
    r=client.post("/oauth/authorize?"+urlencode(auth_args(**bad)),base_url=ORIGIN,data={"csrf":csrf,"decision":"approve"})
    assert r.status_code==400 and not r.headers.get("Location")


def test_explicit_submit_scope_and_activation_revocation(app):
    client,monkeypatch=app;monkeypatch.setenv("ASHBEL_SUBSCRIPTION_ORCHESTRATOR_ENABLED","true")
    csrf=login(client);code=issue_code(client,csrf,scope=mcp_oauth.READ+" "+mcp_oauth.SUBMIT)
    assert exchange(client,code,resource="https://evil.invalid/mcp").status_code==400
    assert exchange(client,code,client_id="https://evil.invalid/client.json").status_code==400
    token=exchange(client,code).json["access_token"]
    headers={"Authorization":"Bearer "+token}
    assert client.post("/api/mcp",base_url=ORIGIN,headers=headers,json={"method":"tools/call","params":{"name":"submit_subscription_review"}}).status_code==200
    monkeypatch.delenv("ASHBEL_SUBSCRIPTION_ORCHESTRATOR_ENABLED")
    assert client.post("/api/mcp",base_url=ORIGIN,headers=headers,json={"method":"tools/call","params":{"name":"submit_subscription_review"}}).status_code==403


def test_default_off_and_owner_key_unchanged(app):
    client,monkeypatch=app;monkeypatch.delenv("ASHBEL_MCP_OAUTH_ENABLED")
    assert client.get("/.well-known/oauth-authorization-server",base_url=ORIGIN).status_code==404
    assert client.post("/api/mcp",base_url=ORIGIN,headers={"X-API-Key":"owner-secret-fixture"},json={"method":"tools/list"}).status_code==200


def test_forwarded_https_header_not_implicitly_trusted(app):
    client,monkeypatch=app
    r=client.get("/.well-known/oauth-authorization-server",base_url="http://fixture.test",
                 headers={"X-Forwarded-Proto":"https"})
    assert r.status_code==404
    monkeypatch.setenv("ASHBEL_MCP_OAUTH_TRUST_VERIFIED_TLS_EDGE","true")
    assert client.get("/.well-known/oauth-authorization-server",base_url="http://fixture.test",
                      headers={"X-Forwarded-Proto":"https"}).status_code==200
    assert client.get("/.well-known/oauth-authorization-server",base_url="http://wrong.test",
                      headers={"X-Forwarded-Proto":"https"}).status_code==404


def test_deny_callback_has_exact_issuer_and_state_no_code(app):
    client,_=app;csrf=login(client)
    r=client.post("/oauth/authorize?"+urlencode(auth_args()),base_url=ORIGIN,data={"csrf":csrf,"decision":"deny"})
    assert r.status_code==303
    q=parse_qs(urlsplit(r.headers["Location"]).query)
    assert q["error"]==["access_denied"] and q["iss"]==[ORIGIN] and q["state"]==["fixture-state-123456"]
    assert "code" not in q


def test_token_expiry_and_key_rotation_no_legacy_conversion(app,monkeypatch):
    client,_=app;csrf=login(client);token=exchange(client,issue_code(client,csrf)).json["access_token"]
    headers={"Authorization":"Bearer "+token}
    assert client.post("/api/mcp",base_url=ORIGIN,headers=headers,json={"method":"tools/list"}).status_code==200
    monkeypatch.setenv("OS_API_KEY","rotated-secret-fixture")
    assert client.post("/api/mcp",base_url=ORIGIN,headers=headers,json={"method":"tools/list"}).status_code==401
    monkeypatch.setenv("OS_API_KEY","owner-secret-fixture")
    now=mcp_oauth._now();monkeypatch.setattr(mcp_oauth,"_now",lambda:now+mcp_oauth.TOKEN_TTL+1)
    assert client.post("/api/mcp",base_url=ORIGIN,headers=headers,json={"method":"tools/list"}).status_code==401


def refresh(client,raw,**changes):
    data={"grant_type":"refresh_token","client_id":CLIENT,"refresh_token":raw,
          "resource":ORIGIN+"/api/mcp"}
    data.update(changes)
    return client.post("/oauth/token",base_url=ORIGIN,data=data)


def access(client,token):
    return client.post("/api/mcp",base_url=ORIGIN,headers={"Authorization":"Bearer "+token},json={"method":"tools/list"})


def offline_connection(client,monkeypatch):
    monkeypatch.setenv("ASHBEL_MCP_OAUTH_OFFLINE_ENABLED","true")
    csrf=login(client)
    code=issue_code(client,csrf,scope=mcp_oauth.READ+" "+mcp_oauth.OFFLINE)
    r=exchange(client,code)
    assert r.status_code==200,r.get_data(as_text=True)
    assert r.json.get("refresh_token")
    return csrf,r.json


def test_explicit_offline_consent_rotation_replay_and_no_daily_owner_login(app):
    client,monkeypatch=app
    csrf=login(client)
    r=client.post("/oauth/authorize?"+urlencode(auth_args(scope=mcp_oauth.READ+" "+mcp_oauth.OFFLINE)),base_url=ORIGIN,
                  data={"csrf":csrf,"decision":"approve"})
    assert r.status_code==400
    csrf,first=offline_connection(client,monkeypatch)
    # Resource scopes do not advertise offline_access; authorization metadata does.
    assert mcp_oauth.OFFLINE not in client.get("/.well-known/oauth-protected-resource",base_url=ORIGIN).json["scopes_supported"]
    assert mcp_oauth.OFFLINE in client.get("/.well-known/oauth-authorization-server",base_url=ORIGIN).json["scopes_supported"]
    assert client.delete("/api/owner/session",base_url=ORIGIN,headers={"X-Ashbel-CSRF":csrf}).status_code==200
    # Explicit offline grant survives owner browser session, not key rotation.
    assert access(client,first["access_token"]).status_code==200
    assert refresh(client,first["refresh_token"],resource="https://evil.invalid/mcp").status_code==400
    assert refresh(client,first["refresh_token"],scope=mcp_oauth.READ+" "+mcp_oauth.SUBMIT+" "+mcp_oauth.OFFLINE).status_code==400
    second=refresh(client,first["refresh_token"])
    assert second.status_code==200,second.get_data(as_text=True)
    second=second.json
    assert first["refresh_token"]!=second["refresh_token"]
    assert access(client,first["access_token"]).status_code==401
    assert access(client,second["access_token"]).status_code==200
    # Replay old credential invalidates current family, not a second token.
    assert refresh(client,first["refresh_token"]).status_code==400
    assert access(client,second["access_token"]).status_code==401
    assert refresh(client,second["refresh_token"]).status_code==400


def test_offline_refresh_scope_and_lifetime_bounded(app,monkeypatch):
    client,flags=app;_,first=offline_connection(client,flags)
    now=mcp_oauth._now()
    monkeypatch.setattr(mcp_oauth,"_now",lambda:now+mcp_oauth.TOKEN_TTL+1)
    assert access(client,first["access_token"]).status_code==401
    second=refresh(client,first["refresh_token"])
    assert second.status_code==200,second.get_data(as_text=True)
    monkeypatch.setattr(mcp_oauth,"_now",lambda:now+mcp_oauth.OFFLINE_TTL+1)
    assert refresh(client,second.json["refresh_token"]).status_code==400
    assert access(client,second.json["access_token"]).status_code==401


def test_explicit_owner_revokes_offline_connection(app):
    client,monkeypatch=app;csrf,first=offline_connection(client,monkeypatch)
    assert client.post("/oauth/owner/revoke-all",base_url=ORIGIN,json={"confirm_revoke_all":True}).status_code==401
    assert client.post("/oauth/owner/revoke-all",base_url=ORIGIN,json={"confirm_revoke_all":True},
                       headers={"X-Ashbel-CSRF":csrf}).status_code==200
    assert access(client,first["access_token"]).status_code==401
    assert refresh(client,first["refresh_token"]).status_code==400


def test_standard_client_revocation_and_nonoffline_no_refresh(app):
    client,monkeypatch=app;_,first=offline_connection(client,monkeypatch)
    # A new read-only consent must not issue refresh solely because feature on.
    csrf=login(client);r=exchange(client,issue_code(client,csrf))
    assert r.status_code==200 and "refresh_token" not in r.json
    revoke=client.post("/oauth/revoke",base_url=ORIGIN,data={"client_id":CLIENT,"token":first["refresh_token"],"token_type_hint":"refresh_token"})
    assert revoke.status_code==200,revoke.get_data(as_text=True)
    assert access(client,first["access_token"]).status_code==401
    assert refresh(client,first["refresh_token"]).status_code==400


def test_refresh_cas_race_fails_closed_and_secret_not_logged(app,caplog):
    client,monkeypatch=app
    caplog.set_level("DEBUG")
    _,first=offline_connection(client,monkeypatch)
    from memory.memory_store import MemoryStore
    original=MemoryStore.strict_cas
    raced=False
    def race(namespace,record_id,version,value):
        nonlocal raced
        if namespace==mcp_oauth.FAMILY_NS and value.get("status")=="rotating" and not raced:
            raced=True
            assert original(namespace,record_id,version,value)
            return False  # another worker claimed this generation
        return original(namespace,record_id,version,value)
    monkeypatch.setattr(MemoryStore,"strict_cas",race)
    r=refresh(client,first["refresh_token"])
    assert r.status_code==400 and raced
    assert access(client,first["access_token"]).status_code==401
    assert first["refresh_token"] not in caplog.text and first["access_token"] not in caplog.text
