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
