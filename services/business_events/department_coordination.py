"""Chief-of-staff coordination for existing read-only native department tasks.

This is a deterministic execution/receipt layer, not model advice. It neither
authorizes effects nor claims that a recipient reconsidered its recommendation.
The runtime retains the independent auditor, CEO decision and writeback gates.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json

CONTRACT_VERSION = "native-council-v1"

# A question is directed to a particular producer and tied to an existing output
# field. Missing fields remain unresolved, not automatically estimated.
DEPENDENCIES = {
    "pricing": {
        "engineering": ("approved scope", "actions"),
        "procurement": ("manufacturing evidence", "oral_manufacturing_ils_ex_vat"),
    },
    "finance": {
        "sales": ("comparable selling-price evidence", "market_reference_ils_ex_vat"),
        "procurement": ("manufacturing evidence", "oral_manufacturing_ils_ex_vat"),
        "pricing": ("manufacturing comparison", "manufacturing_comparison"),
        "operations": ("installation estimate", "installation_estimate_ils_ex_vat"),
    },
    "strategy": {
        "finance": ("verified financial position", "financial_truth"),
        "marketing": ("market opportunity or restriction", "actions"),
        "operations": ("delivery constraints", "installation_estimate_ils_ex_vat"),
    },
}


def checkpoint_key(event, context, roles):
    """Bind reuse to the full current inputs, not just a CRM range or date."""
    try:
        data = [CONTRACT_VERSION, event["id"], event["fingerprint"],
                context, list(roles)]
        return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False,
                                         allow_nan=False).encode()).hexdigest()
    except (TypeError, ValueError, KeyError):
        # Unserializable context can still be reviewed but must never be reused.
        return None


def _validate(role, result, event, context):
    if not isinstance(result, dict):
        raise ValueError("invalid_native_result")
    evidence = result.get("evidence") or {}
    if (result.get("department") != role
            or result.get("mode") != "native_deterministic"
            or result.get("status") not in {"action", "no_change", "missing_data"}
            or not result.get("task_id")
            or evidence.get("event_id") != event["id"]
            or evidence.get("source_ref") != event["source_ref"]
            or evidence.get("source_fingerprint") != event["fingerprint"]
            or evidence.get("context_fingerprint") != context.get("snapshot_sha256")
            or result.get("permissions") != {
                "external_send": False, "spend": False, "source_write": False}):
        raise ValueError("unverified_native_result")


def _questions(role, selected, completed):
    questions = []
    for supplier, (question, field) in DEPENDENCIES.get(role, {}).items():
        if supplier not in selected:
            continue
        answer = completed[supplier]
        value = answer.get(field)
        # The producer's missing evidence must not be promoted to verification.
        # A populated field is merely a reported value or action, not proof of
        # commercial truth. In particular financial_truth may contain nulls.
        present = value is not None and value != [] and value != {}
        questions.append({
            "from_role": role, "to_role": supplier, "question": question,
            "answer_task_id": answer["task_id"], "answer_field": field,
            "answer_status": "reported_field" if present else "unresolved",
            "producer_status": answer["status"],
            "producer_missing": list(answer.get("missing") or []),
        })
    return questions


class CoordinationFailed(RuntimeError):
    def __init__(self, error_code, checkpoint):
        super().__init__("native_coordination_incomplete")
        self.error_code = error_code
        self.checkpoint = checkpoint


def coordinate_native(roles, event, context, invoke, *, max_workers=1, resumed=None):
    """Run dependency waves; return actual receipts, preserving registry order.

    invoke(role, previous) must be the existing read-only, traced department
    dispatcher. Resumed results must first be independently checked against
    persisted task receipts by the caller. No external side effects occur here.
    """
    selected = tuple(roles)
    if len(set(selected)) != len(selected) or "auditor" in selected:
        raise ValueError("invalid_coordination_roles")
    completed = dict(resumed or {})
    if not set(completed).issubset(selected):
        raise ValueError("invalid_resumed_roles")
    for role, result in completed.items():
        _validate(role, result, event, context)
        if not (set(DEPENDENCIES.get(role, {})) & set(selected)).issubset(completed):
            raise ValueError("invalid_resumed_dependency")

    reused = list(completed)
    exchanges = {}
    for role in completed:
        exchanges[role] = _questions(role, selected, completed)
    waves = []
    workers = max(1, min(int(max_workers), 3))

    def run(role, questions):
        result = invoke(role, {"consultations": questions})
        _validate(role, result, event, context)
        return result

    while len(completed) < len(selected):
        ready = [r for r in selected if r not in completed
                 and (set(DEPENDENCIES.get(r, {})) & set(selected)).issubset(completed)]
        if not ready:
            raise ValueError("coordination_dependency_cycle")
        questions = {r: _questions(r, selected, completed) for r in ready}
        waves.append(ready)
        errors = []
        if workers > 1 and len(ready) > 1:
            with ThreadPoolExecutor(max_workers=min(workers, len(ready))) as pool:
                futures = {r: pool.submit(run, r, questions[r]) for r in ready}
                for r, future in futures.items():
                    try:
                        completed[r] = future.result()
                        exchanges[r] = questions[r]
                    except Exception as exc:
                        errors.append((r, type(exc).__name__))
        else:
            for r in ready:
                try:
                    completed[r] = run(r, questions[r])
                    exchanges[r] = questions[r]
                except Exception as exc:
                    errors.append((r, type(exc).__name__))
        if errors:
            # No raw exceptions or model content in failure metadata.
            raise CoordinationFailed(errors[0][1], {
                "completed": completed, "failed_roles": [r for r, _ in errors],
                "mode": "native_deterministic", "version": CONTRACT_VERSION,
            })

    return ({r: completed[r] for r in selected}, {
        "mode": "native_deterministic", "version": CONTRACT_VERSION,
        "status": "complete_native_only", "waves": waves, "max_workers": workers,
        "reused_roles": [r for r in selected if r in reused],
        "completed_roles": list(selected),
        "consultations": [q for r in selected for q in exchanges.get(r, [])],
        "ai_recommendations_revised": False,
    })



def phase1_roles(candidates):
    roles = ["marketing", "sales", "procurement", "operations", "finance", "strategy"]
    if any(r.get("revenue_axis") != "referral_partners" for r in candidates):
        roles.insert(2, "engineering")
    return tuple(roles)


def coordinate_phase1(candidates, invoke):
    """Existing native dispatcher; two rounds, bounded peer response and QA."""
    roles = phase1_roles(candidates)
    first = {role: invoke(role, {"phase1_round": 1, "phase1_candidates": candidates}) for role in roles}
    packet = {"phase1_round": 2, "phase1_candidates": candidates, "phase1_first_round": first}
    # Respond only where another department's evidence changes the choice:
    # sales/legal drafting, finance, delivery. No model invocation per role.
    responses = {role: invoke(role, {**packet, "phase1_response_role": role})
                 for role in ("sales", "finance", "operations")}
    packet["phase1_responses"] = responses
    decision = invoke("strategy", packet)
    audit = invoke("auditor", {**packet, "phase1_strategy": decision})
    expected = {row["opportunity_id"] for row in candidates}
    decisions = decision.get("phase1_findings", [])
    passed = (audit.get("passed") is True and audit.get("task_id") and decision.get("task_id")
              and {r.get("opportunity_id") for r in decisions} == expected
              and all(r.get("decision") in {"HOLD", "QUALIFIED"} and r.get("outreach_authorized") is False for r in decisions))
    return {"status": ("native_phase1_review_audited" if any(d["decision"] == "QUALIFIED" for d in decisions) else "native_hold_review_audited") if passed else "blocked",
            "round_one": first, "round_two": {**responses, "strategy": decision, "auditor": audit},
            "decisions": decisions if passed else [], "termination": "evidence_and_peer_responses_complete_no_additional_material_evidence",
            "independent_professional_qa": False, "outreach_authorized": False}
