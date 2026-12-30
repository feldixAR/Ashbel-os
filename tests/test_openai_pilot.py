"""Offline transport admission regression; no real credentials or network."""
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest

from routing.provider_access import ProviderAccessBlocked
from services.business_events import openai_pilot, openai_responses


def test_pilot_requires_explicit_gate_and_exact_model(monkeypatch):
    monkeypatch.delenv("ASHBEL_OPENAI_PILOT_ENABLED", raising=False)
    monkeypatch.setenv("ASHBEL_SPECIALIST_PROVIDER", "openai")
    with pytest.raises(ProviderAccessBlocked, match="openai_plan_access_pending"):
        openai_pilot.authorize(openai_pilot.MODEL)
    monkeypatch.setenv("ASHBEL_OPENAI_PILOT_ENABLED", "true")
    with pytest.raises(ProviderAccessBlocked, match="openai_pilot_model_not_allowed"):
        openai_pilot.authorize("expensive-or-unknown-model")
    openai_pilot.authorize(openai_pilot.MODEL)


def test_real_adapter_reserves_before_sdk_and_settles_receipt(monkeypatch):
    import openai
    for k, v in {"ASHBEL_OPENAI_PILOT_ENABLED": "true",
                 "ASHBEL_SPECIALIST_PROVIDER": "openai",
                 "ASHBEL_OPENAI_SPECIALIST_MODEL": openai_pilot.MODEL,
                 "OPENAI_API_KEY": "fixture-only"}.items():
        monkeypatch.setenv(k, v)
    actions = []
    response = NS(status="completed", model=openai_pilot.MODEL, id="fixture",
                  usage=NS(input_tokens=100, output_tokens=20, total_tokens=120),
                  output_text='{"role":"sales"}')
    def reserve(model, *, research):
        assert model == openai_pilot.MODEL and not research
        actions.append("reserve")
        return "fixture-reservation"
    def settle(ident, receipt):
        assert ident == "fixture-reservation" and receipt is response
        actions.append("settle")
    def create(**kw):
        assert actions == ["reserve"]
        assert kw["model"] == openai_pilot.MODEL and kw["store"] is False
        assert kw["service_tier"] == "default" and kw["reasoning"] == {"effort": "none"}
        assert kw["max_output_tokens"] == 100
        return response
    factory = MagicMock()
    factory.return_value.__enter__.return_value.responses.create.side_effect = create
    monkeypatch.setattr(openai, "OpenAI", factory)
    monkeypatch.setattr(openai_pilot, "reserve", reserve)
    monkeypatch.setattr(openai_pilot, "settle", settle)
    result = openai_responses.invoke("sales", "rules", "fixture request", max_tokens=100, timeout=5)
    assert actions == ["reserve", "settle"] and result.provider_response_id == "fixture"
    assert factory.call_args.kwargs["max_retries"] == 0
    assert factory.call_args.kwargs["base_url"] == "https://api.openai.com/v1"
    factory.reset_mock()
    def blocked(*a, **k):
        raise ProviderAccessBlocked("openai_pilot_lifetime_limit")
    monkeypatch.setattr(openai_pilot, "reserve", blocked)
    with pytest.raises(ProviderAccessBlocked, match="openai_pilot_lifetime_limit"):
        openai_responses.invoke("sales", "rules", "request", max_tokens=100, timeout=5)
    factory.assert_not_called()


def test_guard_diagnostic_separates_unsettled_holds_and_settled_estimates(monkeypatch):
    rows = [
        NS(action="research", output_data={"guard_micro_usd": 850_000, "settled": False}),
        NS(action="research", output_data={"guard_micro_usd": 21_000, "settled": True}),
        NS(action="text", output_data={"guard_micro_usd": 270_000, "settled": False}),
    ]
    monkeypatch.setattr(openai_pilot, "LIMIT_MICRO_USD", 1_500_000)
    summary = openai_pilot._ledger_summary(rows)
    assert summary["guarded_micro_usd"] == 1_141_000
    assert summary["unsettled_hold_micro_usd"] == 1_120_000
    assert summary["settled_guard_estimate_micro_usd"] == 21_000
    assert summary["reservations"] == 3 and summary["research_reservations"] == 2
    assert summary["research_admission_blocker"] == "guarded_amount_limit"
    assert summary["text_admission_blocker"] is None
    assert summary["actual_billing_verified"] is False
    assert rows[0].output_data == {"guard_micro_usd": 850_000, "settled": False}
    rows[0].output_data["guard_micro_usd"] = "invalid"
    with pytest.raises(ProviderAccessBlocked, match="ledger_unverified"):
        openai_pilot._ledger_summary(rows)
