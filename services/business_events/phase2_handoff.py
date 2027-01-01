"""Source-bound draft handoff from phase 1 to the existing canonical approvals.

This is not a transport, a new CRM or an activation gate. A public invitation
is not WhatsApp opt-in. All results are draft-only until separately enabled.
"""
import datetime as dt
import re
from zoneinfo import ZoneInfo


def verified_candidate(event, ident, context, policy, task, decision, *, today=None):
    from services.business_events.owner_decisions import opportunity_identity, phase1_material_digest
    today = today or dt.datetime.now(ZoneInfo("Asia/Jerusalem")).date().isoformat()
    output = (event or {}).get("output") or {}
    research = output.get("public_opportunity_research") or {}
    snapshot, revision = context.get("snapshot_sha256"), policy.get("revision")
    if (not re.fullmatch(r"[0-9a-f]{64}", str(ident or ""))
            or not event or event.get("status") not in {"analyzed", "review_required"}
            or context.get("health") != "read_ok" or context.get("source_freshness") != "verified_same_version"
            or policy.get("health") != "read_ok" or not revision or not snapshot
            or research.get("status") != "screened_read_only"
            or not (research.get("projection_audit") or {}).get("passed")
            or not (output.get("independent_auditor") or {}).get("passed")
            or output.get("source_fingerprint") != snapshot
            or research.get("canonical_snapshot_sha256") != snapshot
            or research.get("source_revision") != revision
            or decision == "REJECT"):
        raise ValueError("phase1_event_or_current_evidence_unverified")
    candidates = [row for row in research.get("candidates", []) if opportunity_identity(row) == ident]
    if len(candidates) != 1:
        raise ValueError("phase1_candidate_missing_or_ambiguous")
    row = candidates[0]
    route = row.get("contact_route") or {}
    draft = row.get("approval_draft")
    try:
        checked = dt.datetime.fromisoformat(row["source_checked_at"].replace("Z", "+00:00"))
        if checked.tzinfo is None or checked.astimezone(ZoneInfo("Asia/Jerusalem")).date().isoformat() != today:
            raise ValueError()
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ValueError("phase1_candidate_requires_fresh_evidence") from None
    digest = phase1_material_digest(row, revision)
    if (row.get("phase1_decision") != "READY_FOR_APPROVAL" or row.get("ready_for_approval") is not True
            or row.get("phase1_qa_outcome") != "approved" or row.get("phase1_missing_gates")
            or row.get("phase1_qa_material_sha256") != digest
            or route.get("permission_verified") is not True or not route.get("public_invitation_evidence")
            or not isinstance(draft, str) or not draft.strip() or not row.get("source_url")
            or not row.get("project_name") or not row.get("city")
            or (decision == "REOPENED" and row.get("owner_decision") != "REOPENED")):
        raise ValueError("phase1_candidate_not_ready")
    qa, inputs = (task or {}).get("output_data") or {}, (task or {}).get("input_data") or {}
    packet = row.get("phase1_qa_packet_sha256")
    verdict = (qa.get("phase1_candidate_verdicts") or {}).get(ident, {})
    from services.business_events.subscription_review import verified_subscription_task, MODE
    subscription_ok=verified_subscription_task(task,ident,digest,packet,row.get("phase1_qa_source_event_id"),True)
    legacy_ok=(task and task.get("type")=="business_event_ai_qa" and task.get("status")=="done"
            and inputs.get("event_id")==row.get("phase1_qa_source_event_id")
            and inputs.get("phase1_packet_sha256")==packet
            and (inputs.get("phase1_material_digests") or {}).get(ident)==digest
            and qa.get("phase1_packet_sha256")==packet and qa.get("status")=="provider_checked"
            and qa.get("provider")=="openai" and qa.get("provider_response_id")
            and verdict.get("material_sha256")==digest and verdict.get("passed") is True)
    if (not packet or not task or task.get("id")!=row.get("phase1_qa_task_id")
            or not (subscription_ok or legacy_ok)
            or (subscription_ok and row.get("phase1_qa_mode")!=MODE)):
        raise ValueError("phase1_qa_receipt_unverified")
    return {"event_id": event["id"], "opportunity_id": ident, "material_sha256": digest,
            "qa_task_id": task["id"], "source_url": row["source_url"], "city": row["city"],
            "project_name": row["project_name"], "draft_body": draft,
            "revenue_axis": row.get("revenue_axis"), "external_source_key": row.get("external_source_key"),
            "scope_evidence": row.get("scope_evidence"), "project_stage": row.get("project_stage"),
            "published_date": row.get("published_date"), "source_checked_at": row["source_checked_at"],
            "contact_route": {k: route.get(k) for k in
               ("status", "source_url", "permission_verified", "public_invitation_evidence", "decision_maker")}}


def load_verified_candidate(event_id, ident, context, policy):
    from services.business_events.runtime import get_event
    from services.business_events.owner_decisions import opportunity_decision
    from services.storage.db import get_session
    from services.storage.models.task import TaskModel
    event = get_event(event_id)
    candidates = (((event or {}).get("output") or {}).get("public_opportunity_research") or {}).get("candidates", [])
    candidate = next((row for row in candidates if row.get("opportunity_id") == ident), {})
    with get_session() as session:
        task = session.get(TaskModel, candidate.get("phase1_qa_task_id")) if candidate.get("phase1_qa_task_id") else None
        receipt = {k: getattr(task, k) for k in ("id", "type", "status", "input_data", "output_data")} if task else None
    return verified_candidate(event, ident, context, policy, receipt, opportunity_decision(ident))


def bind_canonical_target(rows, candidate):
    """Never infer phone or contact from a public source. Exact CRM project,
    city and source URL must jointly identify a single existing record."""
    from services.integrations.verified_lead_intake import HEADERS, norm, phone, literal
    if not isinstance(rows, list) or not rows or tuple(rows[0]) != HEADERS:
        raise ValueError("crm_schema_unverified")
    matches = []
    for raw in rows[1:]:
        if not isinstance(raw, list) or len(raw) > len(HEADERS):
            raise ValueError("crm_row_invalid")
        row = raw + [""] * (len(HEADERS) - len(raw))
        # The source URL may cover multiple projects; never match URL alone.
        if (row[28] == candidate["source_url"]
                and norm(candidate["project_name"]) in {norm(row[7]), norm(row[30])}
                and norm(candidate["city"]) in {norm(row[5]), norm(row[29])}):
            matches.append(row)
    if len(matches) != 1 or not literal(matches[0][12], 70) or not phone(matches[0][15]):
        raise ValueError("phase1_canonical_crm_target_missing_or_ambiguous")
    return {"lead_id": matches[0][12], "recipient": phone(matches[0][15]),
            "draft_body": candidate["draft_body"]}
