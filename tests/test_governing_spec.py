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
