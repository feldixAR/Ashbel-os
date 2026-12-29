"""Independent live-workbook contract tests; fixtures are not customer records."""
from unittest.mock import patch

from services.integrations.pricing_reference import audit_project_spec, _AUDIT_SHEETS


def _tables():
    t = {k: [[], [], [], h[:]] for k, (_, h) in _AUDIT_SHEETS.items()}
    t["plans"] += [
        ["test", "1", "1000", "1200", "1", "7000", "הזזה", "בידודית", "ללא", "0", "Q1-01", "1", "תכנון", "fixture"],
        ["test", "2,3", "600", "800", "1", "ממד", "ממד", "", "", "0", "", "1", "תכנון", "fixture"],
        ["test", "4", "1200", "1200", "1", "", "", "", "", "", "", "1", "תכנון", "fixture"],
    ]
    t["quotes"] += [
        ["Q1-01", "Q1", "test", "2026-12-15", "1", "1000", "1220", "280", "1", "7000", "הזזה", "בידודית", "תריס", "1,100.50", "1,100.50", "1", "הצעת מתחרה", "1", "", "fixture"],
        ["Q1-02", "Q1", "test", "2026-12-15", "4", "1200", "1200", "0", "1", "7000", "הזזה", "בידודית", "ללא", "900", "900", "1", "הצעת מתחרה", "1", "", "fixture"],
    ]
    t["gaps"] += [["test", "1", "Q1-01", "גובה שונה", "בדיקה", "fixture", "fixture"]]
    t["controls"] += [["Q1", "test", "2", "2", "2000.50", "2000.50", "0", "360.09", "2360.59", "0", "fixture"]]
    return t


def test_project_audit_reports_links_gaps_exclusions_and_historical_arithmetic():
    result = audit_project_spec("test", tables=_tables())
    assert result["status"] == "review_required"
    a, b, c = result["openings"]
    assert a["status"] == "linked_unapproved"
    assert "גובה שונה או אינו בר השוואה" in a["issues"]
    assert "ארגז שונה או אינו בר השוואה" in a["issues"]
    assert b["status"] == "excluded_mamad"
    assert b["issues"] == ["כמות אינה תואמת למספר סימוני פתח"]
    assert c["status"] == "unmapped"  # same dimensions are not a source link
    assert result["quote_candidates"][0]["source_total_agorot_ex_vat"] == 200050
    assert result["recorded_gaps"][0]["ref"] == "פערי מפרט!A5:G5"
    assert result["supplier_price_verified"] is False
    assert result["profit_ils"] is None
    assert result["binding_quote"] is False


def test_bad_totals_no_amount_and_interruptions_fail_closed():
    t = _tables()
    t["quotes"][4][14] = "1100"
    r = audit_project_spec("test", tables=t)
    assert r["quote_candidates"][0] == {"quote": "Q1", "arithmetic": "blocked"}
    t = _tables()
    t["plans"].insert(5, [])
    assert audit_project_spec("test", tables=t)["status"] == "blocked"


def test_wrong_project_no_fuzzy_match_or_model():
    assert audit_project_spec("tes", tables=_tables())["status"] == "blocked"
    t = _tables()
    t["quotes"][4][2] = "other"
    r = audit_project_spec("test", tables=t)
    assert r["openings"][0]["status"] == "unmapped"


def test_owner_read_only_route_never_dispatches_model_or_writes():
    from flask import Flask
    from api.routes import owner_chat
    with Flask(__name__).app_context(), \
            patch("services.integrations.pricing_reference.audit_project_spec",
                  side_effect=lambda name: audit_project_spec(name, tables=_tables())), \
            patch.object(owner_chat, "_model_answer") as model, \
            patch.object(owner_chat, "_execute_plan") as execute:
        response, status = owner_chat._respond_context(
            "בדוק פערי מפרט של test", {}, "fixture", {}, "ashbelos:owner-console")
        assert status == 200
        data = response.get_json()["data"]
        assert data["intent"] == "owner_source_project_audit"
        assert data["source_read_only"] is True
        assert "ללא AI" in data["message"]
        assert data["pricing_source_version"].startswith("sha256:")
        model.assert_not_called()
        execute.assert_not_called()


def _two_quotes():
    t = _tables()
    for row in t["quotes"][4:6]:
        copy = row[:]
        copy[0] = copy[0].replace("Q1", "Q2")
        copy[1] = "Q2"
        copy[16] = "אור זיו — ייצור בלבד לפי הבעלים"
        t["quotes"].append(copy)
    control = t["controls"][4][:]
    control[0] = "Q2"
    t["controls"].append(control)
    return t


def test_same_recorded_dimensions_never_certify_equivalent_supplier_cost():
    r = audit_project_spec("test", tables=_two_quotes())
    c = r["quote_comparisons"][0]
    assert c["matched_parts"] == c["exact_recorded_matches"] == 2
    assert c["reason"] == "commercial_and_technical_scope_unverified"
    assert c["price_bases"] == ["bundle_or_scope_unverified", "manufacturing_owner_reported"]
    assert c["status"] == "blocked" and c["comparable_full_cost_ils"] is None
    assert c["price_difference_ils"] is None and c["profit_ils"] is None
    assert set(r["procurement_routes"]) == {
        "manufacturing_only", "manufacturing_and_installation", "installation_only"}


def test_comparison_flags_missing_and_different_fields_per_opening():
    t = _two_quotes()
    t["quotes"][6][7] = ""
    t["quotes"][7][11] = "טריפלקס"
    c = audit_project_spec("test", tables=t)["quote_comparisons"][0]
    assert c["reason"] == "specifications_differ_or_incomplete"
    assert c["matched_parts"] == 2 and c["exact_recorded_matches"] == 0
    assert c["differences"][0] == {"part": "1", "issues": ["ארגז חסר"],
        "refs": ["מחירי מקור!A5:T5", "מחירי מקור!A7:T7"]}
    assert c["differences"][1]["issues"] == ["זיגוג שונה"]
    assert c["price_difference_ils"] is None


def test_duplicate_opening_identity_and_bad_source_total_block_comparison():
    t = _two_quotes()
    t["quotes"][7][4] = t["quotes"][6][4]
    c = audit_project_spec("test", tables=t)["quote_comparisons"][0]
    assert c["reason"] == "ambiguous_part_identity"
    t = _two_quotes()
    t["quotes"][7][14] = "123"
    c = audit_project_spec("test", tables=t)["quote_comparisons"][0]
    assert c["reason"] == "source_totals_unverified"


def test_owner_comparison_question_uses_current_source_audit_without_external_action():
    from flask import Flask
    from api.routes import owner_chat
    with Flask(__name__).app_context(), \
            patch("services.integrations.pricing_reference.audit_project_spec",
                  side_effect=lambda name: audit_project_spec(name, tables=_two_quotes())), \
            patch.object(owner_chat, "_model_answer") as model, \
            patch.object(owner_chat, "_execute_plan") as execute:
        response, status = owner_chat._respond_context(
            "השווה הצעות ספקים של test", {}, "fixture", {}, "ashbelos:owner-console")
        data = response.get_json()["data"]
        assert status == 200 and data["source_read_only"] is True
        assert "אין לחשב הפרש מחיר" in data["message"]
        assert data["quote_comparisons"][0]["status"] == "blocked"
        model.assert_not_called()
        execute.assert_not_called()


def test_source_only_hold_displays_recorded_designer_gate_without_ai():
    from flask import Flask
    from api.routes import owner_chat
    from tests.test_ceo_business_contract import MAOZ_GAP
    tables = _tables()
    tables["gaps"][4] = ["test", "9", "Q1-01", MAOZ_GAP["gap"], MAOZ_GAP["action"], "fixture", "fixture"]
    with Flask(__name__).app_context(), \
         patch("services.integrations.pricing_reference.audit_project_spec",
               side_effect=lambda name: audit_project_spec(name, tables=tables)), \
         patch.object(owner_chat, "_model_answer") as model, \
         patch.object(owner_chat, "_execute_plan") as execute:
        response, status = owner_chat._respond_context(
            "בדוק פערי מפרט של test", {}, "fixture", {}, "ashbelos:owner-console")
        assert status == 200
        message = response.get_json()["data"]["message"]
        assert all(x in message for x in ("HOLD", "פתח 9", "130", "200", "מתכנן", "לפני תמחור"))
        model.assert_not_called()
        execute.assert_not_called()
