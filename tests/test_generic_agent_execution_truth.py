"""Generic fallback must not claim unknown work succeeded or invent source reads."""
from types import SimpleNamespace
from unittest.mock import Mock

from agents.departments.generic.task_agent import GenericTaskAgent


def _task(action="unknown_action", kind="crm"):
    return SimpleNamespace(
        id="isolated-test", action=action, type=kind,
        input_data={"command": "test", "params": {}},
    )


def test_unimplemented_generic_action_is_a_failure():
    result = GenericTaskAgent().execute(_task())
    assert result.success is False
    assert result.output["error_code"] == "handler_not_implemented"
    assert result.output["external_execution"] is False
    assert "לא בוצעה" in result.message


def test_unsupported_generic_data_read_does_not_claim_success():
    result = GenericTaskAgent().execute(_task("read_data", "supplier_prices"))
    assert result.success is False
    assert result.output["error_code"] == "data_source_not_implemented"
    assert result.output["external_execution"] is False


def test_local_crm_read_is_clearly_not_live_authoritative_sheet(monkeypatch):
    from services.storage.repositories.lead_repo import LeadRepository
    from services.storage.repositories.agent_repo import AgentRepository
    monkeypatch.setattr(LeadRepository, "list_all",
                        lambda _: [SimpleNamespace(id="local-1", name="Example",
                                                    status="new", score=0)])
    monkeypatch.setattr(AgentRepository, "get_active",
                        lambda _: [SimpleNamespace(id="test", name="agent",
                                                    department="sales")])
    result = GenericTaskAgent().execute(_task("read_data", "crm"))
    assert result.success is True
    assert result.output["source"] == "local_database_cache_not_authoritative"
    assert result.output["external_execution"] is False
    assert "לא אומת מול CRM Google Sheets" in result.message


def test_generic_failure_does_not_leak_exception_text(monkeypatch):
    from services.storage.repositories.lead_repo import LeadRepository
    monkeypatch.setattr(LeadRepository, "list_all",
                        Mock(side_effect=RuntimeError("PROVIDER_SECRET_PRIVATE")))
    result = GenericTaskAgent().execute(_task("read_data", "crm"))
    assert result.success is False
    assert result.output["error_code"] == "generic_agent_error"
    assert "PROVIDER_SECRET_PRIVATE" not in str(result.output)
    assert "PROVIDER_SECRET_PRIVATE" not in result.message
