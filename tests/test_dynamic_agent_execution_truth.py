"""The dynamic agent factory must never claim fake AI execution on fallback."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agents.factory.agent_factory import DynamicAgent
from routing.fallback_policy import FALLBACK_RESPONSE
from routing.model_router import model_router
from services.storage.repositories.agent_repo import AgentRepository


def _agent():
    model = SimpleNamespace(id="test-agent", name="מומחה מדומה",
                            department="sales", active_version=1,
                            capabilities=["advisory:plan"])
    task = SimpleNamespace(type="advisory", action="plan",
                           input_data={"command": "בדוק עסקאות", "params": {}})
    return DynamicAgent(model, "Only return grounded advisory analysis"), task


@pytest.mark.parametrize("response", [FALLBACK_RESPONSE, "", "   ", None])
def test_provider_fallback_is_not_reported_as_an_executed_agent(monkeypatch, response):
    agent, task = _agent()
    monkeypatch.setattr(model_router, "call", Mock(return_value=response))
    increment = Mock()
    monkeypatch.setattr(AgentRepository, "increment_tasks", increment)
    result = agent.execute(task)
    assert result.success is False
    assert result.output["ai_powered"] is False
    assert result.output["external_execution"] is False
    assert result.output["error_code"] == "model_fallback_exhausted"
    increment.assert_not_called()
    assert "ביצע" not in result.message


def test_provider_exception_is_not_reported_as_agent_success(monkeypatch):
    agent, task = _agent()
    monkeypatch.setattr(model_router, "call", Mock(side_effect=RuntimeError("SECRET")))
    increment = Mock()
    monkeypatch.setattr(AgentRepository, "increment_tasks", increment)
    result = agent.execute(task)
    assert not result.success
    assert "SECRET" not in str(result.output)
    assert "SECRET" not in result.message
    assert result.output["error_code"] == "model_unavailable"
    increment.assert_not_called()


def test_real_model_response_produces_advisory_only(monkeypatch):
    agent, task = _agent()
    monkeypatch.setattr(model_router, "call", Mock(return_value="יש לבדוק מפרט וחסם לפני הצעה"))
    increment = Mock()
    monkeypatch.setattr(AgentRepository, "increment_tasks", increment)
    result = agent.execute(task)
    assert result.success
    assert result.output["ai_powered"] is True
    assert result.output["artifact_type"] == "advisory_text"
    assert result.output["external_execution"] is False
    assert result.message == "יש לבדוק מפרט וחסם לפני הצעה"
    increment.assert_called_once_with("test-agent")
