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

def scan_inbox(max_results=20):
    """Existing scanner entry point; no new scheduler, scopes or permissions."""
    if type(max_results) is not int or not 1<=max_results<=50:
        return _blocked("gmail_scan_limit_invalid")
    raw=os.getenv("GMAIL_CREDENTIALS_JSON","")
    if not raw:
        return _blocked("gmail_server_authorization_unavailable")
    try:
        info=json.loads(raw)
        # A personal Gmail account requires an existing user OAuth authorization;
        # a service-account JSON is not proof that it owns the business inbox.
        if info.get("type")!="authorized_user" or not info.get("refresh_token"):
            return _blocked("gmail_existing_user_oauth_required")
        scopes=info.get("scopes")
        if isinstance(scopes,str):
            scopes=scopes.split()
        if not isinstance(scopes,list) or set(scopes)!={SCOPE}:
            return _blocked("gmail_readonly_scope_not_verified")
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        creds=Credentials.from_authorized_user_info(info,scopes=[SCOPE])
        service=build("gmail","v1",credentials=creds,cache_discovery=False)
        return _review(service,max_results)
    except Exception:
        return _blocked("gmail_read_or_authorization_unverified")
