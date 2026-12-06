"""No real-sheet writes: idempotent owner contact updates to EXISTING CRM lead rows."""
import datetime
from unittest.mock import Mock

from flask import Flask

from api.routes import owner_chat
from services.integrations import lead_writeback as lead


FAKE = {"id": "BIL-2026-08-048", "name": "צנעני איתן ורעות",
        "range": "'לידים'!A92:AE92"}


def initial():
    cells = [""] * 31
    cells[1] = "חדש"
    cells[7] = FAKE["name"] + "\nא. קשר: איתן"
    cells[10] = "לחייג"
    cells[11] = "מקור: בונים בישראל | טרם שוחחנו"
    cells[12] = FAKE["id"]
    cells[19] = "05/12/2026"
    return cells


def source():
    row = initial()
    calls = []

    def read():
        return row[:]

    def replace(request):
        col = request["range"]["startColumnIndex"]
        assert request["range"]["endColumnIndex"] == col + 1
        assert request["range"]["startRowIndex"] == 91
        assert request["range"]["endRowIndex"] == 92
        assert request["matchEntireCell"] and not request["includeFormulas"]
        calls.append(col)
        if row[col] != request["find"]:
            return 0
        row[col] = request["replacement"]
        return 1
    return row, read, replace, calls


def test_call_no_answer_updates_exact_lead_and_replay_is_idempotent():
    row, read, replace, calls = source()
    fact = "חייגתי לאיתן היום והוא לא ענה"
    first = lead._write_once(read, replace, 11, FAKE, fact,
                             datetime.date(2026, 12, 6))
    assert first["status"] == "verified"
    assert not first["replayed"]
    assert first["verified_changes"] == {"סטטוס": "אין מענה",
                                          "תאריך שיחה אחרונה": "06/12/2026"}
    assert row[1] == "אין מענה"
    assert row[19] == "06/12/2026"
    assert row[11].count("[ashbel-lead-contact:") == 1
    before = len(calls)
    second = lead._write_once(read, replace, 11, FAKE, fact,
                              datetime.date(2026, 12, 6))
    assert second["status"] == "verified"
    assert second["replayed"] and len(calls) == before


def test_closure_explicit_and_ambiguous_statement_never_closes():
    row, read, replace, calls = source()
    explicit = "דיברתי עם איתן והוא סגר עם מישהו אחר"
    done = lead._write_once(read, replace, 11, FAKE, explicit,
                            datetime.date(2026, 12, 6))
    assert done["status"] == "verified"
    assert row[1] == "לא רלוונטי"
    assert row[10] == "ללא פעולה"
    assert row[19] == "06/12/2026"

    negated = lead._facts("דיברתי איתו והוא לא סגר עם אחר", datetime.date(2026, 12, 6))
    assert "סטטוס" not in negated


def test_old_or_internal_event_never_invents_new_call_date():
    today = datetime.date(2026, 12, 6)
    assert "תאריך שיחה אחרונה" not in lead._facts(
        "אתמול התקשרתי למישהו ואין מענה", today
    )
    assert lead._facts("הכנתי טיוטת הצעת מחיר אך לא התקשרתי", today) == {}
    assert lead._facts("מועד מעקב ללקוח בתאריך 15.12?", today) == {}


def test_stale_lead_identity_blocks_without_tampering():
    row, read, replace, calls = source()
    row[12] = "BIL-DIFFERENT-ID"
    result = lead._write_once(read, replace, 11, FAKE, "חייגתי אליו ולא ענה",
                              datetime.date(2026, 12, 6))
    assert result["status"] == "blocked"
    assert result["reason"] == "lead_id_or_row_moved"
    assert not calls


def test_owner_chat_uses_one_selected_lead_and_reports_verified_fields(monkeypatch):
    from services.integrations import lead_writeback
    fact = "חייגתי לאיתן היום והוא לא ענה"
    source_context = {"prospect_records": [FAKE], "health": "read_ok"}
    writer = Mock(return_value={
        "status": "verified", "cell": "'לידים'!L92",
        "replayed": False, "verified_changes": {"סטטוס": "אין מענה"},
    })
    monkeypatch.setattr(lead_writeback, "write_owner_lead_fact", writer)
    with Flask(__name__).app_context():
        response, status = owner_chat._execute_plan(
            {"intent": "update", "fact": fact, "subject": None},
            "owner_internal", source_context, [], None,
            {"subject": FAKE["name"]}, fact
        )
        assert status == 200
        data = response.get_json()["data"]
        assert data["lead_id"] == FAKE["id"]
        assert data["verified_changes"]["סטטוס"] == "אין מענה"
        assert "נרשם ונקרא בחזרה" in data["message"]
    writer.assert_called_once()
    assert writer.call_args.kwargs["source_ref"] == "ashbelos:owner-telegram"


def test_two_mentioned_leads_cannot_be_mutated_using_remembered_subject():
    second = {**FAKE, "id": "BIL-2026-08-049", "name": "משפחת בדיקה אחרת",
              "range": "'לידים'!A93:AE93"}
    result = owner_chat._lead_for_owner_fact(
        "חייגתי לצנעני איתן ורעות וגם למשפחת בדיקה אחרת",
        {"subject": FAKE["name"]},
        {"prospect_records": [FAKE, second]},
    )
    assert result is None


def test_roadblock_regression_real_lead_rows_10_126_and_855():
    for row in (2, 10, 35, 92, 126, 199, 855):
        identity = lead._identity({
            "id": "BIL-2026-08-048",
            "name": "בדיקת זיהוי בלבד",
            "range": "'לידים'!A%s:AE%s" % (row, row),
        })
        assert identity and identity[0] == row
    assert lead._identity({
        "id": "BIL-2026-08-048", "name": "השם",
        "range": "'לידים'!A1:AE1",
    }) is None
