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


def test_live_adapter_is_retired_even_if_old_flags_are_enabled(monkeypatch):
    import openai
    for k,v in {"ASHBEL_OPENAI_PILOT_ENABLED":"true", "ASHBEL_SPECIALIST_PROVIDER":"openai", "ASHBEL_OPENAI_SPECIALIST_MODEL":openai_pilot.MODEL,"OPENAI_API_KEY":"fixture-only"}.items():
        monkeypatch.setenv(k,v)
    factory=MagicMock(side_effect=AssertionError("live SDK must not initialize"))
    reserve=MagicMock(side_effect=AssertionError("retired pilot must not reserve"))
    monkeypatch.setattr(openai,"OpenAI",factory)
    monkeypatch.setattr(openai_pilot,"reserve",reserve)
    with pytest.raises(ProviderAccessBlocked,match="subscription_only_no_inference_api"):
        openai_responses.invoke("sales","rules","request",max_tokens=100,timeout=5)
    with pytest.raises(ProviderAccessBlocked,match="subscription_only_no_inference_api"):
        openai_responses.research_public_opportunities(["אריאל"],__import__("datetime").date.today())
    with pytest.raises(ProviderAccessBlocked,match="subscription_only_no_inference_api"):
        with openai_responses._client(openai_pilot.MODEL,"fixture-only",5,None): pass
    factory.assert_not_called(); reserve.assert_not_called()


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


def test_guard_exposes_all_limits_without_changing_admission(monkeypatch):
    monkeypatch.setattr(openai_pilot, "MAX_CALLS", 2)
    monkeypatch.setattr(openai_pilot, "MAX_RESEARCH_CALLS", 2)
    monkeypatch.setattr(openai_pilot, "LIMIT_MICRO_USD", 1_500_000)
    rows = [NS(action="research", output_data={"guard_micro_usd": 850_000,"settled":False}),
            NS(action="research", output_data={"guard_micro_usd": 21_000,"settled":True})]
    snapshot = openai_pilot._ledger_summary(rows)
    assert snapshot["research_admission_blocker"] == "request_count_limit"
    assert snapshot["research_admission_blockers"] == [
        "request_count_limit","research_count_limit","guarded_amount_limit"]
    assert snapshot["text_admission_blockers"] == ["request_count_limit"]
    assert snapshot["remaining_requests"] == snapshot["remaining_research_reservations"] == 0
    assert snapshot["remaining_guard_micro_usd"] == 629_000
    assert not snapshot["actual_billing_verified"]
    legacy = openai_pilot.public_guard_diagnostic({"status":"verified_guard_ledger",
        "research_admission_blocker":"research_count_limit","reservations":True,
        "actual_billing_verified":True,"secret":"private"})
    assert legacy["research_admission_blocker"]=="research_count_limit"
    assert legacy["research_admission_blockers"] is None and legacy["reservations"] is None
    assert "secret" not in legacy and legacy["actual_billing_verified"] is False


def test_screening_forces_direct_collection_even_with_legacy_spend_flags(monkeypatch):
    from services.business_events import research_receipt
    from unittest.mock import Mock
    for name,value in {"ASHBEL_OPENAI_PILOT_ENABLED":"true","ASHBEL_SPECIALIST_PROVIDER":"openai","ASHBEL_OPENAI_SPECIALIST_MODEL":openai_pilot.MODEL,"ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS":"guard-fixture.test"}.items():
        monkeypatch.setenv(name,value)
    context={"health":"read_ok","source_freshness":"verified_same_version","source_coverage":{"לידים":{"rows":10}},"snapshot_sha256":"a"*64,"governing_spec":{"health":"read_ok","revision":"fixture"},"prospect_records":[],"lead_review":{"identified_records":0}}
    def claim(*args,**kw):
        assert kw["prefer_direct"] is True
        return args[2]()
    external=Mock(side_effect=AssertionError("network provider must not be invoked"))
    monkeypatch.setattr(research_receipt,"research_once",claim)
    monkeypatch.setattr(openai_responses,"research_public_opportunities",external)
    result=openai_responses.screen_live_opportunities(context,["אריאל"],axis="private_homes",allow_paid_discovery=True)
    assert result["reason"]=="public_research_direct_only"
    external.assert_not_called()


def test_quota_explanation_accounts_for_held_and_metered_without_leaking_trace():
    import json
    held=NS(action="research",tokens_input=None,tokens_output=None,
            output_data={"guard_micro_usd":850_000,"settled":False})
    settled=NS(action="research",tokens_input=100,tokens_output=20,
               output_data={"guard_micro_usd":20_040,"settled":True,"provider_response_id":"PRIVATE_ID"})
    text=NS(action="text",tokens_input=200,tokens_output=30,
            output_data={"guard_micro_usd":73,"settled":True,"provider_response_id":"PRIVATE_TEXT"})
    trace={"provider":"openai","provider_response_id":"PRIVATE_ID",
           "measured_usage":{"input_tokens":100,"output_tokens":20,"total_tokens":120},
           "research_tool_receipt":{"response_status":"completed","count_status":"within_limit","search_calls":2},
           "private":"secret"}
    success=NS(status="done",output_data={"provider_trace":trace})
    duplicate=NS(status="failed",output_data={"provider_trace":trace,"reason":"private-person"})
    denied=NS(status="failed",output_data={"reason":"openai_pilot_lifetime_limit"})
    unknown=NS(status="running",output_data={})
    report=openai_pilot._quota_explanation([held,settled,text],[success,duplicate,denied,unknown])
    assert report["status"]=="verified_durable_ledger"
    assert report["actual_billing_verified"] is False
    assert report["reservation_kinds"]["research"]["unsettled_hold_micro_usd"]==850_000
    assert report["reservation_kinds"]["research"]["settled_input_tokens"]==100
    research=report["historical_research_receipts"]
    assert research["unique_provider_trace_count"]==1 and research["duplicate_provider_trace_count"]==1
    assert research["matched_settled_reservation_count"]==1 and research["observed_tool_calls"]==2
    assert research["explicit_no_provider_count"]==1 and research["unknown_provider_outcome_count"]==1
    assert research["observed_input_tokens"]==100 and research["usage_not_additive_to_guard_estimates"]
    assert all(v not in json.dumps(report) for v in ["PRIVATE_ID","PRIVATE_TEXT","private-person","secret"])


def test_quota_snapshot_rejects_nonpostgres_and_ledger_corruption(monkeypatch):
    from contextlib import contextmanager
    from services.storage import db
    session=MagicMock()
    session.bind.dialect.name="sqlite"
    @contextmanager
    def readonly():
        yield session
    monkeypatch.setattr(db,"get_session",readonly)
    result=openai_pilot.quota_explanation_snapshot()
    assert result=={"status":"blocked","reason":"openai_pilot_durable_budget_unavailable","actual_billing_verified":False}
    session.query.assert_not_called()
    session.bind.dialect.name="postgresql"
    session.query.return_value.filter.return_value.all.return_value=[
        (openai_pilot.LEDGER_TYPE,"research","done",None,None,"private-corrupt",False,None,None,None)]
    result=openai_pilot.quota_explanation_snapshot()
    assert result=={"status":"blocked","reason":"openai_pilot_budget_ledger_unverified","actual_billing_verified":False}
    session.add.assert_not_called()
    session.execute.assert_not_called()
    session.query.return_value.filter.return_value.all.return_value=[
        (openai_pilot.LEDGER_TYPE,"research","done",None,None,850_000,False,None,None,None)]
    result=openai_pilot.quota_explanation_snapshot()
    assert result["guard"]["guarded_micro_usd"]==850_000
    assert result["reservation_kinds"]["research"]["unsettled_count"]==1
    session.add.assert_not_called()
