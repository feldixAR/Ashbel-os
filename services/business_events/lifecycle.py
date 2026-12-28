"""Read-only post-sale evidence gate.

Canonical CRM rows expose recorded early milestones and structured QA-attested
stage evidence. The adapter does NOT re-read document bytes independently;
attestations are not proof of actual document access or monetary recognition.
The synthetic evaluator uses the same order/consistency rules in isolation.
No event fact, external call, new CRM or mutation is used.
"""
from datetime import datetime, timezone
import hashlib
import json
import re

STAGES = (
    "lead", "spec_quote", "contract_deposit", "procurement_cashflow",
    "measurement_production", "receipt", "installation", "handover",
    "collection_profit",
)
FIXTURE_PREFIX = "fixture://asif-lifecycle/"
_VERSION = re.compile(r"[A-Za-z0-9_.-]{1,50}")


def live_lifecycle_hold():
    """No untrusted facts are accepted as evidence. No write or stage change."""
    return {
        "status": "hold_unverified_evidence",
        "mode": "read_only",
        "stage": None,
        "next_gate": "independent_source_evidence_required",
        "collected_ils": None,
        "verified_contractor_profit_ils": None,
        "source_write": False,
        "external_execution": False,
    }


def _ref(x):
    return (isinstance(x, str) and x.startswith(FIXTURE_PREFIX)
            and len(x) > len(FIXTURE_PREFIX))


def _money(x):
    # integer agorot only; booleans are not money.
    return type(x) is int and x >= 0


def _version(x):
    return isinstance(x, str) and bool(_VERSION.fullmatch(x))


def _stamp(x):
    if not isinstance(x, str):
        return None
    try:
        t = datetime.fromisoformat(x.replace("Z", "+00:00"))
        return t if t.tzinfo is not None else None
    except ValueError:
        return None


def _all_refs(data, *fields):
    return all(_ref(data.get(k)) for k in fields)


def _blocked(state, code, expected, duplicates, **extra):
    return {
        "mode": "synthetic_fixture_only", "status": "hold",
        "reason": code, "stage": state, "next_gate": expected,
        "duplicate_events": duplicates, "external_execution": False,
        "source_write": False, "business_acceptance": False,
        **extra,
    }


def evaluate_synthetic_lifecycle(lead_id, records):
    """Evaluate a bounded, explicitly synthetic fixture only.

    Idempotency and order are exercised in memory, not a second CRM.
    Refs identify fixture documents; they are not attestations of real facts.
    The real business-event inbox remains the durable event authority.
    """
    if (not isinstance(lead_id, str) or not lead_id.startswith("SYNTHETIC-")
            or not isinstance(records, (list, tuple)) or len(records) > 100):
        return _blocked(None, "not_isolated_fixture", STAGES[0], 0)
    return _evaluate_ordered(lead_id, records, _ref, _ref)


def _evaluate_ordered(lead_id, records, ref_ok, event_id_ok):
    def all_refs(data, *fields):
        return all(ref_ok(data.get(k)) for k in fields)
    state, step = None, 0
    seen = {}
    duplicates = 0
    earlier = None
    spec_version = quote_version = contract_version = None
    sale_net = sale_gross = deposit_amount = None
    deposit_ref = None
    financial = {}

    for event in records:
        expected = STAGES[step] if step < len(STAGES) else None
        if not isinstance(event, dict):
            return _blocked(state, "invalid_record", expected, duplicates)
        key = event.get("event_id")
        stamp = _stamp(event.get("occurred_at"))
        kind, data = event.get("stage"), event.get("evidence")
        if (not event_id_ok(key) or event.get("lead_id") != lead_id
                or stamp is None or not isinstance(data, dict)):
            return _blocked(state, "identity_or_source_mismatch", expected, duplicates)
        if key in seen:
            if seen[key] != event:
                return _blocked(state, "source_event_conflict", expected, duplicates)
            duplicates += 1
            continue
        if kind != expected:
            return _blocked(state, "stage_out_of_order", expected, duplicates)
        if earlier is not None and stamp < earlier:
            return _blocked(state, "chronology_conflict", expected, duplicates)
        if step >= 2 and (data.get("spec_version") != spec_version
                          or data.get("quote_version") != quote_version):
            return _blocked(state, "spec_or_quote_version_conflict", expected, duplicates)
        if step >= 3 and data.get("contract_version") != contract_version:
            return _blocked(state, "contract_version_conflict", expected, duplicates)
        ok = False
        if kind == "lead":
            ok = all_refs(data, "crm_row_ref", "source_ref")
        elif kind == "spec_quote":
            spec_version, quote_version = data.get("spec_version"), data.get("quote_version")
            sale_net, sale_gross = data.get("sale_net_agorot"), data.get("sale_gross_agorot")
            ok = (all_refs(data, "approved_spec_ref", "quote_ref", "quote_qa_ref")
                  and _version(spec_version) and _version(quote_version)
                  and _money(sale_net) and _money(sale_gross)
                  and 0 < sale_net <= sale_gross)
        elif kind == "contract_deposit":
            contract_version = data.get("contract_version")
            required, deposit_amount = data.get("deposit_required_agorot"), data.get("deposit_paid_agorot")
            deposit_ref = data.get("deposit_receipt_ref")
            ok = (all_refs(data, "signed_contract_ref", "payment_schedule_ref")
                  and _version(contract_version) and _money(required) and _money(deposit_amount)
                  and required <= deposit_amount <= sale_gross
                  and data.get("contract_gross_agorot") == sale_gross
                  and (deposit_ref is None if deposit_amount == 0 else ref_ok(deposit_ref)))
        elif kind == "procurement_cashflow":
            legs = data.get("payment_order")
            opening = data.get("opening_agorot")
            reserve = data.get("reserve_agorot")
            cash_ok = _money(opening) and _money(reserve) and isinstance(legs, list) and 0 < len(legs) <= 100
            if cash_ok:
                balance, last, leg_refs = opening, None, set()
                if opening < reserve:
                    cash_ok = False
                # No speculative receipts: each receipt must point to fixture evidence.
                for leg in legs:
                    if not isinstance(leg, dict):
                        cash_ok = False
                        break
                    when = _stamp(leg.get("at"))
                    amount = leg.get("amount_agorot")
                    direction = leg.get("direction")
                    if (when is None or (last and when < last) or not _money(amount) or amount == 0
                            or direction not in {"receipt", "payment"} or not ref_ok(leg.get("ref"))
                            or leg["ref"] in leg_refs):
                        cash_ok = False
                        break
                    # Equal timestamps: do not assume receipt comes before payment.
                    if last and when == last:
                        cash_ok = False
                        break
                    last = when
                    leg_refs.add(leg["ref"])
                    balance += amount if direction == "receipt" else -amount
                    if balance < reserve:
                        cash_ok = False
                        break
            ok = (all_refs(data, "supplier_scope_ref", "supplier_qualification_ref",
                            "installer_qualification_ref", "cost_and_terms_ref", "warranty_split_ref",
                            "cashflow_source_ref") and cash_ok)
        elif kind == "measurement_production":
            measured = _stamp(data.get("measurements_approved_at"))
            released = _stamp(data.get("production_released_at"))
            ok = (all_refs(data, "signed_measurements_ref", "factory_scope_ref",
                            "release_ref", "production_complete_ref")
                  and measured is not None and released is not None
                  and earlier <= measured <= released <= stamp)
        elif kind == "receipt":
            ok = all_refs(data, "goods_receipt_ref", "quantity_quality_ref")
        elif kind == "installation":
            ok = all_refs(data, "installation_report_ref", "installation_qa_ref")
        elif kind == "handover":
            ok = (all_refs(data, "signed_handover_ref", "warranty_ref", "defect_report_ref")
                  and data.get("unresolved_defects") == 0
                  and type(data.get("unresolved_defects")) is int)
        elif kind == "collection_profit":
            payments = data.get("payments")
            costs = data.get("costs")
            if not isinstance(payments, list) or not isinstance(costs, list) or not payments or not costs:
                return _blocked(state, "financial_evidence_missing", expected, duplicates)
            def ledger(entries, key_name):
                refs = set()
                total = 0
                for e in entries:
                    if (not isinstance(e, dict) or not ref_ok(e.get("ref"))
                            or e["ref"] in refs or not _money(e.get(key_name))):
                        return None
                    refs.add(e["ref"])
                    total += e[key_name]
                return total
            paid = ledger(payments, "gross_agorot")
            cost = ledger(costs, "net_agorot")
            if paid is None or cost is None:
                return _blocked(state, "financial_ledger_missing_or_duplicate", expected, duplicates)
            if (deposit_amount and not any(p["ref"] == deposit_ref and p["gross_agorot"] == deposit_amount for p in payments)):
                return _blocked(state, "deposit_receipt_not_reconciled", expected, duplicates)
            if paid != sale_gross:
                return _blocked(state, "collection_incomplete_or_overpaid", expected, duplicates,
                                fixture_collected_gross_agorot=paid, fixture_contract_gross_agorot=sale_gross)
            ok = all_refs(data, "reconciled_collection_ref", "complete_cost_ledger_ref")
            if ok:
                financial = {"fixture_collected_gross_agorot": paid,
                             "fixture_cost_net_agorot": cost,
                             "fixture_contribution_net_agorot": sale_net-cost}
        if not ok:
            return _blocked(state, "missing_or_inconsistent_fixture_evidence", expected, duplicates)
        seen[key] = event
        earlier = stamp
        state = kind
        step += 1
    if step < len(STAGES):
        return _blocked(state, "next_gate_pending", STAGES[step], duplicates)
    return {"mode": "synthetic_fixture_only", "status": "fixture_pass",
            "stage": state, "next_gate": None, "duplicate_events": duplicates,
            "external_execution": False, "source_write": False,
            "business_acceptance": False, **financial}

# Append one line per QA-attested transition to the existing canonical Z field.
# The runtime reads only this exact versioned prefix; it never interprets arbitrary
# customer text as a contract, payment or acceptance. The QA digest is integrity
# evidence, NOT a signature or independent authentication of the reviewer.
MARKER = "[ASIF-LIFECYCLE-V1] "
DOC_REF = re.compile(r"(?:drive|library):[A-Za-z0-9_-]{15,150}@[a-f0-9]{64}")
ROW_REF = re.compile(r"crm:[A-Za-z0-9_-]{20,150}:Z[2-9][0-9]*@[a-f0-9]{64}|crm:[A-Za-z0-9_-]{20,150}:Z1[0-9]+@[a-f0-9]{64}")
EVENT_ID = re.compile(r"ASIF-LIFECYCLE-[A-Za-z0-9_.-]{8,120}")
LEAD_ID = re.compile(r"[A-Za-z0-9_-]{6,100}")
HEX = re.compile(r"[a-f0-9]{64}")
SUMMARY_STAGE_ORDER = ("lead_recorded", "quote_reported_sent", "quote_reported_received", *STAGES[1:])


def _hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                                     sort_keys=True, allow_nan=False).encode()).hexdigest()


def _doc_ref(value):
    return isinstance(value, str) and bool(DOC_REF.fullmatch(value))


def _canonical_ref(value):
    return _doc_ref(value) or (isinstance(value, str) and bool(ROW_REF.fullmatch(value)))


def _event_id(value):
    return isinstance(value, str) and bool(EVENT_ID.fullmatch(value))


def _source_refs(value):
    """References only from declared ref fields, including nested ledgers."""
    if isinstance(value, dict):
        for key, val in value.items():
            if key == "ref" or key.endswith("_ref"):
                if val is not None:
                    yield val
            else:
                yield from _source_refs(val)
    elif isinstance(value, list):
        for val in value:
            yield from _source_refs(val)


def _unique_json_fields(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate_json_field")
        out[key] = value
    return out


def _parse_attestations(note, lead_id, row_num, source_time):
    """Fail closed on malformed, future, foreign-row, unbound or conflicted records."""
    records = []
    for line in note.splitlines():
        if not line.startswith(MARKER):
            if line.strip().startswith("[ASIF-LIFECYCLE-"):
                raise ValueError("unsupported_or_malformed_lifecycle_marker")
            continue
        encoded = line[len(MARKER):]
        if len(encoded) > 16000 or len(records) >= 40:
            raise ValueError("lifecycle_marker_limit")
        try:
            record = json.loads(encoded, object_pairs_hook=_unique_json_fields)
        except (ValueError, TypeError):
            raise ValueError("malformed_lifecycle_marker") from None
        if not isinstance(record, dict) or set(record) != {"lead_id", "row", "event_id", "stage", "occurred_at", "evidence", "qa"}:
            raise ValueError("lifecycle_marker_schema")
        qa = record["qa"]
        occurred = _stamp(record["occurred_at"])
        if (record["lead_id"] != lead_id or type(record["row"]) is not int or record["row"] != row_num
                or not _event_id(record["event_id"]) or record["stage"] not in STAGES[1:]
                or occurred is None or occurred > source_time or not isinstance(record["evidence"], dict)):
            raise ValueError("lifecycle_marker_identity_or_time")
        if (not isinstance(qa, dict) or set(qa) != {"role", "outcome", "review_ref", "reviewed_at", "record_sha256"}
                or qa.get("role") != "independent_chatgpt_qa"
                or qa.get("outcome") != "pass"
                or not _doc_ref(qa.get("review_ref"))):
            raise ValueError("lifecycle_marker_qa_missing")
        reviewed = _stamp(qa["reviewed_at"])
        proof = {k: v for k, v in record.items() if k != "qa"}
        if reviewed is None or not occurred <= reviewed <= source_time or _hash(proof) != qa.get("record_sha256"):
            raise ValueError("lifecycle_marker_qa_mismatch")
        refs = list(_source_refs(record["evidence"]))
        if not refs or any(not _doc_ref(ref) for ref in refs) or qa["review_ref"] in refs:
            raise ValueError("lifecycle_marker_document_refs_missing")
        # Full QA envelope participates in replay identity so QA changes conflict.
        records.append(record)
    return records


def _recorded_quote_status(row):
    """Conservative source-W milestone corroborated by source-L for receipt.

    Explicit negation, uncertainty or a draft wins over positive wording in
    the same status. This is a recorded report, not delivery verification.
    """
    status = row.get("מצב הצעת מחיר", "")
    if not isinstance(status, str):
        return "lead_recorded"
    # Restrict to verbs/wording relevant to delivery, not a separate lack of
    # approval for price or specification (which is expected at this stage).
    uncertain = re.compile(
        r"טיוטה|אין קבלה|אין אישור קבלה|"
        r"(?:לא|טרם|אין|בלי|ללא|אולי|ייתכן|ספק)\s+[^.;\n]{0,30}?"
        r"(?:אישר\s+קבלת|אישר\s+שקיבל|נשלח[הו]?|נמסר[הו]?|התקבל[הו]?|קיבל[הו]?|קבלת ההצעה)\b")
    receipt = re.compile(r"(?:אישר(?:ה|ו)?|אישור)\s+(?:קבלת ההצעה|שקיבל(?:ה|ו)? את ההצעה)")
    if uncertain.search(status):
        return "lead_recorded"
    if receipt.search(status):
        history = row.get("סיכום ומעקב", "")
        if isinstance(history, str) and any(receipt.search(line) and not uncertain.search(line)
                                           for line in reversed(re.split(r"[.;\n]", history))):
            return "quote_reported_received"
        return "lead_recorded"
    if re.search(r"(?:נשלח[ה]?|נמסר[ה]?)", status):
        return "quote_reported_sent"
    return "lead_recorded"

def canonical_lifecycle(row, spreadsheet_id, source_fingerprint, fetched_at, *, snapshot_complete=False):
    """Read-only stage assessment from an actual verified canonical lead row.

    Independently re-read source bytes would be required for release, accounting
    recognition and actual business acceptance. This adapter does not do that.
    """
    lead_id, row_num = row.get("מזהה ליד"), row.get("_row")
    source_time = _stamp(fetched_at)
    required = {"מזהה ליד", "שם הלקוח", "סטטוס", "סיכום ומעקב", "מצב הצעת מחיר",
                "סכום הצעה", "קישור לתיקיית לקוח", "הערות / מעקב מקור"}
    base = live_lifecycle_hold()
    if (not snapshot_complete or not required.issubset(row)
            or not isinstance(lead_id, str) or not LEAD_ID.fullmatch(lead_id)
            or not isinstance(row.get("שם הלקוח"), str) or not row["שם הלקוח"].strip()
            or type(row_num) is not int or row_num < 2 or source_time is None
            or not isinstance(spreadsheet_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,150}", spreadsheet_id)
            or not isinstance(source_fingerprint, str) or not HEX.fullmatch(source_fingerprint)):
        return {**base, "reason": "canonical_row_or_snapshot_not_verified"}
    note = row["הערות / מעקב מקור"]
    if not isinstance(note, str):
        return {**base, "reason": "canonical_note_invalid"}
    early = _recorded_quote_status(row)
    # No customer name, text, note or amount in the gate/receipt.
    result = {**base, "lead_id": lead_id, "row": row_num, "stage": early,
              "status": "hold_canonical_recorded_stage", "mode": "canonical_crm_read_only",
              "next_gate": "spec_quote", "reason": "structured_qa_evidence_missing",
              "evidence_hash": _hash({k: row.get(k, "") for k in sorted(required)})}
    try:
        attestations = _parse_attestations(note, lead_id, row_num, source_time)
    except (ValueError, TypeError) as exc:
        return {**result, "status": "hold_attestation_invalid", "reason": str(exc)}
    if not attestations:
        return result
    # The current CRM row is the first stage; no synthetic fixture or user-supplied
    # lead claim enters the live workflow. Use earliest possible timestamp for
    # the row-identity baseline only; all substantive event dates are attested.
    row_ref = f"crm:{spreadsheet_id}:Z{row_num}@{source_fingerprint}"
    lead_record = {"event_id": "ASIF-LIFECYCLE-ROW-" + f"{row_num:08d}",
                   "lead_id": lead_id, "stage": "lead",
                   "occurred_at": "1970-01-01T00:00:00+00:00",
                   "evidence": {"crm_row_ref": row_ref, "source_ref": row_ref}}
    ordered = _evaluate_ordered(lead_id, [lead_record, *attestations], _canonical_ref, _event_id)
    stage = ordered["stage"]
    if stage not in {None, "lead"}:
        result.update(attested_candidate_stage=stage, mode="qa_attested_canonical_crm")
    # A structurally attested chain is not an independent document read. Money
    # fields deliberately stay null, and synthetic evaluator outputs are ignored.
    complete = ordered["status"] == "fixture_pass"
    return {**result,
            "status": "qa_attested_chain_complete" if complete else
                      "hold_attested_gate" if ordered["reason"] == "next_gate_pending" else "hold_attestation_invalid",
            "next_gate": None if complete else ordered["next_gate"] or "independent_document_verification",
            "reason": "qa_attestation_not_independent_document_read" if complete else ordered["reason"],
            "duplicate_events": ordered["duplicate_events"],
            **({"qa_attested_collected_gross_agorot": ordered["fixture_collected_gross_agorot"],
                "qa_attested_cost_net_agorot": ordered["fixture_cost_net_agorot"],
                "qa_attested_contribution_net_agorot": ordered["fixture_contribution_net_agorot"]} if complete else {})}


def lifecycle_summary(by_lead, source_fingerprint, *, limit=12):
    """Bounded non-PII receipt; counts all rows, samples high-signal stages."""
    if not isinstance(by_lead, dict):
        by_lead = {}
    good = [r for r in by_lead.values() if isinstance(r, dict) and type(r.get("row")) is int]
    counts = {}
    for gate in good:
        stage = gate["stage"]
        counts[stage] = counts.get(stage, 0) + 1
    candidates = {}
    for gate in good:
        stage = gate.get("attested_candidate_stage")
        if stage:
            candidates[stage] = candidates.get(stage, 0) + 1
    interesting = [gate for gate in good if gate["stage"] != "lead_recorded" or gate.get("attested_candidate_stage") or gate["status"] == "hold_attestation_invalid"]
    interesting.sort(key=lambda r: (SUMMARY_STAGE_ORDER.index(r.get("attested_candidate_stage") or r["stage"]), r["row"]), reverse=True)
    return {"rows_scanned": len(good), "stage_counts": counts, "attested_candidate_counts": candidates, "interesting_rows": len(interesting),
            "source_snapshot_sha256": source_fingerprint,
            "evidence_hash": _hash(sorted([(r["row"], r["stage"], r.get("attested_candidate_stage"), r["status"], r["next_gate"], r["evidence_hash"]) for r in good])),
            "samples": [{"row": r["row"], "stage": r["stage"], "status": r["status"], "next_gate": r["next_gate"],
                         "attested_candidate_stage": r.get("attested_candidate_stage"), "evidence_hash": r["evidence_hash"]} for r in interesting[:limit]],
            "sample_omitted": max(0, len(interesting)-limit),
            "external_execution": False, "source_write": False,
            "financial_recognition": False}


def lifecycle_for_item(context, item):
    """Resolve an existing followup by lead ID or a work row by an explicit
    canonical lead-row reference; otherwise fail closed rather than fuzzy-match names.
    """
    by_lead = context.get("lifecycle_by_lead") or {}
    lead_id = item.get("lead_id")
    if lead_id and lead_id in by_lead:
        return by_lead[lead_id]
    ref = str((item.get("evidence") or {}).get("source_reference") or "")
    candidates = set(int(n) for n in re.findall(r"(?:'לידים'|לידים)!\s*(?:A)?([1-9][0-9]*)(?=[:\s;,]|$)", ref))
    if len(candidates) == 1:
        matches = [gate for gate in by_lead.values() if gate.get("row") in candidates]
        # A row number alone can become stale; require explicit same ID in
        # source or a unique exact first-line subject match already in snapshot.
        if len(matches) == 1:
            gate = matches[0]
            if gate["lead_id"] in ref:
                return gate
            identity = [p for p in context.get("prospect_records", []) if p.get("id") == gate["lead_id"]]
            if (len(identity) == 1 and identity[0].get("name")
                    and identity[0]["name"] == str(item.get("subject") or "").splitlines()[0]):
                return gate
    return live_lifecycle_hold()


# Small, source-bound projection for the existing CEO conversation. This does
# not change stage, independently verify documents, or recognize money.
OWNER_STAGE_LABELS = {
    "lead_recorded": "ליד מתועד",
    "quote_reported_sent": "הצעה דווחה כנשלחה",
    "quote_reported_received": "קבלת הצעה דווחה (לא אישור מחיר או חוזה)",
    "spec_quote": "מפרט והצעה",
    "contract_deposit": "הסכם ומקדמה",
    "procurement_cashflow": "רכש ותזרים",
    "measurement_production": "מדידה וייצור",
    "receipt": "קבלת סחורה",
    "installation": "התקנה",
    "handover": "מסירה ואחריות",
    "collection_profit": "גבייה ורווח",
}
OWNER_GATE_ACTIONS = {
    "spec_quote": "לאמת מפרט מאושר, גרסת הצעה ובקרת מחיר ומפרט.",
    "contract_deposit": "לאמת הסכם חתום, גרסת ההסכם, לוח תשלומים ואסמכתת מקדמה כשנדרשת.",
    "procurement_cashflow": "לאמת תכולת ייצור והתקנה, הספקים, תנאי תשלום, אחריות וכיסוי תזרים.",
    "measurement_production": "לאמת מדידות חתומות, תכולת מפעל, אישור שחרור וראיית ייצור.",
    "receipt": "לאמת קבלה, כמות ובקרת איכות סחורה.",
    "installation": "לאמת דוח התקנה ובקרה נפרדת.",
    "handover": "לאמת מסירה חתומה, אחריות וטיפול בליקויים.",
    "collection_profit": "להצליב אסמכתאות תקבולים עם ההסכם ועלויות בפועל; רק אז לחשב רווח.",
    "independent_document_verification": "לקרוא ולאמת בפועל את אסמכתאות המקור; לא להסתמך על תיעוד QA קנוני בלבד.",
}


def owner_lifecycle_view(context, lead_id=None):
    """Bounded read-only conversation receipt from the current CRM snapshot.

    Report recorded milestones and candidate attestations *separately*. A
    structurally complete attestation chain is never treated as verified
    contracts, bank receipts, authorization, or actual profit.
    """
    fingerprint = context.get("snapshot_sha256")
    gates = context.get("lifecycle_by_lead")
    if (context.get("health") != "read_ok"
            or context.get("source_freshness") != "verified_same_version"
            or not isinstance(fingerprint, str) or not HEX.fullmatch(fingerprint)
            or not isinstance(gates, dict)):
        return {"status": "blocked", "reason": "lifecycle_source_unverified"}
    base = {"status": "source_recorded_only", "snapshot_sha256": fingerprint,
            "financial_recognition": False, "source_write": False,
            "external_execution": False, "collected_ils": None,
            "verified_contractor_profit_ils": None}
    if lead_id is None:
        good = {key: gate for key, gate in gates.items() if isinstance(gate, dict)
                and gate.get("lead_id") == key and gate.get("stage") in OWNER_STAGE_LABELS
                and type(gate.get("row")) is int and gate["row"] >= 2
                and gate.get("attested_candidate_stage") in (*STAGES[1:], None)
                and "status" in gate and "next_gate" in gate
                and isinstance(gate.get("evidence_hash"), str) and HEX.fullmatch(gate["evidence_hash"])}
        if len(good) != len(gates) or (not good and context.get("lead_review", {}).get("identified_records", 0)):
            return {"status": "blocked", "reason": "lifecycle_gate_identity_unverified"}
        summary = lifecycle_summary(good, fingerprint, limit=0)
        return {**base, "scope": "portfolio", "rows_scanned": summary["rows_scanned"],
                "stage_counts": summary["stage_counts"],
                "attested_candidate_counts": summary["attested_candidate_counts"],
                "invalid_attestations": sum(g.get("status") == "hold_attestation_invalid" for g in good.values()),
                "evidence_hash": summary["evidence_hash"]}
    gate = gates.get(lead_id)
    if (not isinstance(gate, dict) or gate.get("lead_id") != lead_id
            or type(gate.get("row")) is not int or gate["row"] < 2
            or gate.get("stage") not in OWNER_STAGE_LABELS
            or not isinstance(gate.get("evidence_hash"), str) or not HEX.fullmatch(gate["evidence_hash"])):
        return {"status": "blocked", "reason": "lifecycle_lead_unverified"}
    invalid = gate.get("status") == "hold_attestation_invalid"
    next_gate = ("independent_document_verification" if invalid or gate.get("status") == "qa_attested_chain_complete"
                 else gate.get("next_gate"))
    if next_gate not in OWNER_GATE_ACTIONS:
        next_gate = "independent_document_verification"
    candidate = gate.get("attested_candidate_stage")
    hints = (context.get("lifecycle_review_targets") or {}).get(lead_id)
    next_followup = {}
    if isinstance(hints, dict) and hints.get("evidence_hash") == gate["evidence_hash"] and hints.get("row") == gate["row"]:
        next_followup = {"recorded_next_action": hints.get("recorded_next_action"),
                         "recorded_followup_date": hints.get("recorded_followup_date"),
                         "followup_refs": [f"'לידים'!K{gate['row']}", f"'לידים'!C{gate['row']}"]}
    return {**base, **next_followup, "scope": "lead", "lead_id": lead_id,
            "source_ref": f"'לידים'!Z{gate['row']}",
            "recorded_stage_refs": [f"'לידים'!W{gate['row']}", f"'לידים'!L{gate['row']}"],
            "evidence_hash": gate["evidence_hash"],
            "recorded_stage": gate["stage"], "candidate_stage": candidate if candidate in STAGES[1:] and not invalid else None,
            "gate_status": gate.get("status"), "next_gate": next_gate,
            "next_action": OWNER_GATE_ACTIONS[next_gate]}


def _canonical_folder_id(row):
    from urllib.parse import urlparse
    try:
        url = urlparse(str(row.get("קישור לתיקיית לקוח") or ""))
    except ValueError:
        return None
    match = re.fullmatch(r"/drive/(?:u/[0-9]+/)?folders/([A-Za-z0-9_-]{15,150})/?", url.path)
    return match.group(1) if url.scheme == "https" and url.netloc == "drive.google.com" and match else None


def lifecycle_review_target(row, gate):
    """Ephemeral identity + work action from the EXACT existing CRM row."""
    if (gate.get("lead_id") != row.get("מזהה ליד") or gate.get("row") != row.get("_row")
            or not isinstance(gate.get("evidence_hash"), str) or not HEX.fullmatch(gate["evidence_hash"])):
        return None
    def short(value):
        return " ".join(str(value or "").split())[:360] or None
    return {"lead_id":gate["lead_id"], "row":gate["row"], "evidence_hash":gate["evidence_hash"],
            "folder_id":_canonical_folder_id(row), "next_gate":gate.get("next_gate"),
            "recorded_next_action":short(row.get("פעולה הבאה")),
            "recorded_followup_date":short(row.get("תאריך פעולה"))}


def lifecycle_document_manifest(row, fetched_at, gate):
    """Ephemeral evidence refs for the last structurally attested stage only.

    Source row is the existing CRM, not an HTTP/model-supplied filename. Keep
    document identifiers out of the general lifecycle receipt and ledger.
    """
    if (gate.get("status") not in ("hold_attested_gate", "qa_attested_chain_complete")
            or not gate.get("attested_candidate_stage") or gate.get("lead_id") != row.get("מזהה ליד")
            or gate.get("row") != row.get("_row")):
        return None
    folder = _canonical_folder_id(row)
    if not folder:
        return None
    try:
        records = _parse_attestations(row["הערות / מעקב מקור"], row["מזהה ליד"], row["_row"], _stamp(fetched_at))
        latest = [r for r in records if r["stage"] == gate["attested_candidate_stage"]]
        if not latest or any(r != latest[0] for r in latest):
            return None
        record = latest[0]
        refs = sorted(set([record["qa"]["review_ref"], *_source_refs(record["evidence"])]))
        if not 1 <= len(refs) <= 16:
            return None
        return {"lead_id":gate["lead_id"], "stage":record["stage"], "event_id":record["event_id"],
                "evidence_hash":gate["evidence_hash"], "folder_id":folder, "refs":refs}
    except (KeyError, TypeError, ValueError):
        return None


def verify_lifecycle_document_manifest(manifest, read_document):
    """Independently compare source bytes at the recorded hashes.

    This verifies provenance/integrity, not semantic agreement, contractual
    liability, payment occurrence, financial recognition, or permission to act.
    No write, model call or alternative provider.
    """
    base = {"status":"blocked", "scope":"last_attested_stage_only",
            "financial_recognition":False, "business_acceptance":False,
            "external_execution":False, "source_write":False, "verified_count":0}
    if not isinstance(manifest, dict):
        return {**base, "reason":"canonical_document_manifest_missing"}
    refs, folder = manifest.get("refs"), manifest.get("folder_id")
    if (not isinstance(refs, list) or not 1 <= len(refs) <= 16
            or not isinstance(folder, str) or not re.fullmatch(r"[A-Za-z0-9_-]{15,150}", folder)
            or any(not _doc_ref(ref) for ref in refs)):
        return {**base, "reason":"canonical_document_manifest_invalid"}
    if any(not ref.startswith("drive:") for ref in refs):
        return {**base, "reason":"library_reference_not_accessible_to_server"}
    verified, total_bytes = 0, 0
    for ref in dict.fromkeys(refs):
        file_id, expected = ref[len("drive:"):].split("@",1)
        try:
            data = read_document(file_id, folder)
        except Exception:
            return {**base,"verified_count":verified,"reason":"document_read_unavailable"}
        if (not isinstance(data, dict) or data.get("status")!="read_ok"
                or data.get("folder_verified") is not True or not data.get("version")
                or type(data.get("bytes")) is not int or not 0 < data["bytes"] <= 4*1024*1024):
            return {**base,"verified_count":verified,"reason":"document_scope_or_version_unverified"}
        total_bytes += data["bytes"]
        if total_bytes > 8*1024*1024:
            return {**base,"verified_count":verified,"reason":"document_read_budget_exceeded"}
        if data.get("sha256") != expected:
            return {**base,"verified_count":verified,"reason":"document_content_changed"}
        verified += 1
    return {**base,"status":"source_bytes_matched","verified_count":verified,
            "stage":manifest.get("stage"),"evidence_hash":manifest.get("evidence_hash"),
            "reason":"independent_semantic_review_still_required"}


# Candidate inventory is independent of an attestation. Names and accessible
# text are review INPUT, never proof of a signature, approval, or payment.
_DRIVE_ID = re.compile(r"[A-Za-z0-9_-]{15,150}")
_FOLDER_MIME = "application/vnd.google-apps.folder"
_HISTORICAL = re.compile(r"היסטור|ארכיון|archive|history|לא תיקיית עבודה", re.I)
_REVIEW_FOLDERS = {
    "spec_quote": (("specification",r"^02 |מפרטים ושרטוטים|specification"), ("quote",r"^03 |הצעות מחיר|quotes?"),
                   ("source",r"^01 |תוכניות ומפרטי מקור|source plans")),
    "contract_deposit": (("contract",r"הסכמ|חוז|contract"), ("payment",r"מקדמ|תשלומ|payment")),
    "procurement_cashflow": (("procurement",r"רכש|ספק|procurement"), ("finance",r"תזרים|כספ|finance")),
    "measurement_production": (("measurement",r"מדיד|measurement"), ("production",r"ייצור|מפעל|production")),
    "receipt": (("receipt",r"קבלת סחורה|אספק|receipt|delivery"),),
    "installation": (("installation",r"התקנ|install"),),
    "handover": (("handover",r"מסיר|אחריות|ליקוי|handover|warranty"),),
    "collection_profit": (("finance",r"גביי|כספ|קבלות|תשלומ|finance|payment|cost"),),
}


def inspect_lifecycle_candidates(target, list_children, read_document, extract_text):
    """Bounded read-only source preparation; never turn a title into a fact.

    List exact client folder and at most three relevant nonhistorical direct
    child folders. Read at most four files (one per category, then one extra
    quote version), with exact listing identity, version, content hash, and
    ancestry. Sampling is deliberately not a claim of exhaustive coverage.
    """
    base={"scope":"next_stage_candidate_documents", "status":"blocked",
          "financial_recognition":False,"business_acceptance":False,"source_write":False,
          "external_execution":False,"verified_count":0,"text_read_count":0}
    if (not isinstance(target,dict) or not _DRIVE_ID.fullmatch(str(target.get("folder_id") or ""))
            or target.get("next_gate") not in _REVIEW_FOLDERS):
        return {**base,"reason":"canonical_client_folder_or_next_gate_missing"}
    folder,stage=target["folder_id"],target["next_gate"]
    groups=_REVIEW_FOLDERS[stage]
    candidates,seen,skipped=[],set(),0
    partial=False
    def checked_list(parent):
        nonlocal partial
        data=list_children(parent)
        if not isinstance(data,dict) or not isinstance(data.get("files"),list) or len(data["files"])>40:
            raise ValueError("bounded_folder_list_required")
        partial=partial or bool(data.get("nextPageToken"))
        files=[]
        for item in data["files"]:
            if (not isinstance(item,dict) or not _DRIVE_ID.fullmatch(str(item.get("id") or ""))
                    or item.get("parents")!=[parent] or item.get("trashed") is not False
                    or not isinstance(item.get("name"),str) or not item["name"].strip()
                    or not item.get("version") or not item.get("mimeType")):
                raise ValueError("folder_child_identity_unverified")
            files.append(item)
        if len({i["id"] for i in files})!=len(files):
            raise ValueError("duplicate_folder_child")
        return files
    def collect(items, group):
        nonlocal skipped,partial
        for item in items:
            mime=item["mimeType"]
            if mime==_FOLDER_MIME or _HISTORICAL.search(item["name"]) or mime=="application/vnd.google-apps.shortcut":
                skipped+=1
                continue
            if item["id"] in seen:
                raise ValueError("duplicate_document_identity")
            seen.add(item["id"])
            candidates.append((group,item))
    try:
        root=checked_list(folder)
        collect(root,"root")
        visited=[]
        for group,pattern in groups:
            children=[i for i in root if i["mimeType"]==_FOLDER_MIME
                      and not _HISTORICAL.search(i["name"]) and re.search(pattern,i["name"],re.I)]
            if len(children)>1:
                # Multiple same-category folders are ambiguous, don't choose.
                partial=True
                continue
            if len(children)==1 and children[0]["id"] not in visited:
                visited.append(children[0]["id"])
                collect(checked_list(children[0]["id"]),group)
        if len(visited)>3:
            raise ValueError("folder_scan_budget_exceeded")
    except Exception:
        return {**base,"reason":"candidate_folder_inventory_unverified","stage":stage}
    order=[g for g,_ in groups]+["root"]
    ranked={g:sorted([i for k,i in candidates if k==g],
                     key=lambda x:(str(x.get("modifiedTime") or ""),x["id"]),reverse=True) for g in order}
    chosen=[(g,ranked[g][0]) for g in order if ranked[g]][:4]
    if len(chosen)<4:
        chosen.extend(("quote",i) for i in ranked.get("quote",[])[1:2])
    results=[]
    remaining=8*1024*1024
    for group,item in chosen:
        name=" ".join(item["name"].split())[:160]
        info={"name":name,"category":group,"status":"not_read"}
        try:
            data=read_document(item["id"],folder,min(4*1024*1024,remaining))
            content=data.get("content")
            if (data.get("status")!="read_ok" or data.get("folder_verified") is not True
                    or str(data.get("version"))!=str(item["version"])
                    or data.get("mime")!=item["mimeType"] or not isinstance(content,bytes)
                    or not 0<len(content)<=remaining or data.get("bytes")!=len(content)
                    or hashlib.sha256(content).hexdigest()!=data.get("sha256")):
                info["reason"]="document_scope_version_or_content_unverified"
            else:
                remaining-=len(content)
                info.update(status="bytes_read",sha256=data["sha256"],
                            ref=f"drive:{item['id']}@{data['sha256']}",version=str(data["version"]))
                extracted=extract_text(content,data["mime"])
                if isinstance(extracted,dict) and extracted.get("text_read") is True:
                    info.update(status="text_read",text_chars=extracted.get("text_chars",0),
                                text_partial=bool(extracted.get("text_partial")),
                                visual_qa_required=True)
                else:
                    info["reason"]="text_or_visual_review_required"
        except Exception:
            info["reason"]="document_read_or_extraction_unavailable"
        results.append(info)
        if remaining<=0:
            partial=True
            break
    verified=sum(x["status"] in {"bytes_read","text_read"} for x in results)
    text_count=sum(x["status"]=="text_read" for x in results)
    return {**base,"status":"candidate_documents_read" if verified else "candidate_inventory_only",
            "reason":"semantic_qa_and_attestation_required","stage":stage,"inventory_count":len(candidates),
            "document_count":len(results),"verified_count":verified,"text_read_count":text_count,
            "candidate_documents":results,"listing_partial":partial,"sampled":len(candidates)>len(results),
            "non_file_or_excluded_entries":skipped,"semantic_qa_verified":False}


def _read_lifecycle_text(content, mime):
    # Existing document intelligence is reused with a narrow, bounded read.
    from skills.document_intelligence import read_lifecycle_evidence_text
    return read_lifecycle_evidence_text(content,mime)


def _with_lifecycle_drive(context, operation):
    """Existing read-only service-account. Shared bounded Drive access."""
    import os
    import time
    from urllib.parse import quote
    raw=os.getenv("ASHBEL_SHEETS_SERVICE_ACCOUNT_JSON","")
    if not raw:
        raise RuntimeError("google_credentials_missing")
    from google.oauth2.service_account import Credentials
    from google.auth.transport.requests import AuthorizedSession
    info=json.loads(raw)
    if info.get("type")!="service_account" or info.get("token_uri")!="https://oauth2.googleapis.com/token":
        raise ValueError("credentials_untrusted")
    creds=Credentials.from_service_account_info(info,scopes=["https://www.googleapis.com/auth/drive.readonly"])
    deadline=min(time.monotonic()+28,context.get("owner_model_deadline") or float("inf"))
    base_url="https://www.googleapis.com/drive/v3/files"
    fields="id,name,version,mimeType,parents,trashed,size,modifiedTime"
    def timeout():
        left=deadline-time.monotonic()
        if left<1:
            raise TimeoutError()
        return (min(3,left),min(6,left))
    with AuthorizedSession(creds,max_refresh_attempts=0,refresh_timeout=6) as session:
        def metadata(file_id):
            if not _DRIVE_ID.fullmatch(file_id):
                raise ValueError("document_id_invalid")
            r=session.get(base_url+"/"+quote(file_id,safe=""),params={"fields":fields,"supportsAllDrives":"true"},
                          timeout=timeout(),allow_redirects=False)
            if r.status_code!=200:
                raise ValueError("metadata_read_failed")
            data=r.json()
            if data.get("id")!=file_id or data.get("trashed") is not False or not data.get("version"):
                raise ValueError("metadata_identity_unverified")
            return data
        def in_folder(meta, folder):
            if not isinstance(meta.get("parents"),list) or len(meta["parents"])!=1:
                return False
            parent=meta["parents"][0]
            visited=set()
            for _ in range(5):
                if not isinstance(parent,str) or not _DRIVE_ID.fullmatch(parent) or parent in visited:
                    return False
                if parent==folder:
                    return True
                visited.add(parent)
                node=metadata(parent)
                if node.get("mimeType")!=_FOLDER_MIME or len(node.get("parents") or [])!=1:
                    return False
                parent=node["parents"][0]
            return False
        def children(folder):
            if metadata(folder).get("mimeType")!=_FOLDER_MIME:
                raise ValueError("not_folder")
            r=session.get(base_url,params={"q":f"'{folder}' in parents and trashed = false",
                          "fields":"nextPageToken,files("+fields+")","pageSize":40,"supportsAllDrives":"true",
                          "includeItemsFromAllDrives":"true"},timeout=timeout(),allow_redirects=False)
            if r.status_code!=200:
                raise ValueError("folder_read_failed")
            return r.json()
        def read_document(file_id,folder,budget=4*1024*1024,retain=False):
            before=metadata(file_id)
            mime=before.get("mimeType","")
            if not in_folder(before,folder) or not 0<budget<=4*1024*1024:
                return {"status":"blocked"}
            url=base_url+"/"+quote(file_id,safe="")
            if mime=="application/vnd.google-apps.document":
                url+="/export"
                params={"mimeType":"text/plain"}
            elif mime and not mime.startswith("application/vnd.google-apps."):
                if not str(before.get("size","")).isdigit() or not 0<int(before["size"])<=budget:
                    return {"status":"blocked"}
                params={"alt":"media","supportsAllDrives":"true"}
            else:
                return {"status":"blocked"}
            digest,size=hashlib.sha256(),0
            content=bytearray() if retain else None
            with session.get(url,params=params,timeout=timeout(),allow_redirects=False,stream=True) as r:
                if r.status_code!=200:
                    return {"status":"blocked"}
                for chunk in r.iter_content(64*1024):
                    size+=len(chunk)
                    if size>budget or time.monotonic()>deadline:
                        return {"status":"blocked"}
                    digest.update(chunk)
                    if retain:
                        content.extend(chunk)
            after=metadata(file_id)
            if any(before.get(k)!=after.get(k) for k in ("version","parents","mimeType","size")) or not in_folder(after,folder):
                return {"status":"blocked"}
            result={"status":"read_ok","folder_verified":True,"version":before["version"],"mime":mime,
                    "bytes":size,"sha256":digest.hexdigest()}
            if retain:
                result["content"]=bytes(content)
            return result
        return operation(children,read_document)


def check_owner_lifecycle_documents(context,lead_id):
    """Check recorded hashes OR prepare real candidate evidence pre-attestation."""
    view=owner_lifecycle_view(context,lead_id)
    manifests=context.get("lifecycle_document_manifests") or {}
    manifest=manifests.get(lead_id) if isinstance(manifests,dict) else None
    targets=context.get("lifecycle_review_targets") or {}
    target=targets.get(lead_id) if isinstance(targets,dict) else None
    if view.get("status")!="source_recorded_only":
        return verify_lifecycle_document_manifest(None,None)
    if isinstance(manifest,dict) and manifest.get("lead_id")==lead_id and manifest.get("evidence_hash")==view["evidence_hash"]:
        operation=lambda _,read:verify_lifecycle_document_manifest(manifest,read)
    elif (view.get("gate_status")=="hold_canonical_recorded_stage" and isinstance(target,dict)
          and target.get("lead_id")==lead_id and target.get("evidence_hash")==view["evidence_hash"]
          and target.get("next_gate")==view.get("next_gate") and target.get("folder_id")):
        operation=lambda children,read:inspect_lifecycle_candidates(target,children,
               lambda file_id,folder,budget:read(file_id,folder,budget,retain=True),_read_lifecycle_text)
    elif isinstance(target,dict) and target.get("lead_id")==lead_id and target.get("evidence_hash")==view["evidence_hash"] and not target.get("folder_id"):
        return {**verify_lifecycle_document_manifest(None,None),"reason":"canonical_client_folder_missing"}
    else:
        return verify_lifecycle_document_manifest(None,None)
    try:
        return _with_lifecycle_drive(context,operation)
    except Exception as exc:
        return {"status":"blocked","reason":"google_credentials_missing" if str(exc)=="google_credentials_missing"
                else "document_read_unavailable","verified_count":0,"financial_recognition":False,
                "business_acceptance":False,"source_write":False,"external_execution":False}


# Internal durable QA-to-CRM boundary. No model-provided "approved" boolean,
# arbitrary user marker, or generic advisory QA receipt can advance a stage.
def lifecycle_review_task_id(lead_id, stage, base_evidence_hash):
    import uuid
    return str(uuid.uuid5(uuid.NAMESPACE_URL,
               "ashbel:lifecycle-stage-qa:"+lead_id+":"+stage+":"+base_evidence_hash))


def lifecycle_proof(lead_id,row,stage,occurred_at,evidence):
    """Stable identity for the exact proposed transition, before independent QA."""
    core={"lead_id":lead_id,"row":row,"stage":stage,"occurred_at":occurred_at,"evidence":evidence}
    return {**core,"event_id":"ASIF-LIFECYCLE-"+_hash(core)[:48]}


def validate_stage_review_tasks(qa,specialist,gate,context,now):
    """Validate ONLY independently persisted, stage-specific existing TaskModel records.

    Both calls must be OpenAI, separate provider response IDs and task IDs,
    exact source/policy/lead/stage/proof digest. The review still needs the
    independently re-read source/QA artifact bytes before the writer may run.
    Generic advisory QA and forged owner strings cannot satisfy this contract.
    """
    def blocked(reason):
        return {"status":"blocked","reason":reason}
    if not isinstance(qa,dict) or not isinstance(specialist,dict):
        return blocked("independent_stage_qa_task_missing")
    lead,stage,base=gate.get("lead_id"),gate.get("next_gate"),gate.get("evidence_hash")
    if (stage not in STAGES[1:] or not LEAD_ID.fullmatch(str(lead or "")) or not HEX.fullmatch(str(base or ""))
            or context.get("source_freshness")!="verified_same_version"
            or (context.get("governing_spec") or {}).get("health")!="read_ok"):
        return blocked("stage_source_or_policy_unverified")
    expected=lifecycle_review_task_id(lead,stage,base)
    common={"source_ref":"ashbelos:owner-console","source_fingerprint":context.get("snapshot_sha256"),
            "spec_revision":(context.get("governing_spec") or {}).get("revision"),"lead_id":lead,"stage":stage,
            "lifecycle_base_evidence_hash":base}
    qi,qo=qa.get("input_data") or {},qa.get("output_data") or {}
    si,so=specialist.get("input_data") or {},specialist.get("output_data") or {}
    if (not common["spec_revision"] or not HEX.fullmatch(str(common["source_fingerprint"] or ""))
            or not all(isinstance(x,dict) for x in (qi,qo,si,so))
            or not all(qi.get(k)==v and si.get(k)==v for k,v in common.items())
            or qa.get("id")!=expected or qa.get("type")!="business_event_ai_qa" or qa.get("action")!="auditor"
            or qa.get("agent_id")!="asif_llm_qa" or qa.get("status")!="done"
            or specialist.get("type")!="business_event_ai_specialist" or specialist.get("status")!="done"
            or specialist.get("agent_id") not in {"asif_llm_"+r for r in ("sales","engineering","procurement","pricing","operations","finance")}
            or specialist.get("agent_id")==qa.get("agent_id") or not specialist.get("id")
            or specialist.get("id")==expected or not qa.get("trace_id") or qa.get("trace_id")!=specialist.get("trace_id")
            or qo.get("specialist_task_id")!=specialist.get("id") or qo.get("task_id")!=expected
            or so.get("task_id")!=specialist.get("id") or qo.get("provider")!="openai" or so.get("provider")!="openai"
            or not qo.get("model") or qo.get("model")!=qa.get("model_used")
            or not so.get("model") or so.get("model")!=specialist.get("model_used")
            or not qo.get("provider_response_id") or not so.get("provider_response_id")
            or qo["provider_response_id"]==so["provider_response_id"]
            or qo.get("status")!="provider_checked" or qo.get("passed") is not True
            or so.get("status")!="completed_stage_proposal_only"):
        return blocked("independent_stage_qa_trace_mismatch")
    proof=so.get("lifecycle_proof")
    if not isinstance(proof,dict) or set(proof)!={"lead_id","row","stage","occurred_at","evidence","event_id"}:
        return blocked("stage_proof_missing")
    try:
        digest=_hash(proof)
        if (proof!=lifecycle_proof(lead,gate["row"],stage,proof["occurred_at"],proof["evidence"])
                or qi.get("record_sha256")!=digest or qo.get("record_sha256")!=digest
                or so.get("record_sha256")!=digest or not _doc_ref(qo.get("review_ref"))
                or not qo["review_ref"].startswith("drive:")
                or qo["review_ref"] in list(_source_refs(proof["evidence"]))):
            return blocked("stage_proof_or_review_digest_mismatch")
        occurred,reviewed=_stamp(proof["occurred_at"]),_stamp(qo.get("reviewed_at"))
        qa_done,spec_done=_stamp(qa.get("completed_at")),_stamp(specialist.get("completed_at"))
        if (occurred is None or reviewed is None or qa_done is None or spec_done is None
                or not occurred<=spec_done<=reviewed<=qa_done<=now):
            return blocked("stage_review_chronology_unverified")
    except (KeyError,TypeError,ValueError):
        return blocked("stage_proof_invalid")
    record={**proof,"qa":{"role":"independent_chatgpt_qa","outcome":"pass","review_ref":qo["review_ref"],
                           "reviewed_at":qo["reviewed_at"],"record_sha256":digest}}
    artifact={"role":"independent_chatgpt_qa","outcome":"pass","lead_id":lead,"stage":stage,
              "record_sha256":digest,"reviewed_at":qo["reviewed_at"],"qa_task_id":expected,
              "qa_provider_response_id":qo["provider_response_id"],"specialist_task_id":specialist["id"],
              "specialist_provider_response_id":so["provider_response_id"]}
    refs=list(_source_refs(proof["evidence"]))
    if not refs or len(set(refs))>15 or any(not _doc_ref(ref) for ref in refs):
        return blocked("stage_document_refs_invalid")
    return {"status":"stage_qa_trace_verified","record":record,"artifact":artifact,
            "refs":sorted(set([*refs,qo["review_ref"]])),"base_evidence_hash":base}


def verify_stage_review_sources(review,target,read_document):
    """Independently bind persisted review to exact readable source and QA artifact.

    The trusted completed model QA record is necessary; a JSON file alone is
    never sufficient. All source bytes must still match their recorded hashes.
    """
    if (review.get("status")!="stage_qa_trace_verified" or not _DRIVE_ID.fullmatch(str(target.get("folder_id") or ""))
            or review["record"]["lead_id"]!=target.get("lead_id")
            or review["record"]["stage"]!=target.get("next_gate")
            or review["base_evidence_hash"]!=target.get("evidence_hash")):
        return {"status":"blocked","reason":"stage_review_or_folder_unverified"}
    manifest={"lead_id":target["lead_id"],"stage":review["record"]["stage"],"evidence_hash":target["evidence_hash"],
              "folder_id":target["folder_id"],"refs":review["refs"]}
    qa_file,qa_sha=review["record"]["qa"]["review_ref"].removeprefix("drive:").split("@",1)
    artifact_seen=False
    def source_read(file_id,folder):
        nonlocal artifact_seen
        retain=file_id==qa_file
        data=read_document(file_id,folder,64*1024 if retain else 4*1024*1024,retain=retain)
        if retain:
            content=data.get("content")
            if not isinstance(content,bytes) or len(content)>64*1024 or hashlib.sha256(content).hexdigest()!=qa_sha:
                return {"status":"blocked"}
            try:
                artifact=json.loads(content.decode("utf-8"),object_pairs_hook=_unique_json_fields)
            except (ValueError,UnicodeError):
                return {"status":"blocked"}
            if artifact!=review["artifact"]:
                return {"status":"blocked"}
            artifact_seen=True
        return data
    check=verify_lifecycle_document_manifest(manifest,source_read)
    if check.get("status")!="source_bytes_matched" or not artifact_seen:
        return {"status":"blocked","reason":check.get("reason") or "qa_artifact_unverified"}
    return {**review,"status":"stage_review_sources_verified","verified_count":check["verified_count"]}


def prepare_lifecycle_append(row,verified,spreadsheet_id,fingerprint,at):
    """Pure next-gate check and exact append to existing Z; no mutation."""
    if verified.get("status")!="stage_review_sources_verified":
        return {"status":"blocked","reason":"independent_stage_review_unverified"}
    record=verified.get("record") or {}
    current=canonical_lifecycle(row,spreadsheet_id,fingerprint,at,snapshot_complete=True)
    previous=row.get("הערות / מעקב מקור")
    if not isinstance(previous,str) or previous.lstrip().startswith("=") or not current.get("lead_id"):
        return {"status":"blocked","reason":"canonical_note_or_row_unverified"}
    try:
        records=_parse_attestations(previous,current["lead_id"],current["row"],_stamp(at))
    except (ValueError,TypeError):
        return {"status":"blocked","reason":"existing_lifecycle_chain_invalid"}
    matches=[r for r in records if r["event_id"]==record.get("event_id")]
    if matches:
        if len(matches)==1 and matches[0]==record and current.get("status") in ("hold_attested_gate","qa_attested_chain_complete"):
            return {"status":"ready","before":previous,"after":previous,"replayed":True,"gate":current}
        return {"status":"blocked","reason":"stage_event_conflict"}
    if (current.get("evidence_hash")!=verified.get("base_evidence_hash") or current.get("next_gate")!=record.get("stage")
            or current.get("lead_id")!=record.get("lead_id") or current.get("row")!=record.get("row")):
        return {"status":"blocked","reason":"stage_or_source_changed"}
    line=MARKER+json.dumps(record,ensure_ascii=False,separators=(",",":"),sort_keys=True,allow_nan=False)
    after=previous+("\n" if previous and not previous.endswith("\n") else "")+line
    if len(after)>36000:
        return {"status":"blocked","reason":"canonical_note_limit"}
    changed={**row,"הערות / מעקב מקור":after}
    gate=canonical_lifecycle(changed,spreadsheet_id,fingerprint,at,snapshot_complete=True)
    if (gate.get("status") not in ("hold_attested_gate","qa_attested_chain_complete")
            or gate.get("attested_candidate_stage")!=record.get("stage")):
        return {"status":"blocked","reason":"stage_chain_or_evidence_invalid"}
    return {"status":"ready","before":previous,"after":after,"replayed":False,"gate":gate}
