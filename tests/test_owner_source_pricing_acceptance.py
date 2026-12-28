"""Business acceptance for new-owner-text pricing, with no provider spend or CRM writes."""
import json
from unittest.mock import Mock

import pytest
from flask import Flask

from api.routes import owner_chat
from services.integrations import pricing_reference


HEADER = ["פתח", "חבילה", "רוחב", "גובה", "כמות", "התקנה ליח׳",
          "יתר עלויות ליח׳", "רזרבה ליח׳", "שטח מ״ר", "ייצור ליח׳",
          "מצב מקור", "ייצור אחרי הנחה", "עלות שורה", "מכירה שורה",
          "תרומה", "מקור"]


def source_row(package, width, height, price, source="OZ2075"):
    return ["1", package, str(width), str(height), "1", "", "", "", "",
            str(price), "מחיר מקור 2075 לפי תכולתו", "", "", "", "",
            source + "; יצרן/מנוע/מינימום דורשים אימות"]


SOURCE = [HEADER,
          source_row("7000 מונובלוק בידודית", 1500, 1200, 3201),
          source_row("4500 קיפ בידודית חלבית", 600, 800, 841),
          source_row("7000 ללא תריס", 1200, 1050, 1297)]


@pytest.mark.parametrize("package,width,height,price", [
    ("7000 מונובלוק בידודית", 1500, 1200, 3201),
    ("4500 קיפ בידודית חלבית", 600, 800, 841),
    ("7000 ללא תריס", 1200, 1050, 1297),
])
def test_three_source_openings_read_as_reference_not_binding_price(package, width, height, price):
    text = f"בדיקה פנימית: סדרה {package}, פתח {width}×{height} — מה עלות הייצור?"
    answer = pricing_reference.evaluate_openings(
        text, [{"package": package, "width_mm": width,
                "height_mm": height, "quantity": 1}], rows=SOURCE)
    assert answer["status"] == "reference_only"
    assert answer["reference_manufacturing_ils_ex_vat"] == price
    assert answer["profit_ils"] is None
    assert answer["selling_price_ils"] is None
    assert answer["total_cost_ils"] is None
    assert "OZ2075" in answer["note"]


def test_incomplete_multiline_spec_blocks_full_total_not_zero_fills():
    answer = pricing_reference.evaluate_openings(
        "7000 מונובלוק בידודית 1500×1200 וגם 7000 ללא תריס 900×900",
        [{"package": "7000 מונובלוק בידודית", "width_mm": 1500, "height_mm": 1200},
         {"package": "7000 ללא תריס", "width_mm": 900, "height_mm": 900}], rows=SOURCE)
    assert answer["status"] == "blocked"
    assert answer["amount_ils"] is None
    assert len(answer["matched"]) == 1 and len(answer["missing"]) == 1


def test_competitor_quote_must_not_become_manufacturing_cost():
    rows = [HEADER, source_row("7000 מונובלוק בידודית", 1500, 1200,
                              1234, source="M413")]
    answer = pricing_reference.evaluate_openings(
        "7000 מונובלוק בידודית 1500×1200",
        [{"package": "7000 מונובלוק בידודית", "width_mm": 1500, "height_mm": 1200}], rows=rows)
    assert answer["status"] == "blocked" and answer["amount_ils"] is None


def test_model_cannot_add_roller_shutter_or_change_glazing_from_owner_text():
    # Even if the workbook holds such a package at this size, the owner's
    # message lacks proof for the specific option requested by the model.
    row = source_row("7000 מונובלוק טריפלקס", 1500, 1200, 9999)
    answer = pricing_reference.evaluate_openings(
        "7000 מונובלוק בידודית 1500×1200",
        [{"package": "7000 מונובלוק טריפלקס", "width_mm": 1500,
          "height_mm": 1200}], rows=[HEADER, row])
    assert answer["status"] == "blocked"


def test_model_cannot_invent_quantity_greater_than_one():
    answer = pricing_reference.evaluate_openings(
        "7000 מונובלוק בידודית 1500×1200",
        [{"package": "7000 מונובלוק בידודית", "width_mm": 1500,
          "height_mm": 1200, "quantity": 3}], rows=SOURCE)
    assert answer["status"] == "blocked"


def test_hallucinated_dimensions_do_not_pass_owner_text_gate():
    answer = pricing_reference.evaluate_openings(
        "7000 מונובלוק בידודית 1500×1200",
        [{"package": "7000 מונובלוק בידודית", "width_mm": 1500, "height_mm": 1400}], rows=SOURCE)
    assert answer["status"] == "blocked"


@pytest.fixture()
def controlled_owner(monkeypatch):
    app = Flask(__name__)
    with app.app_context():
        monkeypatch.setenv("ASHBEL_LIVE_SPEC_REQUIRED", "true")
        monkeypatch.setenv("ASHBEL_CRM_WRITEBACK_SOURCE", "owner_internal")
        monkeypatch.setattr(owner_chat.runtime, "enabled", lambda: True)
        monkeypatch.setattr(owner_chat, "load_business_context",
                            lambda: {"health": "read_ok", "actions": [],
                                     "decisions": [], "capacity_state": "confirmed",
                                     "as_of_date_il": "2026-12-06"})
        from services.integrations import governing_spec
        monkeypatch.setattr(governing_spec, "load_governing_spec",
                            lambda: {"health": "read_ok", "revision": "live-test-rev",
                                     "text": "אסור להציג מחיר חסר כאפס."})
        monkeypatch.setattr(pricing_reference, "_load_rows", lambda: SOURCE)
        yield


def test_free_language_owner_request_uses_actual_pricing_tool_without_write(controlled_owner, monkeypatch):
    from services.business_events import openai_responses
    provider = Mock(return_value=json.dumps({
        "intent": "pricing", "subject": None, "openings": [
            {"package": "7000 מונובלוק בידודית", "width_mm": 1500,
             "height_mm": 1200, "quantity": 1}],
    }, ensure_ascii=False))
    monkeypatch.setattr(openai_responses, "invoke_owner", provider)
    response, status = owner_chat.respond(
        "קיבלתי מפרט: 7000 מונובלוק בידודית פתח 1500×1200. תמחור?", {})
    assert status == 200
    data = response.get_json()["data"]
    assert data["pricing_status"] == "reference_only"
    assert "3,201" in data["message"]
    assert "התקנה" in data["message"]
    assert "אין עדיין מחיר מכירה" in data["message"]
    assert "אסור להציג מחיר חסר כאפס" in provider.call_args.args[0]


def test_model_pricing_route_with_missing_workbook_refuses_amount(controlled_owner, monkeypatch):
    from services.business_events import openai_responses
    monkeypatch.setattr(openai_responses, "invoke_owner", Mock(return_value=json.dumps({
        "intent": "pricing", "openings": [{"package": "7000 מונובלוק בידודית",
                                         "width_mm": 1500, "height_mm": 1400}],
    })))
    response, status = owner_chat.respond("7000 מונובלוק בידודית פתח 1500×1400, תמחור?", {})
    assert status == 200
    data = response.get_json()["data"]
    assert data["pricing_status"] == "blocked"
    assert "אין" not in str(data.get("source_url", ""))


def test_unsupported_model_answer_cannot_invent_new_spec_price(controlled_owner, monkeypatch):
    monkeypatch.setattr(owner_chat, "_model_answer",
                        lambda *args, **kwargs: {"intent": "answer",
                                                  "answer": "המחיר הוא ₪8,000"})
    response, status = owner_chat.respond(
        "קיבלתי מפרט חדש: חלון 7000 מונובלוק בידודית 1500×1200. כמה המחיר?", {})
    assert status == 200
    data = response.get_json()["data"]
    assert data["pricing_status"] == "blocked"
    assert "8,000" not in data["message"]


def test_pricing_unavailable_fails_closed_no_fake_amount(monkeypatch):
    monkeypatch.setattr(pricing_reference, "_load_rows",
                        Mock(side_effect=RuntimeError("sensitive-provider-details")))
    answer = pricing_reference.evaluate_openings(
        "7000 מונובלוק בידודית 1500×1200",
        [{"package": "7000 מונובלוק בידודית", "width_mm": 1500,
          "height_mm": 1200}], rows=None)
    assert answer["status"] == "blocked" and answer["amount_ils"] is None
    assert "sensitive-provider" not in str(answer)


def test_all_explicit_openings_and_quantities_match_as_single_source_bound_total():
    text = ("7000 מונובלוק בידודית 1500×1200 וגם "
            "4500 קיפ בידודית חלבית 600×800 ×2")
    lines = [
        {"package": "7000 מונובלוק בידודית", "width_mm": 1500, "height_mm": 1200},
        {"package": "4500 קיפ בידודית חלבית", "width_mm": 600, "height_mm": 800, "quantity": 2},
    ]
    result = pricing_reference.evaluate_openings(text, lines, rows=SOURCE)
    assert result["status"] == "reference_only"
    assert result["reference_manufacturing_ils_ex_vat"] == 3201 + 2 * 841
    assert result["opening_evidence_scope"] == "explicit_dimensioned_owner_clauses_only"
    assert len(result["pricing_source_version"]) == 64
    assert result["profit_ils"] is None


@pytest.mark.parametrize("variant", ["omitted", "wrong_quantity", "duplicated", "cross_paired", "unspecified"])
def test_partial_or_cross_paired_model_extraction_cannot_return_total(variant):
    first = {"package": "7000 מונובלוק בידודית", "width_mm": 1500, "height_mm": 1200}
    second = {"package": "4500 קיפ בידודית חלבית", "width_mm": 600, "height_mm": 800, "quantity": 2}
    text = "7000 מונובלוק בידודית 1500×1200 וגם 4500 קיפ בידודית חלבית 600×800 ×2"
    lines = [first, second]
    rows = SOURCE + [source_row(first["package"], 600, 800, 555),
                     source_row(second["package"], 1500, 1200, 666)]
    if variant == "omitted":
        lines = [first]
    elif variant == "wrong_quantity":
        lines = [{**first, "quantity": 2}, {**second, "quantity": 1}]
    elif variant == "duplicated":
        lines = [first, second, first]
    elif variant == "cross_paired":
        lines = [{**first, "width_mm": 600, "height_mm": 800},
                 {**second, "width_mm": 1500, "height_mm": 1200}]
    else:
        text += " וגם דלת נוספת ללא מידות"
    result = pricing_reference.evaluate_openings(text, lines, rows=rows)
    assert result["status"] == "blocked"
    assert result["reason"] == "owner_opening_coverage_unverified"
    assert result["amount_ils"] is None and "reference_manufacturing_ils_ex_vat" not in result



def test_explicit_hebrew_word_quantity_preserves_exact_source_total():
    text = ("תמחור להשוואה: 7000 מונובלוק בידודית 1500×1200 מ״מ כמות 1, "
            "ושני חלונות 4500 קיפ בידודית חלבית 600×800")
    openings = [{"package": "7000 מונובלוק בידודית", "width_mm": 1500, "height_mm": 1200, "quantity": 1},
                {"package": "4500 קיפ בידודית חלבית", "width_mm": 600, "height_mm": 800, "quantity": 2}]
    result = pricing_reference.evaluate_openings(text, openings, rows=SOURCE)
    assert result["status"] == "reference_only"
    assert result["reference_manufacturing_ils_ex_vat"] == 4883
    assert pricing_reference.evaluate_openings(text, [openings[0], {**openings[1], "quantity": 1}], rows=SOURCE)["status"] == "blocked"
