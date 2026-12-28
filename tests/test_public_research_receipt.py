"""Offline tests: no live API calls or external writes."""
from datetime import date
from unittest.mock import Mock
import pytest

from services.storage.db import create_all_tables
from services.business_events.research_receipt import research_once
from routing.provider_access import ProviderAccessBlocked


def test_receipt_reuses_scope_and_day_without_rebilling(monkeypatch):
    create_all_tables()
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS", "example.test")
    receipt = {"signals": [], "consulted_urls": {"https://example.test/a"},
               "search_calls": 1, "provider_trace": {"provider_response_id": "fixture"}}
    fetch = Mock(return_value=receipt)
    first = research_once(["פתח תקווה", "ראש העין"], date(2030, 1, 2), fetch)
    second = research_once(["ראש העין", "פתח תקווה"], date(2030, 1, 2), fetch)
    assert not first["reused"] and second["reused"]
    assert second["consulted_urls"] == first["consulted_urls"]
    assert second["search_calls"] == 0 and second["source_search_calls"] == 1
    assert second["searched_at"] == first["searched_at"]
    fetch.assert_called_once()
    third = research_once(["ראש העין", "פתח תקווה"], date(2030, 1, 3), fetch)
    assert not third["reused"] and fetch.call_count == 2


def test_uncertain_provider_attempt_is_not_retried(monkeypatch):
    create_all_tables()
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS", "example.test")
    fetch = Mock(side_effect=RuntimeError("fixture failure"))
    with pytest.raises(RuntimeError):
        research_once(["אריאל"], date(2030, 1, 2), fetch)
    with pytest.raises(ProviderAccessBlocked, match="already_attempted"):
        research_once(["אריאל"], date(2030, 1, 2), fetch)
    fetch.assert_called_once()
