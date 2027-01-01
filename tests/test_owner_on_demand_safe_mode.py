"""No paid provider calls while plan access is pending; source-only requests."""
import os
from unittest.mock import Mock, patch

import pytest

from routing.provider_access import ProviderAccessBlocked
from routing.model_router import ModelRouter
from routing.fallback_policy import execute_with_fallback, FALLBACK_RESPONSE
from services.business_events.openai_responses import invoke


def test_no_legacy_transport_with_existing_key():
    with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "synthetic", "OPENAI_API_KEY": "synthetic"}):
        with pytest.raises(ProviderAccessBlocked):
            ModelRouter.call_model(Mock(), "system", "request", timeout=5)


def test_no_extra_api_billing_with_configured_key():
    with patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic",
                                "ASHBEL_OPENAI_SPECIALIST_MODEL": "synthetic"}):
        with pytest.raises(ProviderAccessBlocked):
            invoke("specialist_review", "system", "request", max_tokens=100, timeout=5)


def test_access_denial_does_not_fallback_or_record_cost():
    with patch("routing.model_registry.fallback_chain", return_value=[Mock()]), \
            patch.object(ModelRouter, "call_model", side_effect=ProviderAccessBlocked("pending")) as model:
        assert execute_with_fallback(Mock(), "s", "u") == FALLBACK_RESPONSE
        assert model.call_count == 1
    router = ModelRouter()
    with patch.object(router, "_select_model", return_value=Mock()), \
            patch("routing.fallback_policy.execute_with_fallback", return_value=FALLBACK_RESPONSE), \
            patch.object(router, "_record_cost") as cost:
        assert router.call("sales", "s", "u") == FALLBACK_RESPONSE
        cost.assert_not_called()


def test_owner_source_queue_is_read_only_and_no_specialist_dispatch():
    from flask import Flask
    from api.routes import owner_chat
    with Flask(__name__).app_context(), \
            patch.object(owner_chat, "_conversation_scope", return_value=([], None, [])), \
            patch.object(owner_chat, "_model_answer", return_value=None), \
            patch.object(owner_chat, "_task_page", return_value=("רשומה בדוקה", {"fixture"})), \
            patch.object(owner_chat, "_review") as review, \
            patch.object(owner_chat, "_execute_plan") as execute:
        response, status = owner_chat._respond_context(
            "מה עושים עכשיו?", {}, "fixture", {}, "ashbelos:owner-console")
        assert status == 200
        data = response.get_json()["data"]
        assert data["source_read_only"] is True
        assert data["intent"] == "owner_source_tasks_only"
        assert "רשומה בדוקה" in data["message"]
        assert "לא ייעוץ מומחים" in data["message"]
        review.assert_not_called()
        execute.assert_not_called()



def test_source_queue_continuation_requires_existing_tasks_context():
    from flask import Flask
    from api.routes import owner_chat
    with Flask(__name__).app_context(), \
            patch.object(owner_chat, "_conversation_scope", return_value=([], None, [])), \
            patch.object(owner_chat, "_model_answer", return_value=None), \
            patch.object(owner_chat, "_task_page", return_value=("עמוד שני", {"a", "b"})) as page, \
            patch.object(owner_chat, "_review") as review, \
            patch.object(owner_chat, "_execute_plan") as execute:
        state = {"last_intent": "owner_source_tasks_only", "last_queue": "tasks",
                 "task_seen": ["a"], "task_offset": 1}
        response, status = owner_chat._respond_context(
            "תמשיך", state, "fixture", {}, "ashbelos:owner-console")
        assert status == 200
        page.assert_called_once_with({}, state, "more")
        data = response.get_json()["data"]
        assert data["task_seen"] == ["a", "b"]
        assert data["source_read_only"] is True
        page.reset_mock()
        response, status = owner_chat._respond_context(
            "תמשיך", {}, "fixture", {}, "ashbelos:owner-console")
        assert status == 503
        response, status = owner_chat._respond_context(
            "תמשיך", {**state, "last_intent": "owner_source_status_only"},
            "fixture", {}, "ashbelos:owner-console")
        assert status == 503
        page.assert_not_called()
        review.assert_not_called()
        execute.assert_not_called()


def test_retired_specialist_provider_fails_before_any_transport(monkeypatch):
    from services.business_events import ai_specialists
    monkeypatch.setenv("ASHBEL_SPECIALIST_PROVIDER", "anthropic")
    with patch("services.business_events.openai_responses.invoke") as invoke, \
            patch.object(ModelRouter, "call_model") as generic:
        with pytest.raises(ProviderAccessBlocked):
            ai_specialists._invoke_model("specialist_review", "system", "prompt")
        invoke.assert_not_called()
        generic.assert_not_called()
