"""Read the current unified owner-approved operating specification, never a copy.

This adapter is read-only and fail closed. Only the configured Google Docs ID
is accepted. The credential is the service account already used by business_source;
no new system of record, database, token cache or scheduler is created.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from urllib.parse import quote

import requests

log = logging.getLogger(__name__)

DOCUMENT_ID = "1jb3OHxdSBFy5iQWste3L9qfcPW3hODoC7QZbropkydo"
DOCS_SCOPE = "https://www.googleapis.com/auth/documents.readonly"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
_MAX_RESPONSE_BYTES = 750_000
_MAX_TEXT_CHARS = 96_000  # bounded entire canonical policy; never truncate
_EXPECTED_TITLE = "אסיף אלומיניום"


def _paragraphs(elements):
    """Extract Google Docs paragraph text without trusting embedded links."""
    result = []
    for item in elements or []:
        paragraph = item.get("paragraph", {})
        runs = paragraph.get("elements", [])
        text = "".join(
            run.get("textRun", {}).get("content", "")
            for run in runs if isinstance(run, dict)
        ).strip()
        if text:
            result.append(text)
        for cell in item.get("table", {}).get("tableRows", []):
            for entry in cell.get("tableCells", []):
                result.extend(_paragraphs(entry.get("content", [])))
    return result


def _text_from_document(doc):
    paragraphs = _paragraphs(doc.get("body", {}).get("content", []))
    def add_tabs(tabs):
        for tab in tabs or []:
            paragraphs.extend(_paragraphs(
                tab.get("documentTab", {}).get("body", {}).get("content", [])))
            add_tabs(tab.get("childTabs", []))
    if not paragraphs:
        add_tabs(doc.get("tabs", []))
    # Preserve wording, dates, and section order from the live document.
    return "\n".join(paragraphs).strip()



def _export_via_drive(info):
    """Read the same private Google Doc as plain text; do not create a copy.

    This may work even when the Docs API is disabled in the service project.
    """
    from google.oauth2.service_account import Credentials
    from google.auth.transport.requests import Request

    credentials = Credentials.from_service_account_info(info, scopes=[DRIVE_SCOPE])
    credentials.refresh(Request(session=requests.Session()))
    url = ("https://www.googleapis.com/drive/v3/files/"
           + quote(DOCUMENT_ID, safe="") + "/export")
    with requests.get(
        url, headers={"Authorization": "Bearer " + credentials.token},
        params={"mimeType": "text/plain"}, timeout=(5, 12),
        allow_redirects=False, stream=True,
    ) as response:
        response.raise_for_status()
        chunks, size = [], 0
        for chunk in response.iter_content(64 * 1024):
            size += len(chunk)
            if size > _MAX_RESPONSE_BYTES:
                raise ValueError("spec_export_oversized")
            chunks.append(chunk)
    content = b"".join(chunks).decode("utf-8-sig").strip()
    if (not 3000 <= len(content) <= _MAX_TEXT_CHARS
            or _EXPECTED_TITLE not in content
            or "9. הרשאות וסיכונים" not in content
            or "11א. מבחן סיום מחייב" not in content):
        raise ValueError("spec_export_shape_invalid")
    return {"health": "read_ok", "document_id": DOCUMENT_ID,
            "revision": "sha256:" + hashlib.sha256(content.encode()).hexdigest(),
            "text": content, "via": "drive_export"}


def _resolved_revision(document, text: str) -> str:
    """Prefer native Google Docs revision, otherwise fingerprint live content.

    The content hash is evidence for change detection, never a saved copy.
    """
    revision = str(document.get("revisionId") or "").strip()
    return revision if revision and revision != "unavailable" else (
        "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
    )


def load_governing_spec():
    """Fetch and validate the live Docs version for the current owner request.

    Does not silently fall back to a stale/hardcoded copy; no secret values or
    provider response bodies are logged or returned on failure.
    """
    if os.environ.get("ASHBEL_GOVERNING_SPEC_DOC_ID", DOCUMENT_ID) != DOCUMENT_ID:
        return {"health": "blocked", "error_code": "unexpected_spec_document"}
    raw = os.environ.get("ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON", "")
    if not raw:
        return {"health": "unavailable", "error_code": "google_credentials_missing"}

    try:
        from google.oauth2.service_account import Credentials
        from google.auth.transport.requests import Request

        info = json.loads(raw)
        email = info.get("client_email", "")
        log.warning("Governing spec principal is CRM service account: %s",
                    email == "ashbel-crm-agent@ashbel-crm.iam.gserviceaccount.com")
        if (info.get("type") != "service_account"
                or info.get("token_uri") != "https://oauth2.googleapis.com/token"):
            raise ValueError("credentials_untrusted")
        credentials = Credentials.from_service_account_info(info, scopes=[DOCS_SCOPE])
        credentials.refresh(Request(session=requests.Session()))
        url = "https://docs.googleapis.com/v1/documents/" + quote(DOCUMENT_ID, safe="")
        try:
            with requests.get(
                url,
                headers={"Authorization": "Bearer " + credentials.token},
                params={"includeTabsContent": "true"},
                timeout=(5, 12),
                allow_redirects=False,
                stream=True,
            ) as response:
                response.raise_for_status()
                chunks, size = [], 0
                for chunk in response.iter_content(64 * 1024):
                    size += len(chunk)
                    if size > _MAX_RESPONSE_BYTES:
                        raise ValueError("spec_response_oversized")
                    chunks.append(chunk)
        except requests.HTTPError as docs_error:
            status = getattr(getattr(docs_error, "response", None), "status_code", None)
            if status not in {403, 404}:
                raise
            # Alternate Google API, same canonical document; never a second source.
            log.warning("Docs read denied status=%s; trying private Drive export", status)
            return _export_via_drive(info)
        doc = json.loads(b"".join(chunks))
        text = _text_from_document(doc)
        if (doc.get("documentId", DOCUMENT_ID) != DOCUMENT_ID
                or not _EXPECTED_TITLE in doc.get("title", "")
                or not 3000 <= len(text) <= _MAX_TEXT_CHARS
                or "9. הרשאות וסיכונים" not in text
                or "11א. מבחן סיום מחייב" not in text):
            raise ValueError("spec_version_or_shape_invalid")
        return {"health": "read_ok", "document_id": DOCUMENT_ID,
                "revision": _resolved_revision(doc, text),
                "content_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "text": text}
    except requests.HTTPError as exc:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        reason = "unknown"
        try:
            error = response.json().get("error") or {}
            candidates = [
                d.get("reason", "") for d in error.get("details", [])
                if isinstance(d, dict)
            ] + [
                e.get("reason", "") for e in error.get("errors", [])
                if isinstance(e, dict)
            ]
            reason = next((value for value in candidates
                           if isinstance(value, str)
                           and re.fullmatch(r"[A-Za-z_]{2,50}", value)), "unknown")
        except Exception:
            pass
        # Categorize provider errors without printing response bodies or URLs.
        category = "unknown"
        try:
            error = response.json().get("error") or {}
            msg = str(error.get("message", "")).lower()
            if any(x in msg for x in ("api has not been used", "api is disabled",
                                      "accessnotconfigured", "service_disabled",
                                      "has never been enabled")):
                category = "api_not_enabled"
            elif "insufficient authentication scopes" in msg or "insufficient permission" in msg:
                category = "oauth_scope"
            elif "does not have permission" in msg or "permission denied" in msg:
                category = "permission_denied"
            elif "quota" in msg or "rate limit" in msg:
                category = "rate_limit"
            elif "api key" in msg:
                category = "credential_problem"
        except Exception:
            pass
        log.warning("Governing spec provider HTTP status=%s reason=%s category=%s",
                    status, reason, category)
        return {"health": "unavailable", "error_code": "spec_provider_http_error"}
    except Exception as exc:
        # Log only the exception class, never provider response/body/credentials.
        log.warning("Governing specification unavailable: %s", type(exc).__name__)
        return {"health": "unavailable", "error_code": "spec_read_failed"}
