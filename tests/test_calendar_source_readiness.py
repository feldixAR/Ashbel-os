"""Owner Calendar readiness is an actual read-only provider check, never a write."""
import io
import urllib.error
from unittest.mock import Mock

from services.integrations import source_readiness as readiness
from services.integrations import calendar


class Response:
    status = 200
    def __enter__(self):
        return self
    def __exit__(self, *args):
        pass
    def read(self, limit):
        assert limit == 5000
        return b'{"items":[]}'


def test_read_only_owner_calendar_probe_respects_existing_service_identity(monkeypatch):
    monkeypatch.setattr(calendar, "GOOGLE_CALENDAR_TOKEN", "TEST_ONLY")
    monkeypatch.setattr(calendar, "_calendar_authorization",
                        lambda: ("TEST_ONLY", "feldix@gmail.com"))
    query = Mock(return_value=Response())
    monkeypatch.setattr(readiness, "_read_calendar_access", readiness._read_calendar_access)
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", query)
    assert readiness._read_calendar_access() == "read_ok_write_not_verified"
    req = query.call_args.args[0]
    assert req.get_method() == "GET"
    assert "feldix%40gmail.com/events?maxResults=1" in req.full_url
    assert "TEST_ONLY" in req.headers["Authorization"]


def test_calendar_provider_denial_never_reports_success(monkeypatch):
    monkeypatch.setattr(calendar, "GOOGLE_CALENDAR_TOKEN", "TEST_ONLY")
    monkeypatch.setattr(calendar, "_calendar_authorization",
                        lambda: ("TEST_ONLY", "feldix@gmail.com"))
    import urllib.request
    def reject(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 403, "denied", None, None)
    monkeypatch.setattr(urllib.request, "urlopen", reject)
    assert readiness._read_calendar_access() == "permission_not_verified"


def test_calendar_disconnected_skips_google_io(monkeypatch):
    monkeypatch.setattr(calendar, "GOOGLE_CALENDAR_TOKEN", "")
    monkeypatch.setattr(calendar, "_service_account_calendar_configured", lambda: False)
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen",
                        Mock(side_effect=AssertionError("no API read")))
    assert readiness._read_calendar_access() == "not_verified"
