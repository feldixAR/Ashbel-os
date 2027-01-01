"""Read-only candidate discovery from the existing business Gmail connector.

Do not create a local CRM lead, notify Telegram, mark mail read or send.
The canonical intake must independently verify any candidate before writing.
"""
import json
import os
import re

BUSINESS_ACCOUNT = "ashbeloffice@gmail.com"
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
_KEYWORDS = (
    "אלומיניום", "חלון", "דלת", "הצעת מחיר", "קבלן", "אדריכל",
    "מעקה", "פרגולה", "שיפוץ", "בנייה", "פרויקט",
)

def _has_keyword(subject, snippet):
    return any(kw in (subject + " " + snippet).lower() for kw in _KEYWORDS)

def _blocked(reason):
    return {"mode":"blocked","reason":reason,"scanned":0,"leads_created":0,
            "leads_skipped":0,"candidate_count":0,"crm_written":False,"sent_outreach":False}

def _review(service, max_results):
    """Verify the authenticated mailbox before reading even one message."""
    profile=service.users().getProfile(userId="me").execute()
    if str(profile.get("emailAddress","")).strip().lower()!=BUSINESS_ACCOUNT:
        return _blocked("gmail_business_mailbox_mismatch")
    result=service.users().messages().list(userId="me",maxResults=max_results,q="is:unread").execute()
    refs=result.get("messages",[])
    if not isinstance(refs,list) or len(refs)>max_results:
        return _blocked("gmail_source_unverified")
    seen,candidates=set(),[]
    for ref in refs:
        mid=ref.get("id") if isinstance(ref,dict) else None
        if not isinstance(mid,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,120}",mid) or mid in seen:
            return _blocked("gmail_source_unverified")
        seen.add(mid)
        msg=service.users().messages().get(userId="me",id=mid,format="full").execute()
        if msg.get("id")!=mid:
            return _blocked("gmail_source_unverified")
        headers=msg.get("payload",{}).get("headers",[])
        subject=next((x.get("value","") for x in headers if x.get("name","").lower()=="subject"),"")
        snippet=msg.get("snippet","")
        if isinstance(subject,str) and isinstance(snippet,str) and _has_keyword(subject,snippet):
            candidates.append(mid)
    # Message IDs are references for later verified intake, not verified leads.
    # Exclude bodies, subjects and sender data from the scheduler's logs.
    return {"mode":"read_only","account_verified":True,"scanned":len(refs),"leads_created":0,
            "leads_skipped":len(refs)-len(candidates),"candidate_count":len(candidates),
            "candidate_message_ids":candidates,"crm_written":False,"sent_outreach":False}

def _authorized_service():
    """Use the existing user OAuth grant only; never request or refresh scopes."""
    raw=os.getenv("GMAIL_CREDENTIALS_JSON","")
    if not raw:
        return None,"gmail_server_authorization_unavailable"
    info=json.loads(raw)
    if info.get("type")!="authorized_user" or not info.get("refresh_token"):
        return None,"gmail_existing_user_oauth_required"
    scopes=info.get("scopes")
    if isinstance(scopes,str):
        scopes=scopes.split()
    if not isinstance(scopes,list) or set(scopes)!={SCOPE}:
        return None,"gmail_readonly_scope_not_verified"
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    creds=Credentials.from_authorized_user_info(info,scopes=[SCOPE])
    return build("gmail","v1",credentials=creds,cache_discovery=False),None

def _message_receipt(service, message_id):
    """Exact incoming message from the verified business mailbox; no sending."""
    from email.utils import parseaddr
    from services.integrations.verified_lead_intake import phone
    if not isinstance(message_id,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,120}",message_id):
        return _blocked("gmail_message_identity_invalid")
    profile=service.users().getProfile(userId="me").execute()
    if str(profile.get("emailAddress","")).strip().lower()!=BUSINESS_ACCOUNT:
        return _blocked("gmail_business_mailbox_mismatch")
    msg=service.users().messages().get(userId="me",id=message_id,format="full").execute()
    labels=msg.get("labelIds") or []
    if (msg.get("id")!=message_id or "INBOX" not in labels
            or any(label in labels for label in ("SENT","DRAFT","SPAM","TRASH"))):
        return _blocked("gmail_inbound_receipt_unverified")
    headers=msg.get("payload",{}).get("headers") or []
    senders=[h.get("value","") for h in headers if h.get("name","").lower()=="from"]
    if len(senders)!=1:
        return _blocked("gmail_sender_ambiguous")
    _,address=parseaddr(senders[0])
    address=address.strip().lower()
    if (not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",address)
            or address==BUSINESS_ACCOUNT or len(address)>200):
        return _blocked("gmail_sender_unverified")
    snippet=msg.get("snippet","")
    if not isinstance(snippet,str) or not snippet or len(snippet)>10000:
        return _blocked("gmail_content_unverified")
    phones={p for value in re.findall(r"(?<![0-9])(?:0[1-9]|\+972[1-9])[- ]?[0-9](?:[- ]?[0-9]){7}(?![0-9])",snippet)
            if (p:=phone(value))}
    return {"status":"verified","channel":"gmail","id":message_id,"email":address,
            "phone":next(iter(phones)) if len(phones)==1 else "",
            "account":BUSINESS_ACCOUNT,"verified":True}

def read_verified_message(message_id):
    try:
        service,reason=_authorized_service()
        return _blocked(reason) if reason else _message_receipt(service,message_id)
    except Exception:
        return _blocked("gmail_read_or_authorization_unverified")

def scan_inbox(max_results=20):
    """Existing scanner entry point; no new scheduler, scopes or permissions."""
    if type(max_results) is not int or not 1<=max_results<=50:
        return _blocked("gmail_scan_limit_invalid")
    try:
        service,reason=_authorized_service()
        return _blocked(reason) if reason else _review(service,max_results)
    except Exception:
        return _blocked("gmail_read_or_authorization_unverified")
