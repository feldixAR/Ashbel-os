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


def evaluate_openings(message, openings, *, rows=None):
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
                r"(?:×|x|\\*)\\s*" + str(quantity) + r"(?=\\D|$)|"
                + str(quantity) + r"\\s*(?:יחידות|חלונות|פתחים)",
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

    return {
        "status": "reference_only",
        "openings": matched,
        "reference_manufacturing_ils_ex_vat": sum(
            item["reference_subtotal_ils_ex_vat"] for item in matched),
        "total_cost_ils": None, "selling_price_ils": None, "profit_ils": None,
        "missing": ["התקנה מאומתת", "הובלה ומדידות", "יתר עלויות ורזרבה",
                    "ספק/מנוע/מינימום מאומתים", "תנאי תשלום"],
        "source": WORKBOOK_URL,
        "note": "התאמה מדויקת לצילום מקור OZ2075 בלבד, לא מחיר ספק חדש או הצעת מחיר מחייבת.",
    }
