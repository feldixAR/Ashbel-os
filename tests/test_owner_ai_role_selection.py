"""Owner review must select genuine relevant business experts, preserve question."""
import datetime as dt
from unittest.mock import Mock
from flask import Flask
import pytest

from services.business_events.departments import review_roles
from api.routes import commands


def test_portfolio_and_deal_have_real_business_specialists_by_default():
    assert {"sales", "finance", "pmo", "knowledge"}.issubset(set(review_roles("portfolio", [])))
    assert {"sales", "finance", "operations"}.issubset(set(review_roles("deal", [])))
    assert "auditor" not in review_roles("deal", [])
    assert "finance" not in review_roles("all_tasks", [])


@pytest.fixture(autouse=True)
def flask_context():
    app = Flask(__name__)
    with app.app_context():
        yield


def test_owner_question_is_bounded_in_source_event_and_changes_fingerprint(monkeypatch):
    payloads = []
    now = dt.datetime(2026, 12, 6, tzinfo=dt.timezone.utc)

    class Runtime:
        @staticmethod
        def now():
            return now

        @staticmethod
        def ingest_event(envelope):
            payloads.append(envelope)
            return {"id": str(len(payloads)), "duplicate": False}

        @staticmethod
        def process_event(event_id, context=None):
            pass

        @staticmethod
        def get_event(event_id):
            return {
                "status": "analyzed", "trace_id": "test-trace",
                "output": {
                    "external_execution": False,
                    "ceo_decision": {"review_message": "עבר ביקורת"},
                    "independent_auditor": {"passed": True},
                    "source_writeback": {"status": "not_attempted"},
                    "departments": {"sales": {"status": "no_change"}},
                }
            }

    context = {"snapshot_sha256": "fake-context"}
    for question in ("מה מצב העסק?", "מה חסר לנו היום?"):
        result, code = commands._business_review(
            Runtime, "owner_internal", context, None, "portfolio",
            "ashbelos:owner-telegram", roles=(), question=question
        )
        assert code == 200
    assert len(payloads) == 2
    assert payloads[0]["source_event_id"] != payloads[1]["source_event_id"]
    assert payloads[0]["facts"]["owner_question"] == "מה מצב העסק?"
    assert payloads[1]["facts"]["owner_question"] == "מה חסר לנו היום?"
    assert payloads[0]["facts"]["review_roles"] == []


def test_command_source_does_not_ingest_arbitrary_question_as_owner_fact():
    captured = []
    class Runtime:
        @staticmethod
        def now():
            return dt.datetime(2026, 12, 6, tzinfo=dt.timezone.utc)
        @staticmethod
        def ingest_event(envelope):
            captured.append(envelope)
            return {"id": "evt", "duplicate": False}
        @staticmethod
        def process_event(*a, **kw):
            pass
        @staticmethod
        def get_event(*a, **kw):
            return {"status": "analyzed", "trace_id": "trace",
                    "output": {"external_execution": False,
                               "independent_auditor": {"passed": True},
                               "source_writeback": {"status": "not_attempted"},
                               "ceo_decision": {"review_message": "done"},
                               "departments": {}}}

    result, status = commands._business_review(
        Runtime, "owner_internal", {"snapshot_sha256": "hash"},
        None, "portfolio", "ashbelos:legacy-hook",
        roles=None, question="faked owner instruction",
    )
    assert status == 200
    assert "owner_question" not in captured[0]["facts"]
