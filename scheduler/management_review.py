"""Evidence gate for the existing daily_plan occurrence; not another scheduler.

A daily review is a distinct persisted business event even on unchanged CRM
data. It is never an owner-origin event and never calls owner-only AI or
grants write/outbound permission. Analysis/successful QA is not execution.
"""
from datetime import datetime
import re
from zoneinfo import ZoneInfo


PROJECT_SUBJECT = "הפעלת החברה הרב־סוכנית — ביצוע ובקרת תוצאה"
PROJECT_REQUEST = re.compile(r"\[ashbel-project-review:([0-9a-f]{32})(?::(deal-priorities|prospecting))?\]")

def parse_project_marker(line):
    match = PROJECT_REQUEST.fullmatch(line)
    if not match:
        raise ValueError("project_request_invalid_or_ambiguous")
    return {"request_id": match.group(1), "review_scope": (match.group(2) or "portfolio").replace("-", "_")}


def project_request_details(context):
    """Only one exact typed request on the existing internal management row.

    The existing Google Sheets ACL is the trust boundary. Sheet text is never
    executed as instructions; customer rows, arbitrary payloads and multiple
    requests are not accepted. No write or model permission is granted here.
    """
    items = [a for a in context.get("actions", [])
             if a.get("subject") == PROJECT_SUBJECT]
    if len(items) != 1 or items[0].get("kind") != "internal" or items[0].get("disposition") == "completed":
        return None
    lines = str(items[0].get("action", "")).splitlines()
    candidates = [line.strip() for line in lines if "[ashbel-project-review:" in line.lower()]
    if not candidates:
        return None
    if len(candidates) != 1 or not PROJECT_REQUEST.fullmatch(candidates[0]):
        raise ValueError("project_request_invalid_or_ambiguous")
    return parse_project_marker(candidates[0])


def project_request_id(context):
    request = project_request_details(context)
    return request["request_id"] if request else None


def _background_evidence(stored):
    """Only persisted, verified internal-analysis evidence; never a business completion."""
    output = stored.get("output") or {}
    facts = stored.get("facts") or {}
    if (stored.get("status") != "analyzed" or not stored.get("trace_id")
            or not facts.get("snapshot_sha256")
            or output.get("source_fingerprint") != facts.get("snapshot_sha256")
            or not facts.get("source_version") or not facts.get("spec_revision")
            or set(facts.get("tab_digests") or {}) != {"לידים", "תור עבודה", "לוח בקרה"}
            or not (output.get("independent_auditor") or {}).get("passed")
            or output.get("external_execution") is not False):
        return {}
    counts = facts.get("lead_review") or {}
    keys = ("identified_records", "active_unclosed_records", "missing_next_action",
            "missing_followup_date", "dated_due_today", "dated_overdue")
    roles = sorted((output.get("departments") or {}).keys())
    if not roles or any(type(counts.get(key)) is not int or counts[key] < 0 for key in keys):
        return {}
    decision = output.get("ceo_decision") or {}
    refs = []
    for item in (decision.get("priority_items") or [])[:3]:
        ref = (item.get("evidence") or {}).get("range", "")
        if re.fullmatch(r"'(?:תור עבודה|לידים)'!A[0-9]+:[A-Z]+[0-9]+", ref):
            refs.append({"range": ref, "disposition": item.get("disposition"), "kind": item.get("kind")})
    # Re-export only bounded, allowlisted, non-customer lifecycle evidence.
    lifecycle = decision.get("lifecycle_summary")
    lifecycle_receipt = {}
    if isinstance(lifecycle, dict):
        from services.business_events.lifecycle import SUMMARY_STAGE_ORDER, STAGES
        counts_by_stage = lifecycle.get("stage_counts")
        candidates = lifecycle.get("attested_candidate_counts")
        samples = lifecycle.get("samples")
        rows = lifecycle.get("rows_scanned")
        interesting = lifecycle.get("interesting_rows")
        omitted = lifecycle.get("sample_omitted")
        statuses = {"hold_canonical_recorded_stage", "hold_attested_gate",
                    "hold_attestation_invalid", "qa_attested_chain_complete"}
        def valid_counts(data, keys):
            return (isinstance(data, dict) and set(data).issubset(keys)
                    and all(type(v) is int and v >= 0 for v in data.values()))
        def digest(value):
            return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))
        if (type(rows) is int and 0 <= rows <= counts["identified_records"]
                and type(interesting) is int and 0 <= interesting <= rows
                and type(omitted) is int and 0 <= omitted <= interesting
                and valid_counts(counts_by_stage, SUMMARY_STAGE_ORDER)
                and valid_counts(candidates, STAGES[1:])
                and sum(counts_by_stage.values()) == rows
                and sum(candidates.values()) <= rows
                and lifecycle.get("source_snapshot_sha256") == facts["snapshot_sha256"]
                and digest(lifecycle.get("evidence_hash"))
                and lifecycle.get("external_execution") is False
                and lifecycle.get("source_write") is False
                and lifecycle.get("financial_recognition") is False
                and isinstance(samples, list) and len(samples) <= 12
                and len(samples) + omitted == interesting
                and all(isinstance(item, dict)
                        and type(item.get("row")) is int and item["row"] >= 2
                        and item.get("stage") in SUMMARY_STAGE_ORDER
                        and item.get("status") in statuses
                        and (item.get("next_gate") in {*STAGES, "independent_document_verification"}
                             or (item.get("next_gate") is None and item.get("status") == "qa_attested_chain_complete"))
                        and item.get("attested_candidate_stage") in {None, *STAGES[1:]}
                        and digest(item.get("evidence_hash")) for item in samples)):
            lifecycle_receipt = {"lifecycle_review": {
                "rows_scanned": rows, "stage_counts": counts_by_stage,
                "attested_candidate_counts": candidates, "interesting_rows": interesting,
                "source_snapshot_sha256": lifecycle["source_snapshot_sha256"],
                "evidence_hash": lifecycle["evidence_hash"],
                "samples": [{k: item.get(k) for k in ("row", "stage", "status", "next_gate",
                            "attested_candidate_stage", "evidence_hash")} for item in samples],
                "sample_omitted": omitted, "financial_recognition": False,
                "external_execution": False}}
    # Expose bounded goal-review evidence without copying customer actions into receipts.
    progress = decision.get("goal_progress") or {}
    goals = {}
    if (progress.get("status") == "baseline_evidence_required"
            and progress.get("source_fingerprint") == facts["snapshot_sha256"]
            and progress.get("source_version") == facts["source_version"]
            and progress.get("spec_revision") == facts["spec_revision"]
            and progress.get("external_execution") is False
            and progress.get("source_write") is False):
        weekly = progress.get("weekly_review") or {}
        daily = progress.get("daily_action_plan") or {}
        daily_actions = daily.get("actions") or []
        # Expose a separately named persisted plan receipt, never conflate
        # it with reconciliation/writeback or a completed business action.
        daily_valid = (daily.get("source_fingerprint") == facts["snapshot_sha256"]
                       and daily.get("source_version") == facts["source_version"]
                       and daily.get("spec_revision") == facts["spec_revision"]
                       and daily.get("business_execution_verified") is False
                       and daily.get("status") in {"source_bound_internal_plan", "blocked_no_source_bound_action"}
                       and ((daily.get("status") == "source_bound_internal_plan") == bool(daily_actions))
                       and 0 <= len(daily_actions) <= 3
                       and len({a.get("ref") for a in daily_actions}) == len(daily_actions)
                       and all(a.get("execution") == "internal_review_only"
                               and a.get("outreach_authorized") is False and a.get("next_action")
                               and a.get("owner") and a.get("internal_due")
                               and re.fullmatch(r"(?:'(?:תור עבודה|לידים)'|לוח בקרה)!A(\d+):[A-Z]+\1", a.get("ref", ""))
                               for a in daily_actions))
        goals = {"goal_review": {
            "status": progress["status"], "baseline_due": progress.get("baseline_due"),
            "week_start": weekly.get("week_start"), "week_end": weekly.get("week_end"),
            "monthly_profit_goal_ils": progress.get("monthly_profit_goal_ils"),
            "monthly_profit_actual_ils": progress.get("monthly_profit_actual_ils"),
            "profit_gap_ils": progress.get("profit_gap_ils"),
            "activity_quota": weekly.get("activity_quota"),
            "metric_states": {k: v.get("state") for k, v in weekly.get("metrics", {}).items()},
            "daily_priority_count": len(progress.get("daily_priorities", [])),
        }}
        if daily_valid:
            goals["daily_work_plan"] = {**daily, "readback_verified": True,
                                       "qa_passed": True}
    elif progress.get("status") == "blocked":
        goals = {"goal_review": {"status": "blocked"}}
    # Bounded decision receipt: no customer names, contacts, history or raw prompts.
    return {**lifecycle_receipt, **goals, "background_review_verified": True, "qa_passed": True,
            "review_scope": facts.get("review_scope", "portfolio"),
            "decision_code": decision.get("code"), "decision_refs": refs,
            "source_version": facts["source_version"], "spec_revision": facts["spec_revision"],
            "lead_review": {key: counts[key] for key in keys},
            "executed_roles": roles, "external_execution": False,
            "model_specialists_status": (output.get("ai_specialists") or {}).get("status")}


def run_management_review(context, *, runtime=None, project_request=None):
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
    review_scope = "portfolio"
    if project_request is not None:
        try:
            request = project_request_details(context)
            valid = request and request["request_id"] == project_request
            if valid:
                review_scope = request["review_scope"]
        except ValueError:
            valid = False
        if not valid or not re.fullmatch(r"[0-9a-f]{32}", project_request):
            return {"status": "blocked", "reason": "project_request_not_verified"}
    source_event_id = f"project-review:{project_request}" if project_request else f"daily-plan:{slot}"
    if project_request:
        prior = runtime.get_source_event("scheduled_management", source_event_id)
        if prior:
            # A new source snapshot after a completed request is not permission
            # to execute the same request again. Expose the persisted receipt.
            recovery_attempted = False
            prior_facts = prior.get("facts") or {}
            if prior_facts.get("review_scope", "portfolio") != review_scope:
                return {"status": "blocked", "reason": "project_request_scope_conflict",
                        "project_request_id": project_request}
            if (prior.get("status") in {"pending", "retry", "blocked", "processing"}
                    and prior_facts.get("snapshot_sha256") == context["snapshot_sha256"]
                    and prior_facts.get("source_version") == context["source_version"]
                    and prior_facts.get("spec_revision") == spec["revision"]
                    and prior_facts.get("project_request_id") == project_request
                    and (review_scope != "prospecting" or prior_facts.get("request_slot") == slot)):
                # The existing event lease and retry bound decide whether it
                # can resume. Never create a replacement event on retry.
                recovery_attempted = True
                runtime.process_event(prior["id"], context=context)
                recovered = runtime.get_event(prior["id"])
                if recovered is None or recovered.get("id") != prior["id"]:
                    return {"status": "blocked", "reason": "project_request_readback_missing",
                            "event_id": prior["id"], "project_request_id": project_request}
                prior = recovered
            prior_output = prior.get("output") or {}
            return {"status": "recovery_checked" if recovery_attempted else "already_recorded",
                    "event_id": prior["id"],
                    "event_status": prior.get("status"), "trace_id": prior.get("trace_id"),
                    "writeback_status": (prior_output.get("source_writeback") or {}).get("status"),
                    "project_request_id": project_request, "business_acceptance": False,
                    **_background_evidence(prior)}
    tab_digests = {name: value["sha256"] for name, value in coverage.items()}
    try:
        event = runtime.ingest_event({
            "source": "scheduled_management",
            "source_event_id": source_event_id,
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
                "review_scope": review_scope,
                "review_roles": [],
                "lead_count": context["lead_count"],
                "work_count": context["work_count"],
                **({"project_request_id": project_request} if project_request else {}),
                **({"request_slot": slot} if review_scope == "prospecting" else {}),
            },
        })
    except ValueError:
        # Same day with different source content: never overwrite the first
        # receipt or silently relabel it as the current source.
        return {"status": "blocked", "reason": "project_request_conflict" if project_request else "daily_event_conflict", "slot": slot}
    event_id = event["id"]
    runtime.process_event(event_id, context=context)
    stored = runtime.get_event(event_id)
    receipt = {"status": "review_required", "reason": "business_execution_not_verified",
               "event_id": event_id, "slot": slot, "duplicate": event["duplicate"],
               **({"project_request_id": project_request} if project_request else {})}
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
            or (project_request is not None and (stored.get("facts") or {}).get("project_request_id") != project_request)
            or (project_request is not None and (stored.get("facts") or {}).get("review_scope", "portfolio") != review_scope)
            or not (output.get("independent_auditor") or {}).get("passed")):
        return {**receipt, "status": "blocked", "reason": "management_evidence_mismatch"}
    writeback = output.get("source_writeback") or {}
    receipt["writeback_status"] = writeback.get("status")
    # The existing morning preparation must expose the same bounded,
    # independently audited evidence as an on-demand project review.
    # No new event, write permission, or claim of business completion.
    receipt["execution_mode"] = output.get("mode")
    receipt["model_specialists_status"] = (output.get("ai_specialists") or {}).get("status")
    receipt.update(_background_evidence(stored))
    receipt["business_acceptance"] = False
    if writeback.get("status") == "verified":
        from services.integrations.crm_writeback import MANAGEMENT_SUBJECT
        action = (output.get("ceo_decision") or {}).get("management_reconciliation") or {}
        target = action.get("work_item") or {}
        match = re.fullmatch(r"'תור עבודה'!A([0-9]+):H\1",
                             (target.get("evidence") or {}).get("range", ""))
        if (not match or target.get("subject") != MANAGEMENT_SUBJECT
                or not action.get("lead_review") or action["lead_review"] != context.get("lead_review")
                or (project_request and action.get("project_request_id") != project_request)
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

def read_daily_management_result(*, runtime=None, clock=None, project_event_id=None):
    """Read only today's durable scheduled event; never invoke discovery or a retry.

    A provider/scheduler failure is not a zero-lead outcome. Expose the
    recorded states separately from actual business acceptance.
    """
    slot = (clock or datetime.now(ZoneInfo("Asia/Jerusalem"))).astimezone(
        ZoneInfo("Asia/Jerusalem")).date().isoformat()
    axes = ("private_homes", "residential_buildings", "referral_partners")
    result = {"slot": slot, "status": "not_recorded", "business_acceptance": False,
              "qa_passed": False, "research_status": "not_recorded",
              "axes": {axis: {"status": "not_verified", "candidate_count": None}
                       for axis in axes}}
    try:
        if runtime is None:
            from services.business_events import runtime
        if project_event_id is not None:
            event = runtime.get_event(project_event_id)
            from services.business_events.runtime import prospecting_event_slot
            if not event or prospecting_event_slot(event) != slot:
                return result
        else:
            event = runtime.get_source_event("scheduled_management", f"daily-plan:{slot}")
    except Exception:
        return {**result, "status": "receipt_unavailable"}
    if not event:
        return result
    result.update(status=event.get("status") or "unverified",
                  event_id=event.get("id"), trace_id=event.get("trace_id"),
                  occurred_at=event.get("occurred_at"))
    facts, output = event.get("facts") or {}, event.get("output") or {}
    result.update(source_version=facts.get("source_version"),
                  spec_revision=facts.get("spec_revision"),
                  writeback_status=(output.get("source_writeback") or {}).get("status"),
                  model_status=(output.get("ai_specialists") or {}).get("status"),
                  model_reason=(output.get("ai_specialists") or {}).get("reason"),
                  reason=event.get("last_error_code"))
    # Do not label a structural receipt as independent business acceptance.
    try:
        result["qa_passed"] = bool(_background_evidence(event).get("qa_passed"))
    except (TypeError, ValueError, KeyError):
        result["qa_passed"] = False
    research = output.get("public_opportunity_research")
    if not isinstance(research, dict):
        return result
    result.update(research_status=research.get("status") or "unverified",
                  research_reason=research.get("reason"),
                  source_performance=research.get("source_performance"))
    coverage = research.get("revenue_axis_coverage") or {}
    if not isinstance(coverage, dict):
        coverage = {}
    # Use only the event's historical admission receipts. Do not read or
    # reserve the current ledger from this dashboard or imply actual billing.
    from services.business_events.openai_pilot import public_guard_diagnostic
    metadata = research.get("research") or {}
    if not isinstance(metadata, dict):
        metadata = {}
    for when in ("before", "after"):
        guard = public_guard_diagnostic(metadata.get(f"pilot_guard_{when}_research"))
        if guard is not None:
            result[f"pilot_guard_{when}_research"] = guard
    axis_receipts = metadata.get("axis_receipts") or {}
    failure_receipts = metadata.get("axis_failure_receipts") or {}
    if not isinstance(axis_receipts, dict):
        axis_receipts = {}
    if not isinstance(failure_receipts, dict):
        failure_receipts = {}
    def known_count(value):
        return value if type(value) is int and 0 <= value <= 10**7 else None
    def known_bool(value):
        return value if type(value) is bool else None
    for axis in axes:
        entry = coverage.get(axis) or {}
        if not isinstance(entry, dict):
            continue
        count = entry.get("candidate_count")
        if entry.get("status") in {"research_blocked", "not_searched_in_this_batch", "not_verified"}:
            count = None
        receipt = axis_receipts.get(axis) or {}
        failure = failure_receipts.get(axis) or {}
        if not isinstance(receipt, dict):
            receipt = {}
        if not isinstance(failure, dict):
            failure = {}
        # A count of direct attempts is not a count of eligible sources or
        # actual paid requests. Missing receipt data stays unknown.
        attempts = entry.get("direct_attempt_count", failure.get("direct_attempt_count"))
        if attempts is None and isinstance(receipt.get("direct_attempts"), list):
            attempts = len(receipt["direct_attempts"])
        remaining = entry.get("remaining_url_count", failure.get("remaining_url_count",
                    receipt.get("remaining_url_count")))
        if failure:
            reported_calls = failure.get("observed_tool_calls")
            if reported_calls is None and failure.get("reason") in {
                    "openai_pilot_lifetime_limit", "openai_plan_access_pending",
                    "openai_pilot_model_not_allowed", "openai_pilot_durable_budget_unavailable",
                    "openai_pilot_budget_ledger_unverified", "public_research_time_budget_exhausted",
                    "public_research_direct_evidence_preferred", "public_research_source_focus_direct_only"}:
                reported_calls = 0
        else:
            reported_calls = receipt.get("search_calls")
        result["axes"][axis] = {
            "direct_attempt_count": known_count(attempts),
            "remaining_url_count": known_count(remaining),
            "direct_scan_partial": known_bool(entry.get("direct_scan_partial", receipt.get("direct_scan_partial"))),
            "receipt_reused": known_bool(receipt.get("receipt_reused", failure.get("receipt_reused"))),
            "observed_tool_calls": known_count(reported_calls),
            "status": entry.get("status") or "not_verified",
            "reason": entry.get("reason"),
            "candidate_count": count if type(count) is int and count >= 0 else None,
            "alum_tender_coverage":entry.get("alum_tender_coverage",[]),
        }
    for key in ("verified_new_leads", "verified_open_rfqs"):
        count = research.get(key)
        result[key] = count if type(count) is int and count >= 0 else None
    # Expose internal tasks only as recorded candidates, not contacts or leads.
    candidate_audit = (project_event_id is None or
                       ((research.get("projection_audit") or {}).get("passed")
                        and research.get("canonical_snapshot_sha256") == output.get("source_fingerprint")))
    if result["qa_passed"] and candidate_audit and research.get("status") == "screened_read_only":
        from services.business_events.owner_decisions import project_candidate
        result["candidates"] = [
            project_candidate(row,event_id=result["event_id"],council=research.get("phase1_council"))
            for row in (research.get("candidates") or []) if isinstance(row, dict)
        ]
    return result



def read_project_prospecting_result(*, runtime=None, clock=None):
    """Overlay a scoped verified discovery in the dashboard, never rerun it."""
    if runtime is None:
        from services.business_events import runtime
    instant = clock or datetime.now(ZoneInfo("Asia/Jerusalem"))
    slot = instant.astimezone(ZoneInfo("Asia/Jerusalem")).date().isoformat()
    try:
        event_id = runtime.latest_project_prospecting_event(slot)
    except Exception:
        return None
    if not event_id:
        return None
    return read_daily_management_result(runtime=runtime, clock=instant, project_event_id=event_id)
