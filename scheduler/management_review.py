"""Evidence gate for the existing daily_plan occurrence; not another scheduler.

A daily review is a distinct persisted business event even on unchanged CRM
data. It is never an owner-origin event and never calls owner-only AI or
grants write/outbound permission. Analysis/successful QA is not execution.
"""
from datetime import datetime
import re
from zoneinfo import ZoneInfo


def run_management_review(context, *, runtime=None):
    spec = context.get("governing_spec") or {}
    if spec.get("health") != "read_ok" or not spec.get("revision"):
        return {"status": "blocked", "reason": "governing_spec_unavailable"}
    if context.get("health") != "read_ok" or not context.get("snapshot_sha256"):
        return {"status": "blocked", "reason": "business_source_unavailable"}
    coverage = context.get("source_coverage") or {}
    if (context.get("source_freshness") != "verified_same_version"
            or not context.get("source_version")
            or set(coverage) != {"לידים", "תור עבודה", "לוח בקרה"}
            or any(not item.get("sha256") or not item.get("range_count")
                   for item in coverage.values())):
        return {"status": "blocked", "reason": "full_source_version_unverified"}
    stamp = datetime.fromisoformat(context["fetched_at"].replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        return {"status": "blocked", "reason": "source_timestamp_unverified"}
    slot = stamp.astimezone(ZoneInfo("Asia/Jerusalem")).date().isoformat()
    if runtime is None:
        from services.business_events import runtime
    tab_digests = {name: value["sha256"] for name, value in coverage.items()}
    try:
        event = runtime.ingest_event({
            "source": "scheduled_management",
            "source_event_id": f"daily-plan:{slot}",
            "source_ref": context["spreadsheet_id"],
            "event_type": "source.snapshot",
            "occurred_at": context["fetched_at"],
            "facts": {
                "snapshot_sha256": context["snapshot_sha256"],
                "spec_revision": spec["revision"],
                "source_version": context["source_version"],
                "source_version_kind": context.get("source_version_kind"),
                "tab_digests": tab_digests,
                "lead_review": context.get("lead_review"),
                "review_scope": "portfolio",
                "review_roles": [],
                "lead_count": context["lead_count"],
                "work_count": context["work_count"],
            },
        })
    except ValueError:
        # Same day with different source content: never overwrite the first
        # receipt or silently relabel it as the current source.
        return {"status": "blocked", "reason": "daily_event_conflict", "slot": slot}
    event_id = event["id"]
    runtime.process_event(event_id, context=context)
    stored = runtime.get_event(event_id)
    receipt = {"status": "review_required", "reason": "business_execution_not_verified",
               "event_id": event_id, "slot": slot, "duplicate": event["duplicate"]}
    if not stored:
        return {**receipt, "status": "blocked", "reason": "event_readback_missing"}
    receipt["trace_id"] = stored.get("trace_id")
    receipt["event_status"] = stored.get("status")
    output = stored.get("output") or {}
    if stored.get("status") != "analyzed":
        return {**receipt, "status": "blocked", "reason": "management_analysis_not_verified"}
    if (not receipt["trace_id"] or output.get("source_fingerprint") != context["snapshot_sha256"]
            or (stored.get("facts") or {}).get("spec_revision") != spec["revision"]
            or (stored.get("facts") or {}).get("source_version") != context["source_version"]
            or (stored.get("facts") or {}).get("tab_digests") != tab_digests
            or not (output.get("independent_auditor") or {}).get("passed")):
        return {**receipt, "status": "blocked", "reason": "management_evidence_mismatch"}
    writeback = output.get("source_writeback") or {}
    receipt["writeback_status"] = writeback.get("status")
    if writeback.get("status") == "verified":
        from services.integrations.crm_writeback import MANAGEMENT_SUBJECT
        action = (output.get("ceo_decision") or {}).get("management_reconciliation") or {}
        target = action.get("work_item") or {}
        match = re.fullmatch(r"'תור עבודה'!A([0-9]+):H\1",
                             (target.get("evidence") or {}).get("range", ""))
        if (not match or target.get("subject") != MANAGEMENT_SUBJECT
                or not action.get("lead_review") or action["lead_review"] != context.get("lead_review")
                or writeback.get("cell") != f"'תור עבודה'!F{match.group(1)}"):
            return {**receipt, "status": "blocked", "reason": "writeback_evidence_mismatch"}
        receipt.update(status="internal_verified", reason="lead_data_reconciliation_verified",
                       cell=writeback["cell"], business_acceptance=False)
    previous = runtime.previous_management_snapshot(slot)
    old_digests = (previous or {}).get("tab_digests")
    receipt["source_comparison"] = {
        "previous_event_id": (previous or {}).get("event_id"),
        "state": "compared" if old_digests else "no_verified_baseline",
        "changed_tabs": ([name for name, digest in tab_digests.items()
                          if digest != old_digests.get(name)] if old_digests else None),
        "external_activity": "not_inferred",
    }
    # source.snapshot is intentionally read-only. A separate, narrowly
    # authorized business action and its readback are required for completion.
    return receipt
