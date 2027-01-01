from agents.departments.executive import maintenance_agent


def test_health_proposals_leave_historic_and_active_policy_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(maintenance_agent, '_REPO_ROOT', tmp_path)
    old=tmp_path/'CLAUDE.md'; old.write_text('historical audit')
    active=tmp_path/'AGENTS.md'; active.write_text('approved policy')
    result=maintenance_agent.MaintenanceAgent().propose_improvements({
        'failed_intents':1,'low_confidence':0,'total_calls':0,
        'total_cost_usd':0, 'expensive_agents':{}})
    assert 'Failed intents (7d): 1' in result
    assert old.read_text()=='historical audit' and active.read_text()=='approved policy'
