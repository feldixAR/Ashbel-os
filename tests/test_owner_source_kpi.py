
"""No model or local estimates in the governed owner KPI read path."""
from unittest.mock import patch
from flask import Flask
from api.routes import dashboard, owner_chat
from services.integrations.business_source import _dashboard_metrics, _DASHBOARD_METRICS


def test_owner_source_dashboard_no_model_or_dispatch():
    rows = [[], [], ["מדד", "ערך", "משמעות / בסיס אימות"]]
    for label, key in _DASHBOARD_METRICS.items():
        rows.append([label, "123,456" if key == "historical_proposals_value" else "לא ידוע",
                     "תיעוד בלבד"])
    context = {"dashboard_metrics": _dashboard_metrics(rows, "fixture"),
               "lead_review": {"identified_records": 10}}
    with Flask(__name__).app_context(), \
            patch.object(owner_chat, "_model_answer") as model, \
            patch.object(owner_chat, "_execute_plan") as execute:
        response, status = owner_chat._respond_context("מה מצב העסק?", {}, "fixture",
                                                        context, "ashbelos:owner-console")
        assert status == 200
        data = response.get_json()["data"]
        assert data["source_read_only"] is True
        assert data["intent"] == "owner_source_kpi_only"
        assert "123,456" in data["message"]
        assert "רווח תפעולי בפועל: לא ידוע" in data["message"]
        assert "לא אימות חשבונאי" in data["message"]
        response, status = owner_chat._respond_context("מה מצב העסק?", {}, "fixture",
                                                        {}, "ashbelos:owner-console")
        assert status == 503
        model.assert_not_called()
        execute.assert_not_called()


def test_governed_mode_blocks_legacy_local_dashboard_routes():
    with Flask(__name__).app_context(), \
            patch("services.integrations.business_source.enabled", return_value=True), \
            patch("engines.dashboard_engine.build_dashboard") as legacy:
        for route in (dashboard.get_dashboard, dashboard.get_dashboard_text, dashboard.get_kpis, dashboard.get_alerts):
            _, status = route()
            assert status == 409
        legacy.assert_not_called()
