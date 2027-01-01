"""Default-off, narrowly scoped MCP OAuth authorization-code bridge.

Authlib owns grant/PKCE/issuer response validation. Existing owner session
and consent authorize only MCP review reads/submission; opaque codes/tokens
are hashed and stored in the durable existing session ledger.
"""
import datetime as dt
import hashlib
import hmac
import logging
import os
import re
import time
import uuid
from urllib.parse import urlsplit

from flask import Blueprint, request, jsonify, render_template_string, current_app
from memory.memory_store import MemoryStore

bp=Blueprint("mcp_oauth",__name__)
PUBLIC_CLIENTS={"https://chatgpt.com/oauth/public-client.json","https://chatgpt.com/oauth/client.json"}
CALLBACK="https://chatgpt.com/connector_platform_oauth_redirect"
READ="ashbel:review:read"
SUBMIT="ashbel:review:submit"
CODE_NS="ashbel:mcp-oauth:code"
TOKEN_NS="ashbel:mcp-oauth:token"
REFRESH_NS="ashbel:mcp-oauth:refresh"
FAMILY_NS="ashbel:mcp-oauth:grant"
OFFLINE="offline_access"
OFFLINE_TTL=30*86400
CODE_TTL=120
TOKEN_TTL=3600


def origin():
    raw=os.getenv("ASHBEL_MCP_OAUTH_ORIGIN","")
    try:
        p=urlsplit(raw)
        if p.scheme=="https" and p.hostname and not p.username and not p.password and not p.path and not p.query and not p.fragment:
            return raw
    except ValueError:
        pass
    return None


def enabled():
    return os.getenv("ASHBEL_MCP_OAUTH_ENABLED","").lower()=="true" and bool(origin())


def resource():
    return origin()+"/api/mcp"


def review_submit_enabled():
    return os.getenv("ASHBEL_SUBSCRIPTION_ORCHESTRATOR_ENABLED","").lower()=="true"


def offline_enabled():
    return os.getenv("ASHBEL_MCP_OAUTH_OFFLINE_ENABLED","").lower()=="true"


def scopes_supported():
    return [READ]+([SUBMIT] if review_submit_enabled() else [])


def authorization_scopes():
    return scopes_supported()+([OFFLINE] if offline_enabled() else [])


def _now(): return int(time.time())
def _hash(value): return hashlib.sha256(value.encode()).hexdigest()
def _rid(ns,value): return str(uuid.uuid5(uuid.NAMESPACE_URL,ns+":"+_hash(value)))


def _key_binding(session_digest):
    from api.routes.owner_web import _key
    key=_key()
    return hmac.new(key.encode(),("mcp-oauth:"+session_digest).encode(),hashlib.sha256).hexdigest() if key else ""


def _owner_session_valid(session_digest,binding):
    from api.routes.owner_web import NS_SESSION, _row_id
    record=MemoryStore.strict_read(NS_SESSION,_row_id(NS_SESSION,session_digest))
    return bool(record and record[0].get("expires",0)>_now()
                and binding and hmac.compare_digest(binding,_key_binding(session_digest)))


def _safe_response(payload,status=200):
    response=jsonify(payload);response.status_code=status
    response.headers["Cache-Control"]="no-store"
    response.headers["Pragma"]="no-cache"
    response.headers["Referrer-Policy"]="no-referrer"
    return response


def challenge(scope=READ,error=None,status=401):
    response=_safe_response({"error":error or "invalid_token"},status)
    challenge_value='Bearer resource_metadata="'+origin()+'/.well-known/oauth-protected-resource/api/mcp", scope="'+scope+'"'
    if error:challenge_value+=', error="'+error+'"'
    response.headers["WWW-Authenticate"]=challenge_value
    return response


def _host_ok():
    # Exact configured HTTPS origin, never host-derived discovery or callbacks.
    # Railway TLS termination must be confirmed before enabling.
    verified_edge=os.getenv("ASHBEL_MCP_OAUTH_TRUST_VERIFIED_TLS_EDGE","").lower()=="true"
    return enabled() and request.host==urlsplit(origin()).netloc and (
        request.is_secure or (verified_edge and request.headers.get("X-Forwarded-Proto")=="https"))


@bp.get("/.well-known/oauth-protected-resource")
@bp.get("/.well-known/oauth-protected-resource/api/mcp")
def protected_metadata():
    if not _host_ok():return _safe_response({"error":"not_found"},404)
    return _safe_response({"resource":resource(),"authorization_servers":[origin()],
        "scopes_supported":scopes_supported(),"bearer_methods_supported":["header"]})


@bp.get("/.well-known/oauth-authorization-server")
def server_metadata():
    if not _host_ok():return _safe_response({"error":"not_found"},404)
    return _safe_response({"issuer":origin(),"authorization_endpoint":origin()+"/oauth/authorize",
        "token_endpoint":origin()+"/oauth/token","response_types_supported":["code"],
        "grant_types_supported":["authorization_code"]+(["refresh_token"] if offline_enabled() else []),"token_endpoint_auth_methods_supported":["none"],
        "code_challenge_methods_supported":["S256"],"scopes_supported":authorization_scopes(),
        "revocation_endpoint":origin()+"/oauth/revoke","revocation_endpoint_auth_methods_supported":["none"],
        "client_id_metadata_document_supported":True,"authorization_response_iss_parameter_supported":True})


def _client_metadata(client_id):
    # Fixed official URLs only; never fetch an arbitrary client-supplied URL.
    import requests
    if client_id not in PUBLIC_CLIENTS:return None
    try:
        r=requests.get(client_id,timeout=(3,5),allow_redirects=False,stream=True)
        with r:
            if r.status_code!=200:return None
            chunks=[];size=0
            for chunk in r.iter_content(4096):
                size+=len(chunk)
                if size>32768:return None
                chunks.append(chunk)
        import json
        data=json.loads(b"".join(chunks))
        methods=data.get("token_endpoint_auth_methods_supported") or [data.get("token_endpoint_auth_method")]
        if (data.get("client_id")!=client_id or data.get("redirect_uris")!=[CALLBACK] or "none" not in methods
                or "authorization_code" not in data.get("grant_types",[]) or "code" not in data.get("response_types",[])):
            return None
        return data
    except Exception:
        return None


class Client:
    def __init__(self,client_id):self.client_id=client_id
    def get_client_id(self):return self.client_id
    def get_default_redirect_uri(self):return CALLBACK
    def check_redirect_uri(self,uri):return uri==CALLBACK
    def get_allowed_scope(self,scope):
        requested=(scope or "").split()
        return " ".join(requested) if requested and set(requested)<=set(authorization_scopes()) else ""
    def check_client_secret(self,secret):return False
    def check_endpoint_auth_method(self,method,endpoint):return endpoint in {"token","revocation"} and method=="none"
    def check_response_type(self,response_type):return response_type=="code"
    def check_grant_type(self,grant_type):return grant_type=="authorization_code" or (grant_type=="refresh_token" and offline_enabled())


def query_client(client_id):
    return Client(client_id) if _client_metadata(client_id) else None


class Owner:
    def __init__(self,session_digest,binding,family_id=None,family_version=None):
        self.session_digest=session_digest;self.binding=binding
        self.family_id=family_id;self.family_version=family_version
    def get_user_id(self):return self.session_digest


class Code:
    def __init__(self,record_id,state,version):
        self.record_id=record_id;self.state=state;self.version=version
        self.code_challenge=state["challenge"];self.code_challenge_method="S256"
    def get_redirect_uri(self):return self.state["redirect_uri"]
    def get_scope(self):return self.state["scope"]


def _family_active(family_id,state):
    return bool(offline_enabled() and state and state.get("expires",0)>_now()
        and state.get("status") in {"active","rotating"}
        and state.get("issuer")==origin() and state.get("resource")==resource()
        and state.get("client_id") in PUBLIC_CLIENTS
        and state.get("binding") and hmac.compare_digest(state["binding"],_key_binding("grant:"+family_id))
        and OFFLINE in state.get("scope","").split())


def _revoke_family(family_id):
    for _ in range(4):
        entry=MemoryStore.strict_read(FAMILY_NS,family_id)
        if not entry:return
        state,version=entry
        if state.get("status")=="revoked":return
        if MemoryStore.strict_cas(FAMILY_NS,family_id,version,{**state,"status":"revoked","revoked_at":_now()}):
            return
    raise ValueError("oauth_grant_revocation_unverified")


class Refresh:
    def __init__(self,family_id,state,version):
        self.family_id=family_id;self.state=state;self.version=version
    def get_scope(self):return self.state["scope"]
    def check_client(self,client):return client.get_client_id()==self.state["client_id"]


class Revocable:
    def __init__(self,namespace,record_id,state,version):
        self.namespace=namespace;self.record_id=record_id;self.state=state;self.version=version
    def check_client(self,client):return client.get_client_id()==self.state["client_id"]


def _server():
    # Imported only on active OAuth requests; no dependency affects default-off MCP.
    from authlib.integrations.flask_oauth2 import AuthorizationServer
    from authlib.oauth2.rfc6749.grants import AuthorizationCodeGrant, RefreshTokenGrant
    from authlib.oauth2.rfc7009 import RevocationEndpoint
    from authlib.oauth2.rfc7636 import CodeChallenge
    from authlib.oauth2.rfc9207 import IssuerParameter
    from authlib.integrations.flask_oauth2.requests import FlaskOAuth2Payload
    from authlib.oauth2.rfc6749 import OAuth2Request
    # Authlib debug logging may include tokens. Suppress library logs.
    logging.getLogger("authlib").setLevel(logging.WARNING)
    logging.getLogger("authlib.oauth2.rfc6749.grants.authorization_code").setLevel(logging.WARNING)
    logging.getLogger("authlib.oauth2.rfc6749.grants.refresh_token").setLevel(logging.WARNING)

    class FixedRequest(OAuth2Request):
        def __init__(self):
            # TLS terminates at the verified Railway edge; use fixed canonical
            # HTTPS URI, not a client-controlled scheme or Host value.
            super().__init__(method=request.method,uri=origin()+request.full_path,headers=request.headers)
            self.payload=FlaskOAuth2Payload(request)
        @property
        def args(self):return request.args
        @property
        def form(self):return request.form

    class Server(AuthorizationServer):
        def create_oauth2_request(self,ignored):return FixedRequest()

    class Grant(AuthorizationCodeGrant):
        TOKEN_ENDPOINT_AUTH_METHODS=["none"]
        def generate_token(self,user=None,scope=None,grant_type=None,expires_in=None,include_refresh_token=True):
            return super().generate_token(user=user,scope=scope,grant_type=grant_type,expires_in=expires_in,
                include_refresh_token=offline_enabled() and OFFLINE in (scope or "").split())
        def save_authorization_code(self,code,req):
            user=req.user
            if not _owner_session_valid(user.session_digest,user.binding):
                raise ValueError("owner_session_expired")
            data={"client_id":req.client.get_client_id(),"redirect_uri":CALLBACK,"scope":req.scope,
                "resource":resource(),"issuer":origin(),"challenge":req.payload.data["code_challenge"],
                "session_digest":user.session_digest,"binding":user.binding,"expires":_now()+CODE_TTL,"used":False}
            MemoryStore.strict_create(CODE_NS,_rid(CODE_NS,code),data)
        def query_authorization_code(self,code,client):
            entry=MemoryStore.strict_read(CODE_NS,_rid(CODE_NS,code))
            if not entry:return None
            state,version=entry
            if (state.get("used") or state.get("expires",0)<=_now() or state.get("client_id")!=client.get_client_id()
                    or state.get("resource")!=resource() or state.get("issuer")!=origin()
                    or not _owner_session_valid(state["session_digest"],state["binding"])):
                return None
            return Code(_rid(CODE_NS,code),state,version)
        def authenticate_user(self,code):
            # Authlib has already validated PKCE and exact redirect by here.
            state=code.state
            if not _owner_session_valid(state["session_digest"],state["binding"]):return None
            if not MemoryStore.strict_cas(CODE_NS,code.record_id,code.version,{**state,"used":True}):return None
            return Owner(state["session_digest"],state["binding"])
        def delete_authorization_code(self,code):
            # Keep consumed marker until TTL pruning; never permit a retry.
            pass

    class RefreshGrant(RefreshTokenGrant):
        TOKEN_ENDPOINT_AUTH_METHODS=["none"]
        INCLUDE_NEW_REFRESH_TOKEN=True
        def authenticate_refresh_token(self,raw):
            entry=MemoryStore.strict_read(REFRESH_NS,_rid(REFRESH_NS,raw))
            if not entry:return None
            token_record,_=entry
            family_id=token_record["family_id"]
            current=MemoryStore.strict_read(FAMILY_NS,family_id)
            if not current:return None
            state,version=current
            if not _family_active(family_id,state) or token_record["client_id"]!=request.form.get("client_id"):
                return None
            if (state.get("status")!="active" or state.get("refresh_hash")!=_hash(raw)
                    or state.get("generation")!=token_record.get("generation")):
                # An old or concurrent refresh is a reuse signal. Fail closed
                # and revoke the entire family, including newly issued access.
                _revoke_family(family_id)
                return None
            return Refresh(family_id,state,version)
        def authenticate_user(self,credential):
            state=credential.state;scope=request.form.get("scope")
            if scope is not None and (len(scope.split())!=len(set(scope.split()))
                                       or set(scope.split())!=set(state["scope"].split())):return None
            if not set(state["scope"].split())<=set(authorization_scopes()):return None
            next_state={**state,"status":"rotating","generation":state["generation"]+1,"refresh_hash":None}
            if not MemoryStore.strict_cas(FAMILY_NS,credential.family_id,credential.version,next_state):
                _revoke_family(credential.family_id)
                return None
            return Owner(state["session_digest"],state["binding"],credential.family_id,credential.version+1)
        def issue_token(self,user,refresh_token):
            # Scope order from the client cannot change the exact consented
            # family string; no scope expansion or implicit downgrade.
            return self.generate_token(user=user,scope=refresh_token.get_scope(),
                                       include_refresh_token=True)
        def revoke_old_credential(self,refresh_token):
            # CAS invalidated the old generation before issuance.
            pass

    class Revoke(RevocationEndpoint):
        CLIENT_AUTH_METHODS=["none"]
        def query_token(self,token_string,token_type_hint):
            namespaces=(REFRESH_NS,) if token_type_hint=="refresh_token" else (TOKEN_NS,) if token_type_hint=="access_token" else (REFRESH_NS,TOKEN_NS)
            for ns in namespaces:
                rid=_rid(ns,token_string);entry=MemoryStore.strict_read(ns,rid)
                if entry:return Revocable(ns,rid,*entry)
            return None
        def revoke_token(self,credential,req):
            family_id=credential.state.get("family_id")
            if family_id:_revoke_family(family_id)
            elif not MemoryStore.strict_cas(credential.namespace,credential.record_id,credential.version,
                                            {**credential.state,"revoked":True}):
                raise ValueError("oauth_token_revocation_unverified")

    class S256(CodeChallenge):
        SUPPORTED_CODE_CHALLENGE_METHOD=["S256"]
        def is_code_challenge_required(self,request):return True

    class Issuer(IssuerParameter):
        def get_issuer(self):return origin()

    def save_token(token,req):
        user=req.user;scope=token.get("scope","")
        if not scope or not set(scope.split())<=set(authorization_scopes()):
            raise ValueError("oauth_token_scope_invalid")
        record={"client_id":req.client.get_client_id(),"scope":scope,"resource":resource(),
                "issuer":origin(),"session_digest":user.session_digest,"binding":user.binding,
                "expires":_now()+TOKEN_TTL}
        if OFFLINE in scope.split():
            raw=token.get("refresh_token")
            if not offline_enabled() or not raw:
                raise ValueError("oauth_offline_scope_invalid")
            family_id=user.family_id
            if family_id:
                previous=MemoryStore.strict_read(FAMILY_NS,family_id)
                if not previous or previous[1]!=user.family_version or previous[0].get("status")!="rotating" or not _family_active(family_id,previous[0]):
                    raise ValueError("oauth_refresh_claim_lost")
                state,version=previous
                active={**state,"status":"active","refresh_hash":_hash(raw)}
            else:
                if not _owner_session_valid(user.session_digest,user.binding):
                    raise ValueError("oauth_owner_session_expired")
                family_id=str(uuid.uuid4())
                active={"client_id":record["client_id"],"scope":scope,"resource":resource(),"issuer":origin(),
                        "session_digest":user.session_digest,"binding":_key_binding("grant:"+family_id),
                        "expires":_now()+OFFLINE_TTL,"status":"active","generation":1,"refresh_hash":_hash(raw)}
                version=None
            # New token records cannot authenticate until the exact family CAS
            # becomes active; failed commits are safe, not silently retried.
            record.update(family_id=family_id,generation=active["generation"],binding=active["binding"],
                          expires=min(record["expires"],active["expires"]))
            MemoryStore.strict_create(REFRESH_NS,_rid(REFRESH_NS,raw),{
                "family_id":family_id,"client_id":record["client_id"],"generation":active["generation"],
                "expires":active["expires"]})
            MemoryStore.strict_create(TOKEN_NS,_rid(TOKEN_NS,token["access_token"]),record)
            if version is None:
                MemoryStore.strict_create(FAMILY_NS,family_id,active)
            elif not MemoryStore.strict_cas(FAMILY_NS,family_id,version,active):
                raise ValueError("oauth_refresh_rotation_lost")
        else:
            if token.get("refresh_token") or not _owner_session_valid(user.session_digest,user.binding):
                raise ValueError("oauth_token_scope_invalid")
            MemoryStore.strict_create(TOKEN_NS,_rid(TOKEN_NS,token["access_token"]),record)

    server=Server(query_client=query_client,save_token=save_token)
    server.load_config({"OAUTH2_SCOPES_SUPPORTED":authorization_scopes(),"OAUTH2_REFRESH_TOKEN_GENERATOR":offline_enabled(),
        "OAUTH2_TOKEN_EXPIRES_IN":{"authorization_code":TOKEN_TTL,"refresh_token":TOKEN_TTL}})
    server.register_grant(Grant,[S256()])
    if offline_enabled():server.register_grant(RefreshGrant)
    server.register_endpoint(Revoke)
    server.register_extension(Issuer())
    return server


def _authorization_args():
    expected={"response_type","client_id","redirect_uri","scope","state","resource","code_challenge","code_challenge_method"}
    args=request.args
    # ChatGPT includes the standard optional OIDC UI locale preference even
    # when the authorization server renders its own fixed-language consent.
    # Validate one bounded sequence of language tags, then ignore it for auth.
    if not expected<=set(args)<=expected|{"ui_locales"} or any(len(args.getlist(k))!=1 for k in args):return False
    locales=args.get("ui_locales")
    if locales is not None and (len(locales)>128 or not re.fullmatch(
            r"[A-Za-z]{1,8}(?:-[A-Za-z0-9]{1,8})*(?: [A-Za-z]{1,8}(?:-[A-Za-z0-9]{1,8})*)*",locales)):
        return False
    scopes=args["scope"].split()
    return (args["response_type"]=="code" and args["client_id"] in PUBLIC_CLIENTS and args["redirect_uri"]==CALLBACK
            and args["resource"]==resource() and args["code_challenge_method"]=="S256"
            and bool(re.fullmatch(r"[A-Za-z0-9_-]{43}",args["code_challenge"]))
            and 16<=len(args["state"])<=512 and not re.search(r"[\x00-\x20\x7f]",args["state"])
            and len(scopes)==len(set(scopes)) and READ in scopes and set(scopes)<=set(authorization_scopes()))


_PAGE="""<!doctype html><html lang="he" dir="rtl"><meta charset="utf-8"><title>אשבל — הרשאת ChatGPT</title>
<h1>חיבור ChatGPT לאשבל</h1>
<p>הרשאה זו מוגבלת לקריאת חבילות ביקורת{% if submit %} ולהחזרת ביקורת פנימית מאומתת{% endif %}. אין אישור פנייה ללקוחות או גישה כללית למערכת.</p>
{% if offline %}<p>ביקשת חיבור קבוע ללא כניסה יומית, מוגבל ל־30 יום וניתן לביטול על ידי הבעלים; הסכמה זו מאפשרת חידוש אסימון גם כשהדפדפן סגור.</p>{% endif %}
{% if not csrf %}<p>יש להתחבר מחדש לחשבון הבעלים.</p><form id="login"><label>מפתח כניסה קיים <input type="password" id="key" autocomplete="current-password" required></label><button>התחבר</button></form><p id="status"></p>
<script nonce="{{nonce}}">document.getElementById('login').addEventListener('submit',async e=>{e.preventDefault();const key=document.getElementById('key');const r=await fetch('/api/owner/session',{method:'POST',headers:{'X-API-Key':key.value}});key.value='';if(r.ok)location.reload();else document.getElementById('status').textContent='ההתחברות לא אומתה';});</script>
{% else %}<form method="post"><input type="hidden" name="csrf" value="{{csrf}}"><button name="decision" value="approve">אשר חיבור מוגבל</button><button name="decision" value="deny">בטל</button></form>{% endif %}</html>"""


@bp.route("/oauth/authorize",methods=["GET","POST"])
def authorize():
    if not _host_ok():return _safe_response({"error":"not_found"},404)
    if not _authorization_args():return _safe_response({"error":"invalid_request"},400)
    from api.routes.owner_web import _auth
    import secrets
    from flask import make_response
    try:
        auth=_auth()
        if request.method=="GET":
            # Validate the registered client before rendering a consent screen;
            # never redirect unauthenticated requests to a user-supplied URI.
            if not query_client(request.args["client_id"]):
                return _safe_response({"error":"invalid_client"},400)
            nonce=secrets.token_urlsafe(24)
            response=make_response(render_template_string(_PAGE,csrf=auth[1]["csrf"] if auth else None,
                submit=SUBMIT in request.args["scope"].split(),offline=OFFLINE in request.args["scope"].split(),nonce=nonce))
            # A no-referrer document makes a browser's form POST send Origin:
            # null (Fetch: append a request Origin header). Keep the consent
            # POST same-origin without disabling owner origin or CSRF checks.
            # The redirect response below independently emits no-referrer.
            # Chromium enforces the initiating document's form-action on
            # HTTP redirects too. Only the authenticated consent form may
            # return to the fixed registered ChatGPT callback; the owner-key
            # login document remains restricted to self.
            form_sources="'self'"+(" "+CALLBACK if auth else "")
            response.headers.update({"Cache-Control":"no-store","Referrer-Policy":"same-origin",
                "Content-Security-Policy":"default-src 'none'; script-src 'nonce-"+nonce+"'; connect-src 'self'; form-action "+form_sources+"; frame-ancestors 'none'",
                "X-Frame-Options":"DENY"})
            return response
        if (not auth or set(request.form)!={"csrf","decision"} or any(len(request.form.getlist(k))!=1 for k in request.form)
                or not hmac.compare_digest(request.form["csrf"],auth[1]["csrf"])
                or request.form["decision"] not in {"approve","deny"}):
            return _safe_response({"error":"access_denied"},401)
        # Bounded cleanup on owner consent, no new scheduler or queue.
        now=dt.datetime.now(dt.timezone.utc)
        MemoryStore.strict_prune(CODE_NS,now-dt.timedelta(seconds=CODE_TTL+300))
        MemoryStore.strict_prune(TOKEN_NS,now-dt.timedelta(seconds=TOKEN_TTL+300))
        MemoryStore.strict_prune(REFRESH_NS,now-dt.timedelta(seconds=OFFLINE_TTL+300))
        MemoryStore.strict_prune(FAMILY_NS,now-dt.timedelta(seconds=OFFLINE_TTL+300))
        server=_server()
        grant=server.get_consent_grant(end_user=Owner(auth[0],_key_binding(auth[0])))
        response=server.create_authorization_response(grant_user=Owner(auth[0],_key_binding(auth[0]))
            if request.form["decision"]=="approve" else None,grant=grant)
        response.headers["Cache-Control"]="no-store";response.headers["Referrer-Policy"]="no-referrer"
        return response
    except Exception:
        return _safe_response({"error":"authorization_unavailable"},503)


@bp.post("/oauth/token")
def token():
    if not _host_ok():return _safe_response({"error":"not_found"},404)
    form=request.form
    if (request.mimetype!="application/x-www-form-urlencoded" or request.headers.get("Authorization")
            or request.args or any(len(form.getlist(k))!=1 for k in form)
            or form.get("client_id") not in PUBLIC_CLIENTS or form.get("resource")!=resource()):
        return _safe_response({"error":"invalid_request"},400)
    if form.get("grant_type")=="authorization_code":
        fields={"grant_type","client_id","code","redirect_uri","code_verifier","resource"}
        if (set(form)!=fields or form["redirect_uri"]!=CALLBACK
                or not re.fullmatch(r"[A-Za-z0-9]{48}",form["code"])
                or not re.fullmatch(r"[A-Za-z0-9_.~-]{43,128}",form["code_verifier"])):
            return _safe_response({"error":"invalid_request"},400)
    elif form.get("grant_type")=="refresh_token" and offline_enabled():
        fields={"grant_type","client_id","refresh_token","resource"}
        if (set(form) not in (fields,fields|{"scope"}) or not re.fullmatch(r"[A-Za-z0-9]{48}",form["refresh_token"])
                or ("scope" in form and not form["scope"])):
            return _safe_response({"error":"invalid_request"},400)
    else:return _safe_response({"error":"unsupported_grant_type"},400)
    try:
        response=_server().create_token_response()
        response.headers["Cache-Control"]="no-store";response.headers["Pragma"]="no-cache"
        return response
    except Exception:
        return _safe_response({"error":"token_unavailable"},503)


@bp.post("/oauth/revoke")
def revoke():
    if not _host_ok():return _safe_response({"error":"not_found"},404)
    form=request.form
    fields={"client_id","token"}
    if (request.mimetype!="application/x-www-form-urlencoded" or request.headers.get("Authorization") or request.args
            or set(form) not in (fields,fields|{"token_type_hint"}) or any(len(form.getlist(k))!=1 for k in form)
            or form["client_id"] not in PUBLIC_CLIENTS or not re.fullmatch(r"[A-Za-z0-9]{42,48}",form["token"])):
        return _safe_response({"error":"invalid_request"},400)
    try:
        return _server().create_endpoint_response("revocation")
    except Exception:return _safe_response({"error":"revocation_unavailable"},503)


@bp.post("/oauth/owner/revoke-all")
def owner_revoke_all():
    if not _host_ok():return _safe_response({"error":"not_found"},404)
    from api.routes.owner_web import _auth
    if not _auth(mutate=True) or request.get_json(silent=True)!={"confirm_revoke_all":True}:
        return _safe_response({"error":"access_denied"},401)
    try:
        for family_id in MemoryStore.strict_list(FAMILY_NS):
            _revoke_family(family_id)
        return _safe_response({"status":"offline_grants_revoked"})
    except Exception:return _safe_response({"error":"revocation_unavailable"},503)


def token_scopes(token_string):
    """MCP-only opaque bearer validation; no generalized API key conversion."""
    if not _host_ok() or not isinstance(token_string,str) or not re.fullmatch(r"[A-Za-z0-9]{42}",token_string):
        return None
    try:
        entry=MemoryStore.strict_read(TOKEN_NS,_rid(TOKEN_NS,token_string))
        record=entry[0] if entry else {}
        scopes=set(record.get("scope","").split())
        if (record.get("expires",0)<=_now() or record.get("resource")!=resource() or record.get("issuer")!=origin()
                or record.get("client_id") not in PUBLIC_CLIENTS or READ not in scopes or record.get("revoked")):
            return None
        if record.get("family_id"):
            family_id=record["family_id"]
            entry=MemoryStore.strict_read(FAMILY_NS,family_id)
            family=entry[0] if entry else {}
            if (not _family_active(family_id,family) or family.get("status")!="active"
                    or family.get("generation")!=record.get("generation") or family.get("scope")!=record.get("scope")
                    or family.get("client_id")!=record.get("client_id")):
                return None
        elif not _owner_session_valid(record.get("session_digest",""),record.get("binding","")):
            return None
        return scopes & set(scopes_supported())
    except Exception:
        return None
