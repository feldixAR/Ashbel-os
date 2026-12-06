"""Read-only, exact-match costing from the existing Asif pricing workbook.

This tool is intentionally not an automated selling-price calculator.
The 2075 workbook is a quotation snapshot, not an approved manufacturer
price list. Missing specifications, supplier commitments and installation
costs must remain explicitly unknown. Never update the workbook here.
"""

import json
import logging
import os
import re
from urllib.parse import quote

log = logging.getLogger(__name__)

WORKBOOK_ID = "1zJZ0GhTyP8rgzbw9HJChI0dlGNZED_xTyvvfZjj5U6o"
WORKBOOK_URL = "https://docs.google.com/spreadsheets/d/" + WORKBOOK_ID + "/edit"
RANGE = "'מחשבון'!A95:P111"
SCOPE = "https://www.googleapis.com/auth/spreadsheets.readonly"
EXPECTED_PACKAGES = {
    "7000 מונובלוק בידודית",
    "4500 קיפ בידודית חלבית",
    "7000 ללא תריס",
    "7000 מונובלוק טריפלקס",
    "7000 מונובלוק קבוע תחתון",
}
MAX_OPENINGS = 20


def _error(reason):
    return {"status": "blocked", "reason": reason, "amount_ils": None,
            "source": WORKBOOK_URL}


def _num(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        numeric = float(str(value).replace(",", "").replace("₪", "").strip())
        if not 0 < numeric < 10_000_000 or not numeric.is_integer():
            return None
        return int(numeric)
    except (TypeError, ValueError, OverflowError):
        return None


def _load_rows():
    """Fetch calculator data from the ONE existing workbook using its CRM account."""
    raw = os.getenv("ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON", "")
    if not raw:
        raise ValueError("pricing_credentials_missing")
    info = json.loads(raw)
    if (info.get("type") != "service_account"
            or info.get("token_uri") != "https://oauth2.googleapis.com/token"):
        raise ValueError("pricing_credentials_invalid")
    from google.oauth2.service_account import Credentials
    from google.auth.transport.requests import AuthorizedSession
    credentials = Credentials.from_service_account_info(info, scopes=[SCOPE])
    url = ("https://sheets.googleapis.com/v4/spreadsheets/"
           + WORKBOOK_ID + "/values/" + quote(RANGE, safe=""))
    with AuthorizedSession(credentials) as session:
        response = session.get(url, params={"valueRenderOption": "FORMATTED_VALUE"},
                               timeout=(5, 15), allow_redirects=False)
        response.raise_for_status()
        if len(response.content) > 100_000:
            raise ValueError("pricing_response_oversized")
        return response.json().get("values", [])


_SCENARIO_FIELDS = {
    "installation_ils_ex_vat": "התקנה",
    "transport_ils_ex_vat": "הובלה",
    "ancillary_ils_ex_vat": "יתר עלויות",
    "contingency_ils_ex_vat": "רזרבה",
    "sale_ils_ex_vat": "מחיר מכירה",
}


def _scenario_number(value, *, allow_zero=False):
    if isinstance(value, bool):
        return None
    try:
        x = float(str(value).replace(",", "").replace("₪", "").strip())
    except (ValueError, TypeError, OverflowError):
        return None
    if not x.is_integer() or x > 10_000_000 or x < (0 if allow_zero else 1):
        return None
    return int(x)


def _stated_in_message(message, label, value):
    """Reject a model-supplied amount not explicitly linked to its role in source."""
    value = str(value)
    amount = re.escape(value)
    # 1000 and 1,000 are the same printed amount. Do not treat a dimension
    # as proof of a cash-flow cost without its field label.
    if len(value) > 3:
        amount = r"(?:%s|%s)" % (re.escape(value), re.escape(f"{int(value):,}"))
    return bool(re.search(re.escape(label) + r"[^\n\d]{0,35}₪?\s*" + amount
                          + r"(?!\d)", message))


def evaluate_owner_scenario(message, reference_manufacturing, scenario):
    """Optional owner-stated illustrative project economics, never a supplier quote.

    A complete scenario requires every cost, a selling price, and an explicit
    declaration that the numbers are before VAT. Missing data stays unknown.
    No default discount, no inferred installation and no margin based on partial
    source rows. A provisional procurement discount is separately labeled.
    """
    blocked = {"status": "blocked", "reason": "incomplete_or_unproven_scenario",
               "full_cost_ils_ex_vat": None, "contribution_ils_ex_vat": None}
    if (not isinstance(scenario, dict)
            or "לפני מע" not in message
            or not isinstance(reference_manufacturing, int)):
        return blocked
    costs = {}
    for key, label in _SCENARIO_FIELDS.items():
        amount = _scenario_number(scenario.get(key), allow_zero=(key != "sale_ils_ex_vat"))
        if amount is None or not _stated_in_message(message, label, amount):
            return blocked
        costs[key] = amount
    discount = _scenario_number(scenario.get("procurement_discount_pct", 0),
                                allow_zero=True)
    if discount is None or discount > 20:
        return blocked
    if discount and not (
        re.search(r"הנחת רכש[^\n\d]{0,25}" + str(discount) + r"\s*%", message)
        or re.search(str(discount) + r"\s*%[^\n]{0,25}הנחת רכש", message)
    ):
        return blocked
    manufacturing_after_discount = round(reference_manufacturing * (100 - discount) / 100)
    full_cost = manufacturing_after_discount + sum(
        costs[key] for key in _SCENARIO_FIELDS if key != "sale_ils_ex_vat"
    )
    sale = costs["sale_ils_ex_vat"]
    contribution = sale - full_cost
    return {
        "status": "illustrative_only",
        "manufacturing_reference_ils_ex_vat": reference_manufacturing,
        "procurement_discount_pct": discount,
        "manufacturing_after_hypothetical_discount_ils_ex_vat": manufacturing_after_discount,
        "installation_ils_ex_vat": costs["installation_ils_ex_vat"],
        "transport_ils_ex_vat": costs["transport_ils_ex_vat"],
        "ancillary_ils_ex_vat": costs["ancillary_ils_ex_vat"],
        "contingency_ils_ex_vat": costs["contingency_ils_ex_vat"],
        "full_cost_ils_ex_vat": full_cost,
        "sale_scenario_ils_ex_vat": sale,
        "contribution_ils_ex_vat": contribution,
        "contribution_margin_pct": round(100 * contribution / sale, 2),
        "supplier_price_verified": False,
        "cashflow_verified": False,
        "binding_quote": False,
    }


def evaluate_openings(message, openings, *, rows=None, scenario=None):
    """Exact supported source-row lookup, without arbitrary cost extrapolation.

    Validate every dimension against the original owner message rather than
    trusting model-extracted numbers. All-or-nothing: a missing row blocks
    any aggregate to prevent treating unknown openings as zero cost.
    """
    if not isinstance(message, str) or not isinstance(openings, list) or not 1 <= len(openings) <= MAX_OPENINGS:
        return _error("missing_or_ambiguous_specification")
    if len(message) > 1800:
        return _error("specification_too_long")
    if rows is None:
        try:
            rows = _load_rows()
        except Exception as exc:
            log.warning("Pricing workbook unavailable: %s", type(exc).__name__)
            return _error("pricing_workbook_unavailable")
    if not rows or rows[0][:5] != ["פתח", "חבילה", "רוחב", "גובה", "כמות"]:
        return _error("pricing_source_unrecognized")

    matched = []
    missing = []
    for index, raw in enumerate(openings, 1):
        if not isinstance(raw, dict):
            return _error("specification_line_invalid")
        package = str(raw.get("package") or "").strip()
        width, height, quantity = (_num(raw.get("width_mm")),
                                   _num(raw.get("height_mm")),
                                   _num(raw.get("quantity", 1)))
        if (package not in EXPECTED_PACKAGES or width is None or height is None
                or quantity is None or not 200 <= width <= 9000
                or not 200 <= height <= 9000 or not 1 <= quantity <= 30):
            missing.append({"line": index, "reason": "package_or_dimensions_unverified"})
            continue
        # The model must not infer a more expensive/cheaper product variant.
        # Require its material features in the owner's actual message.
        required_features = {
            "7000 מונובלוק בידודית": ("מונובלוק", "בידודית"),
            "4500 קיפ בידודית חלבית": ("קיפ", "בידודית", "חלבי"),
            "7000 ללא תריס": ("ללא תריס",),
            "7000 מונובלוק טריפלקס": ("מונובלוק", "טריפלקס"),
            "7000 מונובלוק קבוע תחתון": ("מונובלוק", "קבוע תחתון"),
        }
        if not all(feature in message for feature in required_features[package]):
            missing.append({"line": index, "reason": "package_features_not_in_owner_message"})
            continue
        if quantity > 1 and not re.search(
                r"(?:×|x|\*)\s*" + str(quantity) + r"(?=\D|$)|"
                + str(quantity) + r"\s*(?:יחידות|חלונות|פתחים)",
                message):
            missing.append({"line": index, "reason": "quantity_not_in_owner_message"})
            continue
        # Both dimensions must have been given as one pair by the owner.
        dimensions = re.compile(r"(?<!\d)" + str(width) + r"\s*(?:×|x|X|\*|על|ב|/|-)\s*"
                                + str(height) + r"(?!\d)")
        if not dimensions.search(message) or not str(package.split()[0]) in message:
            missing.append({"line": index, "reason": "dimensions_not_in_owner_message"})
            continue
        prices = {}
        for row in rows[1:]:
            if len(row) < 16:
                continue
            if (str(row[1]).strip() == package and _num(row[2]) == width
                    and _num(row[3]) == height and str(row[10]).strip().startswith("מחיר מקור 2075")
                    and "OZ2075" in str(row[15])):
                price = _num(row[9])
                if price is not None:
                    prices[price] = row
        if len(prices) != 1:
            missing.append({"line": index, "reason": "no_unique_exact_source_match"})
            continue
        unit_price = next(iter(prices))
        matched.append({
            "line": index, "package": package, "width_mm": width,
            "height_mm": height, "quantity": quantity,
            "reference_unit_ils_ex_vat": unit_price,
            "reference_subtotal_ils_ex_vat": unit_price * quantity,
            "source": "OZ2075 — צילום הצעת אור זיו; תכולה ספציפית בלבד",
        })

    if missing:
        return {"status": "blocked", "reason": "incomplete_or_noncomparable_costing",
                "matched": matched, "missing": missing, "amount_ils": None,
                "source": WORKBOOK_URL}

    reference_total = sum(item["reference_subtotal_ils_ex_vat"] for item in matched)
    return {
        "status": "reference_only",
        "openings": matched,
        "reference_manufacturing_ils_ex_vat": reference_total,
        "scenario": evaluate_owner_scenario(message, reference_total, scenario) if scenario is not None else None,
        "total_cost_ils": None, "selling_price_ils": None, "profit_ils": None,
        "missing": ["התקנה מאומתת", "הובלה ומדידות", "יתר עלויות ורזרבה",
                    "ספק/מנוע/מינימום מאומתים", "תנאי תשלום"],
        "source": WORKBOOK_URL,
        "note": "התאמה מדויקת לצילום מקור OZ2075 בלבד, לא מחיר ספק חדש או הצעת מחיר מחייבת.",
    }
