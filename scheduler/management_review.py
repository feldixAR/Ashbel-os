"""Evidence gate for the existing daily_plan occurrence; not another scheduler.

A daily review is a distinct persisted business event even on unchanged CRM
data. It is never an owner-origin event and never calls owner-only AI or
grants write/outbound permission. Analysis/successful QA is not execution.
"""
from datetime import datetime
from zoneinfo import ZoneInfo


def run_management_review(context, *, runtime=None):
    spec = context.get("governing_spec") or {}
    if spec.get("health") != "read_ok" or not spec.get("revision"):
        return {"status": "blocked", "reason": "governing_spec_unavailable"}
    if context.get("health") != "read_ok" or not context.get("snapshot_sha256"):
        return {"status": "blocked", "reason": "business_source_unavailable"}
    stamp = datetime.fromisoformat(context["fetched_at"].replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        return {"status": "blocked", "reason": "source_timestamp_unverified"}
    slot = stamp.astimezone(ZoneInfo("Asia/Jerusalem")).date().isoformat()
    if runtime is None:
        from services.business_events import runtime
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
            or not (output.get("independent_auditor") or {}).get("passed")):
        return {**receipt, "status": "blocked", "reason": "management_evidence_mismatch"}
    receipt["writeback_status"] = (output.get("source_writeback") or {}).get("status")
    # source.snapshot is intentionally read-only. A separate, narrowly
    # authorized business action and its readback are required for completion.
    return receipt
