"""No-provider-spend tests: explicit project cash cost can never be a binding quote."""
import pytest

from services.integrations.pricing_reference import (
    evaluate_openings, evaluate_owner_scenario
)

ROW = ["1", "7000 מונובלוק בידודית", "1500", "1200", "1",
       "", "", "", "", "3201", "מחיר מקור 2075 לפי תכולתו",
       "", "", "", "", "OZ2075; יצרן/מנוע/מינימום דורשים אימות"]
HEADER = ["פתח", "חבילה", "רוחב", "גובה", "כמות", "התקנה ליח׳",
          "יתר עלויות ליח׳", "רזרבה ליח׳", "שטח מ״ר", "ייצור ליח׳",
          "מצב מקור", "ייצור אחרי הנחה", "עלות שורה", "מכירה שורה",
          "תרומה", "מקור"]
OPENING = [{"package": "7000 מונובלוק בידודית", "width_mm": 1500,
            "height_mm": 1200, "quantity": 1}]
MESSAGE = ("7000 מונובלוק בידודית 1500×1200. עלויות לפני מע״מ: "
           "התקנה 900, הובלה 200, יתר עלויות 100, רזרבה 300, "
           "מחיר מכירה 6000, הנחת רכש 15% (תרחיש בלבד)")
SCENARIO = {
    "installation_ils_ex_vat": 900, "transport_ils_ex_vat": 200,
    "ancillary_ils_ex_vat": 100, "contingency_ils_ex_vat": 300,
    "sale_ils_ex_vat": 6000, "procurement_discount_pct": 15,
}


def test_complete_owner_cost_scenario_uses_exact_reference_and_no_binding_claim():
    result = evaluate_openings(MESSAGE, OPENING, rows=[HEADER, ROW], scenario=SCENARIO)
    assert result["status"] == "reference_only"
    scenario = result["scenario"]
    assert scenario["status"] == "illustrative_only"
    assert scenario["manufacturing_reference_ils_ex_vat"] == 3201
    assert scenario["manufacturing_after_hypothetical_discount_ils_ex_vat"] == 2721
    assert scenario["full_cost_ils_ex_vat"] == 4221
    assert scenario["contribution_ils_ex_vat"] == 1779
    assert scenario["contribution_margin_pct"] == 29.65
    assert scenario["supplier_price_verified"] is False
    assert scenario["cashflow_verified"] is False
    assert scenario["binding_quote"] is False
    assert result["profit_ils"] is None
    assert result["selling_price_ils"] is None


def test_missing_cost_never_defaults_to_zero_or_a_profitable_business_quote():
    incomplete = SCENARIO.copy()
    del incomplete["transport_ils_ex_vat"]
    result = evaluate_openings(MESSAGE, OPENING, rows=[HEADER, ROW], scenario=incomplete)
    assert result["status"] == "reference_only"
    assert result["scenario"]["status"] == "blocked"
    assert result["scenario"]["full_cost_ils_ex_vat"] is None
    assert result["scenario"]["contribution_ils_ex_vat"] is None


def test_llm_cannot_invent_price_or_discount_from_owner_text():
    hallucinated = {**SCENARIO, "installation_ils_ex_vat": 100}
    r = evaluate_owner_scenario(MESSAGE, 3201, hallucinated)
    assert r["status"] == "blocked"

    without_discount_proof = MESSAGE.replace("הנחת רכש 15%", "אחוז הנחה לא ידוע")
    assert evaluate_owner_scenario(without_discount_proof, 3201, SCENARIO)["status"] == "blocked"

    no_vat = MESSAGE.replace("לפני מע״מ", "")
    assert evaluate_owner_scenario(no_vat, 3201, SCENARIO)["status"] == "blocked"


def test_pricing_refuses_to_hide_unmatched_opening_in_aggregate():
    msg = MESSAGE + " ועוד חלון 7000 מונובלוק בידודית 1700×1200"
    lines = OPENING + [{"package": "7000 מונובלוק בידודית",
                        "width_mm": 1700, "height_mm": 1200}]
    result = evaluate_openings(msg, lines, rows=[HEADER, ROW], scenario=SCENARIO)
    assert result["status"] == "blocked"
    assert result["amount_ils"] is None
    assert "scenario" not in result


@pytest.mark.parametrize("old,new", [
    ("יתר עלויות 100", "יתר עלויות 100,000"),
    ("התקנה 900", "התקנה 900.50"),
    ("התקנה 900", "התקנה אינה 900"),
    ("התקנה 900", "לא התקנה 900"),
    ("התקנה 900", "התקנה 900–1200"),
    ("התקנה 900", "התקנה 900 אלף"),
    ("התקנה 900", "התקנה 900, התקנה 1200"),
    ("התקנה 900", "התקנה 900 לחודש"),
    ("הנחת רכש 15%", "הנחת רכש אינה 15%"),
    ("הנחת רכש 15%", "הנחת רכש 115%"),
    ("הנחת רכש 15%", "הנחת רכש 15.5%"),
    ("עלויות לפני מע״מ:", "עלויות לא לפני מע״מ:"),
    ("עלויות לפני מע״מ:", "עלויות כולל מע״מ. לא לפני מע״מ:"),
])
def test_ambiguous_or_contradictory_money_never_yields_contribution(old, new):
    result = evaluate_owner_scenario(MESSAGE.replace(old, new), 3201, SCENARIO)
    assert result["status"] == "blocked"
    assert result["contribution_ils_ex_vat"] is None


def test_exact_grouped_amounts_and_explicit_discount():
    message = MESSAGE.replace("התקנה 900", "התקנה: ₪1,200").replace("מחיר מכירה 6000", "מחיר מכירה 6,000 ₪")
    result = evaluate_owner_scenario(message, 3201, {**SCENARIO, "installation_ils_ex_vat": 1200})
    assert result["status"] == "illustrative_only"
    assert result["full_cost_ils_ex_vat"] == 4521
    assert result["contribution_ils_ex_vat"] == 1479
    assert evaluate_owner_scenario(message, 3201, {**SCENARIO, "installation_ils_ex_vat": 1200, "procurement_discount_pct": 0})["status"] == "blocked"


def test_conflicting_statement_before_scenario_blocks():
    assert evaluate_owner_scenario("התקנה אינה 900. " + MESSAGE, 3201, SCENARIO)["status"] == "blocked"
