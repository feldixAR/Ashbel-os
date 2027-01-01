"""Safety and parsing checks for the canonical live Google Doc adapter."""
import json

from services.integrations import governing_spec


def _example_document():
    return {
        "title": "אסיף אלומיניום | אפיון מחייב מאוחד להפעלת AshbelOS",
        "revisionId": "revision-test-2",
        "tabs": [{"documentTab": {"body": {"content": [
            {"paragraph": {"elements": [{"textRun": {"content": "גרסה 1.2\n"}}]}},
            {"paragraph": {"elements": [{"textRun": {"content": "9. הרשאות וסיכונים\n"}}]}},
            {"paragraph": {"elements": [{"textRun": {"content": "11א. מבחן סיום מחייב\n"}}]}},
        ]}}}],
    }


def test_spec_parser_uses_existing_document_content():
    content = governing_spec._text_from_document(_example_document())
    assert content.splitlines() == ["גרסה 1.2", "9. הרשאות וסיכונים", "11א. מבחן סיום מחייב"]


def test_spec_reader_missing_credentials_fails_closed(monkeypatch):
    monkeypatch.delenv("ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON", raising=False)
    monkeypatch.delenv("ASHBEL_GOVERNING_SPEC_DOC_ID", raising=False)
    read = governing_spec.load_governing_spec()
    assert read["health"] == "unavailable"
    assert "text" not in read


def test_spec_reader_rejects_renamed_source_without_network(monkeypatch):
    monkeypatch.setenv("ASHBEL_GOVERNING_SPEC_DOC_ID", "arbitrary-other-document-id")
    read = governing_spec.load_governing_spec()
    assert read["health"] == "blocked"
    assert "text" not in read


def test_spec_reader_fresh_revision_and_no_stale_copy(monkeypatch):
    monkeypatch.delenv("ASHBEL_GOVERNING_SPEC_DOC_ID", raising=False)
    monkeypatch.setenv("ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON", json.dumps({
        "type": "service_account", "token_uri": "https://oauth2.googleapis.com/token"
    }))
    from google.oauth2.service_account import Credentials
    monkeypatch.setattr(
        Credentials, "from_service_account_info", classmethod(
            lambda cls, info, scopes: type("Credential", (), {
                "token": "unused-test-token",
                "refresh": lambda self, req: None
            })()
        )
    )
    calls = []
    class FakeResponse:
        def __init__(self, data): self.data = data
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def raise_for_status(self): pass
        def iter_content(self, chunk_size): yield json.dumps(self.data).encode()
    def read_page(url, **kwargs):
        calls.append(url)
        return FakeResponse(_example_document())
    monkeypatch.setattr(governing_spec.requests, "get", read_page)
    # Minimal test document is intentionally rejected as incomplete.
    result = governing_spec.load_governing_spec()
    assert result["health"] == "unavailable"
    assert calls == ["https://docs.googleapis.com/v1/documents/" + governing_spec.DOCUMENT_ID]
    assert "text" not in result


def test_live_spec_parser_reflects_revisions_not_stale_text():
    first = _example_document()
    second = _example_document()
    second["tabs"][0]["documentTab"]["body"]["content"][0]["paragraph"]["elements"][0]["textRun"]["content"] = "גרסה 1.3\n"
    assert governing_spec._text_from_document(first) != governing_spec._text_from_document(second)


def test_drive_fallback_uses_same_private_doc_and_real_content_hash(monkeypatch):
    import requests
    from google.oauth2.service_account import Credentials
    monkeypatch.delenv("ASHBEL_GOVERNING_SPEC_DOC_ID", raising=False)
    monkeypatch.setenv("ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON", json.dumps({
        "type": "service_account", "token_uri": "https://oauth2.googleapis.com/token"
    }))
    scopes = []
    def fake_credentials(cls, info, scopes):
        scopes_holder = tuple(scopes)
        used_scopes.append(scopes_holder)
        return type("Credential", (), {
            "token": "test-token", "refresh": lambda self, req: None
        })()
    used_scopes = []
    monkeypatch.setattr(Credentials, "from_service_account_info", classmethod(fake_credentials))
    good_text = ("אסיף אלומיניום — אפיון מחייב מאוחד\n"
                 "9. הרשאות וסיכונים\n11א. מבחן סיום מחייב\n" + "הוראה תקפה, עדכנית ומבוקרת.\n" * 180)
    good_text += "הנחיה מאומתת\n" * 2400 + "10ג. עומק מקצועי ותצוגת מחלקות"
    assert 35000 < len(good_text) < 48000
    calls = []
    class Stub:
        def __init__(self, ok): self.ok = ok
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def raise_for_status(self):
            if not self.ok:
                response = requests.Response()
                response.status_code = 403
                raise requests.HTTPError(response=response)
        def iter_content(self, size): yield good_text.encode("utf-8")
    def fake_get(url, **kwargs):
        calls.append(url)
        return Stub("drive/v3/files/" in url)
    monkeypatch.setattr(governing_spec.requests, "get", fake_get)
    result = governing_spec.load_governing_spec()
    assert result["health"] == "read_ok"
    assert result["via"] == "drive_export"
    assert result["text"] == good_text.strip()
    assert result["revision"].startswith("sha256:")
    assert governing_spec.DOCUMENT_ID in calls[0] and governing_spec.DOCUMENT_ID in calls[1]
    assert governing_spec.DOCS_SCOPE in used_scopes[0]
    assert governing_spec.DRIVE_SCOPE in used_scopes[1]


def test_revision_unavailable_is_fresh_content_hash():
    first = "אסיף אלומיניום — גרסה תקפה א"
    second = "אסיף אלומיניום — גרסה תקפה ב"
    a = governing_spec._resolved_revision({}, first)
    b = governing_spec._resolved_revision({"revisionId": "unavailable"}, second)
    assert a.startswith("sha256:")
    assert b.startswith("sha256:")
    assert a != b
    assert governing_spec._resolved_revision({"revisionId": "rev-native"}, first) == "rev-native"


def test_extended_canonical_118_read_and_bounded_model_excerpt(monkeypatch):
    import pytest
    from google.oauth2.service_account import Credentials
    from services.business_events.ai_specialists import _rules_excerpt
    monkeypatch.delenv("ASHBEL_GOVERNING_SPEC_DOC_ID", raising=False)
    monkeypatch.setenv("ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON",json.dumps({
        "type":"service_account","token_uri":"https://oauth2.googleapis.com/token"}))
    monkeypatch.setattr(Credentials,"from_service_account_info",classmethod(
        lambda cls,info,scopes:type("Credential",(),{"token":"fixture","refresh":lambda self,req:None})()))
    doc=_example_document()
    doc["documentId"]=governing_spec.DOCUMENT_ID
    doc["revisionId"]="fixture-1.18"
    def build(size):
        paragraphs=["גרסה 1.18","6א. שלב עסקי 1 — איתור, בחירה והכנת פנייה",
                    "אין לשלוח ללא אישור", "9. הרשאות וסיכונים","אימות חובה",
                    "11א. מבחן סיום מחייב","השלמה מותנית בראיות","א"*size,"סוף האפיון"]
        doc["tabs"][0]["documentTab"]["body"]["content"]=[
            {"paragraph":{"elements":[{"textRun":{"content":text+"\n"}}]}} for text in paragraphs]
    class FakeResponse:
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def raise_for_status(self): pass
        def iter_content(self,chunk_size):
            yield json.dumps(doc,ensure_ascii=False).encode()
    get=lambda url,**kwargs:FakeResponse()
    monkeypatch.setattr(governing_spec.requests,"get",get)
    build(57500)
    result=governing_spec.load_governing_spec()
    assert result["health"]=="read_ok" and result["revision"]=="fixture-1.18"
    assert len(result["text"])>57248 and result["text"].endswith("סוף האפיון")
    excerpt=_rules_excerpt(result["text"],budget=4000,phase1=True)
    assert len(excerpt)<=4000 and "6א." in excerpt and "9. הרשאות" in excerpt
    build(governing_spec._MAX_TEXT_CHARS+1)
    assert governing_spec.load_governing_spec()["health"]=="unavailable"
    build(57500)
    doc["documentId"]="incorrect"
    assert governing_spec.load_governing_spec()["health"]=="unavailable"
