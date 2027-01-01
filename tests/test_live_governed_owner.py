"""Acceptance safeguards for live governing spec in free-language owner chat."""
from unittest.mock import Mock

import pytest
from flask import Flask

from api.routes import owner_chat


@pytest.fixture(autouse=True)
def _flask_context():
    app = Flask(__name__)
    with app.app_context():
        yield


def _base(monkeypatch):
    monkeypatch.setenv("ASHBEL_LIVE_SPEC_REQUIRED", "true")
    monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE", "owner_internal")
    monkeypatch.setattr(owner_chat.runtime, "enabled", lambda: True)
    monkeypatch.setattr(owner_chat, "load_business_context",
                        lambda: {"health": "read_ok", "actions": [],
                                 "decisions": [], "capacity_state": "confirmed"})


def test_owner_request_does_not_pretend_spec_verified_when_unreachable(monkeypatch):
    _base(monkeypatch)
    from services.integrations import governing_spec
    monkeypatch.setattr(governing_spec, "load_governing_spec",
                        lambda: {"health": "unavailable"})
    model = Mock()
    monkeypatch.setattr(owner_chat, "_model_answer", model)
    response, status = owner_chat.respond("מה עלינו לעשות עכשיו?", {})
    assert status == 503
    assert "האפיון המחייב אינו נגיש" in response.get_json()["error"]
    model.assert_not_called()


def test_owner_request_includes_latest_spec_in_model_context(monkeypatch):
    _base(monkeypatch)
    from services.integrations import governing_spec
    calls = []
    def newest():
        calls.append(1)
        return {"health": "read_ok", "revision": "revision-live",
                "text": "שינוי החלטת בעלים 6.12.2026: העדף עסקה חמה"}
    monkeypatch.setattr(governing_spec, "load_governing_spec", newest)

    def model_answer(message, state, context, candidates, item, **kwargs):
        assert context["governing_spec"]["revision"] == "revision-live"
        assert "עסקה חמה" in context["governing_spec"]["text"]
        return {"intent": "answer", "answer": "העדיפות היא לעסקה חמה."}
    monkeypatch.setattr(owner_chat, "_model_answer", model_answer)
    first, first_status = owner_chat.respond("מה עושים עכשיו?", {})
    second, second_status = owner_chat.respond("ואם יש שיחה שהובטחה?", {})
    assert first_status == second_status == 200
    assert len(calls) == 2  # every new owner request, no stale memory
    assert "עסקה חמה" in first.get_json()["data"]["message"]


def test_live_spec_is_part_of_openai_model_system_prompt(monkeypatch):
    from services.business_events import openai_responses
    provider = Mock(return_value='{"intent":"answer","answer":"לפי הגרסה העדכנית."}')
    monkeypatch.setattr(openai_responses, "invoke_owner", provider)
    ctx = {
        "actions": [], "as_of_date_il": "2026-12-06",
        "governing_spec": {"health": "read_ok", "revision": "rev-17",
                           "text": "החלטה מחייבת חדשה: אין לפנות לפני אישור."}
    }
    result = owner_chat._model_answer("מה השתנה?", {}, ctx, [], None)
    assert result["intent"] == "answer"
    assert "החלטה מחייבת חדשה" in provider.call_args.args[0]
    assert provider.call_args.kwargs["output_schema"] == owner_chat._OWNER_PLAN_SCHEMA
    provider.assert_called_once()

