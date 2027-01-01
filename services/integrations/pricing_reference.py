"""Read-only, exact-match costing from the existing Asif pricing workbook.

This tool is intentionally not an automated selling-price calculator.
The 2075 workbook is a quotation snapshot, not an approved manufacturer
price list. Missing specifications, supplier commitments and installation
costs must remain explicitly unknown. Never update the workbook here.
"""

import json
import hashlib
from collections import Counter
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


_EXPLICIT_AMOUNT = r"(?:0|[1-9][0-9]*|[1-9][0-9]{0,2}(?:,[0-9]{3})+)"
_VAT_SECTION = re.compile(
    r"(?:^|[.\n;])\s*(?:עלויות\s+|סכומים\s+|תרחיש(?: עלויות)?\s+)?"
    r"לפני\s+מע[\"״']?מ\s*:\s*"
)


def _owner_scenario_amounts(message):
    """Read complete, unambiguous owner-stated amounts, never numeric prefixes.

    This is an evidence gate, not the language model's intent parser. If an
    informal statement is ambiguous, reject the financial calculation instead
    of interpreting a negation, range, decimal, monthly amount or VAT basis.
    """
    if not isinstance(message, str):
        return None
    sections = list(_VAT_SECTION.finditer(message))
    if len(sections) != 1:
        return None
    section = sections[0]
    prefix, body = message[:section.start()], message[section.end():].strip()
    labels = {**_SCENARIO_FIELDS, "procurement_discount_pct": "הנחת רכש"}
    # A second statement about the same field outside the explicit section
    # could contradict the declared amount. Require an unambiguous restatement.
    if any(re.search(r"(?<!\w)" + re.escape(label) + r"(?!\w)", prefix)
           for label in labels.values()):
        return None
    body = re.sub(r"\s*\(תרחיש בלבד\)\s*\.?\s*$", "", body).strip()
    if body.endswith("."):
        body = body[:-1].rstrip()
    # Commas inside a grouped number belong to the number, not a clause.
    clauses = re.split(r",(?=[^0-9])|[;\n]", body)
    amounts = {}
    for clause in clauses:
        clause = clause.strip()
        match = None
        for key, label in labels.items():
            suffix = r"\s*%" if key == "procurement_discount_pct" else r"\s*₪?"
            money_prefix = "" if key == "procurement_discount_pct" else r"₪?\s*"
            candidate = re.fullmatch(re.escape(label) + r"(?:\s+|\s*[:=]\s*)"
                                     + money_prefix + "(" + _EXPLICIT_AMOUNT + ")" + suffix, clause)
            if candidate:
                match = (key, int(candidate.group(1).replace(",", "")))
                break
        if match is None or match[0] in amounts:
            return None
        amounts[match[0]] = match[1]
    return amounts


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
            or type(reference_manufacturing) is not int
            or reference_manufacturing <= 0):
        return blocked
    stated = _owner_scenario_amounts(message)
    if stated is None:
        return blocked
    costs = {}
    for key in _SCENARIO_FIELDS:
        amount = _scenario_number(scenario.get(key), allow_zero=(key != "sale_ils_ex_vat"))
        if amount is None or stated.get(key) != amount:
            return blocked
        costs[key] = amount
    discount = _scenario_number(scenario.get("procurement_discount_pct", 0),
                                allow_zero=True)
    if discount is None or discount > 20 or stated.get("procurement_discount_pct", 0) != discount:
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


# Evidence validation, not an intent router: an extracted opening must
# correspond to one explicit, unambiguous owner clause. Never reuse a
# quantity or package from another opening or silently omit a measured item.
_DIMENSION_PAIR = re.compile(
    r"(?<![\d.,+\-])(\d{2,5})\s*(?:×|x|X|\*|על|ב|/|-)\s*"
    r"(\d{2,5})(?!\d|[.,]\d)"
)
_PACKAGE = re.compile(r"(?<!\w)(?:" + "|".join(
    re.escape(p) for p in sorted(EXPECTED_PACKAGES, key=len, reverse=True)
) + r")(?!\w)")
_QUANTITY = re.compile(r"(?<!\d)(\d+)\s*(?:יחידות|חלונות|פתחים)(?!\w)|"
                       r"כמות\s*[:=]?\s*(\d+)(?!\d)")
_WORD_COUNTS = {"שני": 2, "שתי": 2, "שלושה": 3, "שלוש": 3, "ארבעה": 4, "ארבע": 4}
_WORD_QUANTITY = re.compile(r"(?<!\w)ו?(" + "|".join(_WORD_COUNTS) + r")\s+(?:חלונות|פתחים|יחידות)(?!\w)")
_QTY_SUFFIX = re.compile(r"^\s*(?:×|x|X|\*)\s*(\d+)(?!\d|[.,]\d)")
_CLAUSE_SPLIT = re.compile(r"[;\n]+|\.(?!\d)|\s+(?:וגם|ועוד)\s+|,\s*(?=(?:(?:סדרה|חלון|פתח|דלת)\s+|ו?(?:שני|שתי|שלושה|שלוש|ארבעה|ארבע)\s+(?:חלונות|פתחים|יחידות)\s+)?(?:7000|4500)\s)")


def _owner_opening_evidence(message):
    records = []
    # The owner's explicit VAT scenario may follow the specification; its
    # amounts are not openings. Still check all dimensioned clauses so an
    # extra opening appended after the economics cannot disappear.
    for clause in _CLAUSE_SPLIT.split(message):
        pairs = list(_DIMENSION_PAIR.finditer(clause))
        normalized = " ".join(clause.split())
        if not pairs:
            if _PACKAGE.search(normalized) or re.match(
                    r'^\s*(?:עוד\s+)?(?:חלון|דלת|ויטרינה|פתח|ממ[״"]ד)(?!\w)', clause):
                return None
            continue
        packages = list(_PACKAGE.finditer(normalized))
        if len(pairs) != 1 or len(packages) != 1:
            return None
        if re.search(r"(?<!\w)(?:לא|או|במקום|אינה|אינו|בערך)(?!\w)", clause):
            return None
        pair = pairs[0]
        package = packages[0].group()
        width, height = map(int, pair.groups())
        suffix = clause[pair.end():]
        # A range, a decimal or a partial dimension must never become a
        # smaller exact number. The explicitly matched pair is whole.
        if re.match(r"\s*(?:[-–—/]\s*\d|[.,]\d)", suffix):
            return None
        if re.search(r"\d[.,]\d+\s*(?:×|x|X|\*)", clause):
            return None
        if re.search(r"(?:[-+]|\d[.,])\d+\s*(?:יחידות|חלונות|פתחים)(?!\w)|"
                     r"כמות\s*[:=]?\s*(?:[-+]|\d+[.,]\d)", clause):
            return None
        explicit = [int(m.group(1) or m.group(2)) for m in _QUANTITY.finditer(clause)]
        explicit.extend(_WORD_COUNTS[m.group(1)] for m in _WORD_QUANTITY.finditer(clause))
        multiplied = _QTY_SUFFIX.match(suffix)
        if multiplied:
            explicit.append(int(multiplied.group(1)))
        elif re.match(r"\s*(?:×|x|X|\*)", suffix):
            return None
        if len(explicit) > 1 or any(not 1 <= q <= 30 for q in explicit):
            return None
        if re.search(r"(?<!\w)(?:כמה|מספר|כמות לא ידועה)\s+(?:חלונות|פתחים|יחידות)", clause):
            return None
        records.append((package, width, height, explicit[0] if explicit else 1))
    return Counter(records) if records else None


def _extracted_opening_evidence(openings):
    records = []
    for raw in openings:
        if not isinstance(raw, dict):
            return None
        records.append((str(raw.get("package") or "").strip(),
                        _num(raw.get("width_mm")), _num(raw.get("height_mm")),
                        _num(raw.get("quantity", 1))))
    return Counter(records)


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
    owner_evidence = _owner_opening_evidence(message)
    if owner_evidence is None or owner_evidence != _extracted_opening_evidence(openings):
        return _error("owner_opening_coverage_unverified")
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
    source_version = hashlib.sha256(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    return {
        "status": "reference_only",
        "openings": matched,
        "reference_manufacturing_ils_ex_vat": reference_total,
        "pricing_source_version": source_version,
        "opening_evidence_scope": "explicit_dimensioned_owner_clauses_only",
        "scenario": evaluate_owner_scenario(message, reference_total, scenario) if scenario is not None else None,
        "total_cost_ils": None, "selling_price_ils": None, "profit_ils": None,
        "missing": ["התקנה מאומתת", "הובלה ומדידות", "יתר עלויות ורזרבה",
                    "ספק/מנוע/מינימום מאומתים", "תנאי תשלום"],
        "source": WORKBOOK_URL,
        "note": "התאמה מדויקת לצילום מקור OZ2075 בלבד, לא מחיר ספק חדש או הצעת מחיר מחייבת.",
    }


# Existing workbook tables, read together. These are source records, not a
# second catalog or an approval record.
_AUDIT_SHEETS = {
    "plans": ("פתחים בתכנון", ["פרויקט", "פרט", "רוחב תכנון מ״מ", "גובה תכנון מ״מ", "כמות", "סדרה בתכנון", "פתיחה", "זיגוג", "תריס", "ארגז מ״מ", "שורת הצעה מקושרת", "עמוד PDF", "הערה", "מקור"]),
    "quotes": ("מחירי מקור", ["מזהה", "הצעה", "פרויקט", "תאריך מקור", "פרט", "רוחב מ״מ", "גובה מ״מ", "ארגז מ״מ", "כמות", "סדרה", "פתיחה", "זיגוג", "תריס", "מחיר יח׳ לפני מע״מ", "סכום מקור", "כלול בסיכום 1/0", "סוג מחיר", "עמוד PDF", "הערה", "מקור"]),
    "gaps": ("פערי מפרט", ["פרויקט", "פרט", "שורת מקור", "הפער", "פעולה", "מקור תכנון", "מקור הצעה"]),
    "controls": ("בקרת הצעות", ["הצעה", "פרויקט", "שורות כלולות", "יחידות כלולות", "סכום מקור", "סכום מחושב", "הפרש", "מע״מ מודפס", "סה״כ מודפס", "עיגול מס במקור", "מקור"]),
}
_AUDIT_MAX_ROWS = 1000


def _load_audit_tables():
    raw = json.loads(os.environ["ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON"])
    if raw.get("type") != "service_account" or raw.get("token_uri") != "https://oauth2.googleapis.com/token":
        raise ValueError("pricing_credentials_invalid")
    from google.oauth2.service_account import Credentials
    from google.auth.transport.requests import AuthorizedSession
    credentials = Credentials.from_service_account_info(raw, scopes=[SCOPE])
    url = "https://sheets.googleapis.com/v4/spreadsheets/" + WORKBOOK_ID + "/values:batchGet"
    ranges = ["'" + sheet + "'!A1:T" + str(_AUDIT_MAX_ROWS)
              for sheet, _ in _AUDIT_SHEETS.values()]
    with AuthorizedSession(credentials) as session:
        resp = session.get(url, params={"ranges": ranges, "valueRenderOption": "FORMATTED_VALUE"},
                           timeout=(5, 20), allow_redirects=False)
        resp.raise_for_status()
        if len(resp.content) > 1_000_000:
            raise ValueError("pricing_response_oversized")
        values = resp.json()["valueRanges"]
    if len(values) != len(ranges):
        raise ValueError("pricing_snapshot_incomplete")
    tables = {}
    for (key, (sheet, _)), returned in zip(_AUDIT_SHEETS.items(), values):
        if returned.get("range", "").split("!")[0].strip("'") != sheet:
            raise ValueError("pricing_snapshot_wrong_range")
        tables[key] = returned["values"]
    return tables


def _normal_project(value):
    return " ".join(re.sub(r"[—–]", " ", str(value or "")).split())


def _audit_rows(tables, key):
    _, header = _AUDIT_SHEETS[key]
    rows = tables[key]
    if len(rows) >= _AUDIT_MAX_ROWS or len(rows) < 4 or rows[3][:len(header)] != header:
        raise ValueError("pricing_source_unrecognized_or_truncated")
    # The source tabs contain other historical tables below the primary table.
    # Never interpret those analysis sections as quote/plan rows.
    result = []
    for n, row in enumerate(rows[4:], 5):
        if not row or not str(row[0] or "").strip():
            # Reject an interrupted primary table instead of silently dropping
            # a later source row. The quote/control tabs have documented
            # analysis tables after a blank separator.
            tail = rows[n:]
            if key in {"plans", "gaps"} and any(r and any(r) for r in tail):
                raise ValueError("pricing_table_interrupted")
            if key == "quotes" and any(r and re.fullmatch(r"[A-Z]+\d+-\d+", str(r[0] or ""))
                                       for r in tail):
                raise ValueError("pricing_table_interrupted")
            if key == "controls" and any(r and re.fullmatch(r"[A-Z]+\d+", str(r[0] or ""))
                                         for r in tail):
                raise ValueError("pricing_table_interrupted")
            break
        result.append((n, [str(v if v is not None else "").strip() for v in row]
                       + [""] * max(0, len(header) - len(row))))
    return result


def _agorot(value):
    from decimal import Decimal, InvalidOperation
    try:
        d = Decimal(str(value).replace(",", "").strip()) * 100
        if not d.is_finite() or d < 0 or d > 10_000_000_000 or d != d.to_integral_value():
            return None
        return int(d)
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        return None


def _quote_control(quote_id, quotes, controls):
    selected = [(n, row) for n, row in quotes if row[1] == quote_id]
    matched = [(n, row) for n, row in controls if row[0] == quote_id]
    total = units = count = 0
    seen = set()
    for n, row in selected:
        if row[0] in seen or row[15] not in {"0", "1"} or not row[19] or not row[16]:
            return {"quote": quote_id, "arithmetic": "blocked"}
        seen.add(row[0])
        if row[15] == "0":
            continue
        price, subtotal, qty = _agorot(row[13]), _agorot(row[14]), _num(row[8])
        if price is None or price <= 0 or qty is None or subtotal != price * qty:
            return {"quote": quote_id, "arithmetic": "blocked"}
        total += subtotal
        units += qty
        count += 1
    if len(matched) != 1 or not count:
        return {"quote": quote_id, "arithmetic": "blocked"}
    n, control = matched[0]
    if (_num(control[2]) != count or _num(control[3]) != units
            or _agorot(control[4]) != total or _agorot(control[5]) != total
            or _agorot(control[6]) != 0):
        return {"quote": quote_id, "arithmetic": "blocked"}
    return {"quote": quote_id, "arithmetic": "source_total_reconciled",
            "source_total_agorot_ex_vat": total, "units": units, "lines": count,
            "price_types": sorted({row[16] for _, row in selected if row[15] == "1"}),
            "control_ref": f"בקרת הצעות!A{n}:K{n}",
            "not_current_cost": True}


# Quote-to-quote comparison is deliberately narrower than certification.
# The existing workbook does not have a validated manufacturing/installation
# scope for each component, so even equal recorded fields cannot authorize a
# supplier choice, a net cost or an inferred margin.
_COMPARISON_FIELDS = {
    5: "רוחב", 6: "גובה", 7: "ארגז", 8: "כמות", 9: "סדרה",
    10: "פתיחה ורשת", 11: "זיגוג", 12: "תריס ומנוע",
}


def _comparison_price_basis(rows):
    types = {r[16] for _, r in rows}
    if types == {"אור זיו — ייצור בלבד לפי הבעלים"}:
        return "manufacturing_owner_reported"
    if types == {"הצעת מתחרה ללקוח"}:
        return "competitor_customer_reference"
    return "bundle_or_scope_unverified"


def _quote_opening_index(rows):
    by_part, seen_parts = {}, set()
    for n, r in rows:
        parts = [re.sub(r"^א(?=\d)", "", part.strip()) for part in r[4].split(",") if part.strip()]
        if (not parts or len(set(parts)) != len(parts) or seen_parts.intersection(parts)
                or (len(parts) > 1 and _num(r[8]) != len(parts))):
            return None
        seen_parts.update(parts)
        by_part[tuple(sorted(parts))] = (n, r)
    return by_part


def _compare_quote_candidates(quotes, controls):
    from itertools import combinations
    by_id = {q["quote"]: q for q in controls}
    groups = {}
    for n, r in quotes:
        if r[15] == "1":
            groups.setdefault(r[1], []).append((n, r))
    # An unexpectedly large ambiguous portfolio is not a comparison.
    if len(groups) > 10:
        return [], "too_many_quote_candidates"
    comparisons = []
    for left, right in combinations(sorted(groups), 2):
        a, b = groups[left], groups[right]
        item = {"quotes": [left, right],
                "price_bases": [_comparison_price_basis(a), _comparison_price_basis(b)],
                "status": "blocked", "exact_recorded_matches": 0, "matched_parts": 0,
                "differences": [], "unmatched_parts": [],
                "comparable_full_cost_ils": None, "price_difference_ils": None,
                "profit_ils": None, "binding_quote": False,
                "missing_commercial_scope": ["מדידה", "התקנה", "הובלה ופריקה",
                    "פרזול, גימור ומפרט יצרן", "אחריות וזמינות", "תנאי תשלום", "רזרבה ויתר עלויות"]}
        comparisons.append(item)
        if any(by_id[q]["arithmetic"] != "source_total_reconciled" for q in (left, right)):
            item["reason"] = "source_totals_unverified"
            continue
        ai, bi = _quote_opening_index(a), _quote_opening_index(b)
        if ai is None or bi is None:
            item["reason"] = "ambiguous_part_identity"
            continue
        common = set(ai) & set(bi)
        item["matched_parts"] = len(common)
        item["unmatched_parts"] = [", ".join(p) for p in sorted(set(ai) ^ set(bi))]
        for part in sorted(common):
            an, ar = ai[part]
            bn, br = bi[part]
            issues = []
            for i, label in _COMPARISON_FIELDS.items():
                if not ar[i] or not br[i]:
                    issues.append(label + " חסר")
                elif ar[i] != br[i]:
                    issues.append(label + " שונה")
            if issues:
                item["differences"].append({"part": ", ".join(part), "issues": issues,
                    "refs": [f"מחירי מקור!A{an}:T{an}", f"מחירי מקור!A{bn}:T{bn}"]})
            else:
                item["exact_recorded_matches"] += 1
        item["reason"] = ("specifications_differ_or_incomplete"
                          if item["differences"] or item["unmatched_parts"]
                          else "commercial_and_technical_scope_unverified")
    return comparisons, "compared_recorded_fields_only" if comparisons else "no_second_candidate"


def audit_project_question(question, *, tables=None):
    """Resolve an explicit, unique live planning-project identity, then audit it.

    Only exact normalized names in the owner's question qualify; do not
    substring-match other projects or infer a project from a model guess.
    """
    try:
        tables = _load_audit_tables() if tables is None else tables
        def words(value):
            return " ".join(re.findall(r"\w+", str(value or "").casefold()))
        query = words(question)
        names = {r[0] for _, r in _audit_rows(tables, "plans") if r[0]}
        matches = [name for name in names if words(name)
                   and re.search(r"(?:^| )(?:[ובכלמ]{1,2})?" + re.escape(words(name)) + r"(?= |$)", query)]
        if len(matches) != 1:
            return _error("project_question_not_unique")
        return audit_project_spec(matches[0], tables=tables)
    except (KeyError, TypeError, ValueError):
        return _error("project_source_unverified")
    except Exception:
        return _error("project_source_unavailable")


def audit_project_spec(project, *, tables=None):
    """Diagnose the existing project, without certifying source PDF or supplier cost.

    Exact project identity from the planning tab; quote-level candidates are
    not automatically matched to openings. Compare linked rows only, retain
    all unknowns, and always block binding price until independent acceptance.
    """
    import hashlib
    try:
        if tables is None:
            tables = _load_audit_tables()
        data = {key: _audit_rows(tables, key) for key in _AUDIT_SHEETS}
        key = _normal_project(project)
        plans = [(n, r) for n, r in data["plans"] if _normal_project(r[0]) == key]
        if not key or not plans:
            return _error("project_not_in_live_planning")
        if (len({r[0] for _, r in plans}) != 1 or len(plans) > 100
                or len({r[1] for _, r in plans}) != len(plans)):
            return _error("project_scope_ambiguous")
        gap_rows = [(n, r) for n, r in data["gaps"] if _normal_project(r[0]) == key]
        quotes = [(n, r) for n, r in data["quotes"]
                  if _normal_project(r[2]) == key
                  or _normal_project(r[2].split("—")[0]) == key]
        # Same project name is only a candidate source. Link is authoritative
        # only for a unique row within that project's candidates.
        links = {}
        for n, r in quotes:
            links.setdefault(r[0], []).append((n, r))
        used = set()
        results = []
        labels = {2: "רוחב", 3: "גובה", 4: "כמות", 5: "סדרה", 6: "פתיחה",
                  7: "זיגוג", 8: "תריס", 9: "ארגז"}
        mapping = {2: 5, 3: 6, 4: 8, 5: 9, 6: 10, 7: 11, 8: 12, 9: 7}
        for n, row in plans:
            excluded = any(re.fullmatch(r'ממ?[״"\']?ד', row[i]) for i in (5, 6))
            reasons = []
            if not row[1] or not row[13] or not all(_num(row[i]) for i in (2, 3, 4)):
                reasons.append("נתוני מקור או מידות/כמות חסרים")
            # Comma-separated source identifiers are not interchangeable
            # with quantity. Keep any discrepancy even for excluded openings.
            distinct = [part.strip() for part in row[1].split(",") if part.strip()]
            if len(distinct) > 1 and _num(row[4]) != len(set(distinct)):
                reasons.append("כמות אינה תואמת למספר סימוני פתח")
            linked = links.get(row[10], [])
            quote_ref = None
            if excluded:
                status = "excluded_mamad"
            elif len(linked) != 1 or row[10] in used:
                status = "unmapped"
                reasons.append("אין קישור ייחודי לשורת הצעת מקור")
            else:
                qn, q = linked[0]
                used.add(row[10])
                quote_ref = f"מחירי מקור!A{qn}:T{qn}"
                status = "linked_unapproved"
                part_ids = lambda s: {re.sub(r"^א(?=\d)", "", p.strip())
                                      for p in s.split(",") if p.strip()}
                if part_ids(row[1]) != part_ids(q[4]):
                    reasons.append("סימוני פתחים שונים במקורות")
                if not q[19]:
                    reasons.append("אסמכתת הצעת מקור חסרה")
                if q[15] != "1":
                    reasons.append("שורת ההצעה אינה כלולה בסכום המקור")
                for i, j in mapping.items():
                    if not row[i] or not q[j]:
                        reasons.append(labels[i] + " חסר באחד המקורות")
                    elif row[i] != q[j]:
                        reasons.append(labels[i] + " שונה או אינו בר השוואה")
                # Even matching text/dimensions is not a production measurement
                # or proof of hardware, color, fit, loads and installation scope.
            results.append({"part": row[1], "status": status, "issues": reasons,
                            "plan_ref": f"פתחים בתכנון!A{n}:N{n}", "quote_ref": quote_ref})
        controls = [_quote_control(qid, quotes, data["controls"])
                    for qid in sorted({r[1] for _, r in quotes if r[1]})]
        comparisons, comparison_status = _compare_quote_candidates(quotes, controls)
        snapshot = hashlib.sha256(json.dumps(tables, ensure_ascii=False, sort_keys=True,
                                               separators=(",", ":")).encode()).hexdigest()
        return {"status": "review_required", "project": plans[0][1][0],
                "source": WORKBOOK_URL, "pricing_source_version": "sha256:" + snapshot,
                "openings": results, "quote_candidates": controls,
                "quote_comparisons": comparisons, "comparison_status": comparison_status,
                "procurement_routes": {
                    "manufacturing_only": "requires_current_equivalent_quote_and_installation",
                    "manufacturing_and_installation": "requires_verified_full_scope_quote",
                    "installation_only": "requires_matched_product_and_installer_quote",
                },
                "recorded_gaps": [{"part": r[1], "gap": r[3], "action": r[4],
                                   "ref": f"פערי מפרט!A{n}:G{n}"} for n, r in gap_rows],
                "supplier_price_verified": False, "full_cost_ils": None, "profit_ils": None,
                "binding_quote": False,
                "missing": ["מפרט ומידות ייצור מאושרים", "הצעת ספק על מפרט שקול",
                            "התקנה ומדידה, הובלה, יתר עלויות ורזרבה", "תנאי תשלום ומכירה מאומתים"]}
    except (KeyError, TypeError, IndexError, ValueError, OSError) as exc:
        log.warning("Project pricing source audit blocked: %s", type(exc).__name__)
        return _error("pricing_source_audit_unavailable")
    except Exception as exc:
        log.warning("Project pricing source audit unavailable: %s", type(exc).__name__)
        return _error("pricing_source_audit_unavailable")


def phase1_reference_evidence(*, tables=None):
    """One existing workbook read per discovery batch.

    Reconciled historical prices are directional references, not a quotation,
    cost, or margin for a new opportunity.  Compare only the same documented
    project/opening/quantity/series; never infer net profit from a price gap.
    """
    import hashlib
    if tables is None:
        tables = _load_audit_tables()
    quotes = _audit_rows(tables, "quotes")
    controls = _audit_rows(tables, "controls")
    by_id = {qid: _quote_control(qid, quotes, controls)
             for qid in {r[1] for _, r in quotes if r[1]}}
    historical = []
    portfolio = {}
    from itertools import combinations
    groups = {}
    for n, r in quotes:
        if r[15] == "1" and by_id.get(r[1], {}).get("arithmetic") == "source_total_reconciled":
            groups.setdefault((r[2], r[4], tuple(r[i] for i in _COMPARISON_FIELDS)), []).append((n, r))
            # Recorded conventional opening examples establish product history
            # even before a new prospect supplies dimensions/series. No net
            # price-gaps or candidate estimates can be inferred from these.
            if r[9] and re.search(r"הזזה|קיפ|ציר|קבוע|חלונ|ויטרינ|דלת", r[10]):
                kind = _comparison_price_basis([(n, r)])
                if kind == "bundle_or_scope_unverified" and r[16] not in {"הצעת ספק כוללת", "הצעת קבלן כוללת"}:
                    continue
                portfolio.setdefault((kind, r[16]), {"price_type": r[16], "product_basis": "historical_conventional_opening",
                    "series": r[9], "opening": r[10], "ref": f"מחירי מקור!A{n}:T{n}",
                    "control_ref": by_id[r[1]]["control_ref"], "candidate_price": None})
    for (project, part, fields), rows in groups.items():
        if not project or not part or not all(fields):
            continue
        for (an, ar), (bn, br) in combinations(rows, 2):
            if ar[1] == br[1]:
                continue
            if br[16] == "הצעת מתחרה ללקוח":
                an, ar, bn, br = bn, br, an, ar
            if ar[16] != "הצעת מתחרה ללקוח" or br[16] not in {
                "הצעת ספק כוללת", "הצעת קבלן כוללת", "אור זיו — ייצור בלבד לפי הבעלים"}:
                continue
            sell, supply = _agorot(ar[13]), _agorot(br[13])
            if not sell or not supply:
                continue
            historical.append({"series": ar[9], "opening": ar[10],
                "customer_reference_agorot": sell, "supplier_reference_agorot": supply,
                "supplier_price_type": br[16], "unit_reference_only": True,
                "refs": [f"מחירי מקור!A{an}:T{an}", f"מחירי מקור!A{bn}:T{bn}",
                         by_id[ar[1]]["control_ref"], by_id[br[1]]["control_ref"]]})
    return {"status": "read_ok", "source": WORKBOOK_URL,
            "snapshot_sha256": hashlib.sha256(json.dumps(tables, ensure_ascii=False, sort_keys=True,
                                                        separators=(",", ":")).encode()).hexdigest(),
            "reconciled_quotes": sum(v["arithmetic"] == "source_total_reconciled" for v in by_id.values()),
            "historical_references": historical, "portfolio_references": list(portfolio.values()), "net_profit_verified": False}
